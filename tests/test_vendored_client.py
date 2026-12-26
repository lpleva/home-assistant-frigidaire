"""The vendored Frigidaire client: TLS, host allowlisting, and response parsing.

These tests are the reason the library is vendored (audit C1). They run against the
in-tree copy with no network access: the requests.Session is replaced by a recorder that
captures every call and returns canned responses.
"""

from __future__ import annotations

import gzip
import json
import logging
import time
import threading
from typing import Any
from unittest.mock import patch

import pytest
import requests
from vendor import frigidaire
from vendor.frigidaire import rate_limit


class FakeResponse:
    """Enough of requests.Response for parse_response and the 429 handling."""

    def __init__(self, payload: Any = None, status_code: int = 200, headers: dict | None = None, content=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload
        self.content = json.dumps(payload).encode() if content is None else content

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class RecordingSession:
    """Stands in for requests.Session, recording calls and replaying queued responses."""

    def __init__(self, responses: list[FakeResponse] | None = None):
        self.calls: list[tuple[str, str, dict]] = []
        self.responses = responses or []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse({})

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def close(self):
        self.closed = True


def _client(session: RecordingSession | None = None) -> frigidaire.Frigidaire:
    """Build a client with a session key already in hand, so __init__ makes one GET."""
    session = session or RecordingSession()
    with patch.object(frigidaire.requests, "Session", return_value=session):
        client = frigidaire.Frigidaire(
            username="user@example.com",
            password="hunter2",
            session_key="cached-key",
            regional_base_url="https://api.us.ocp.electrolux.one",
        )
    client._recording_session = session  # type: ignore[attr-defined]
    return client


# --- TLS ---------------------------------------------------------------------------


def test_no_request_ever_disables_certificate_verification() -> None:
    client = _client()
    session: RecordingSession = client._recording_session

    client.get_request(client.regional_base_url, "/x", {})
    client.post_request(client.regional_base_url, "/x", {}, {"a": 1})
    client.put_request(client.regional_base_url, "/x", {}, {"a": 1})

    assert len(session.calls) >= 4  # the constructor's test_connection plus the three above
    for _method, _url, kwargs in session.calls:
        assert "verify" not in kwargs or kwargs["verify"] is True


def test_source_contains_no_verify_false() -> None:
    """A grep-level guard: the flag must not come back anywhere in the vendored package."""
    from pathlib import Path

    package = Path(frigidaire.__file__).parent
    for module in sorted(package.glob("*.py")):
        assert "verify=False" not in module.read_text(), module


def test_session_wrapper_rejects_a_request_that_disables_verification() -> None:
    wrapped = rate_limit.wrap_session_request(lambda *a, **k: FakeResponse({}), rate_limit.RateLimiter(0, 0))
    with pytest.raises(ValueError, match="cannot be disabled"):
        wrapped("GET", "https://api.us.ocp.electrolux.one/x", verify=False)


def test_every_request_carries_a_timeout_even_when_none_is_configured() -> None:
    seen: list[dict] = []

    def record(method, url, **kwargs):
        seen.append(kwargs)
        return FakeResponse({})

    wrapped = rate_limit.wrap_session_request(record, rate_limit.RateLimiter(0, 0), default_timeout=None)
    wrapped("GET", "https://api.us.ocp.electrolux.one/x")
    assert seen[0]["timeout"] == rate_limit.FALLBACK_TIMEOUT


# --- host allowlist ----------------------------------------------------------------


@pytest.mark.parametrize(
    "domain",
    [
        "attacker.example",
        "gigya.com.attacker.example",
        "attacker.example/x.gigya.com",
        "attacker.example#.gigya.com",
        "user:pass@eu1.gigya.com",
        "",
        None,
    ],
)
def test_identity_domain_outside_the_allowlist_is_rejected(domain) -> None:
    with pytest.raises(frigidaire.FrigidaireException, match="identity domain"):
        frigidaire._validate_identity_domain(domain)


@pytest.mark.parametrize("domain", ["eu1.gigya.com", "us1.gigya.com", "accounts.electrolux.one"])
def test_known_identity_domains_are_accepted(domain) -> None:
    assert frigidaire._validate_identity_domain(domain) == domain


def test_credentials_are_never_posted_to_an_off_allowlist_identity_host() -> None:
    """The password POST must not happen at all when the identity response is tampered with."""
    session = RecordingSession(
        [
            FakeResponse({"accessToken": "client-credentials-token"}),
            FakeResponse([{"domain": "attacker.example", "apiKey": "k", "httpRegionalBaseUrl": "https://x"}]),
        ]
    )
    with patch.object(frigidaire.requests, "Session", return_value=session):
        with pytest.raises(frigidaire.FrigidaireException, match="identity domain"):
            frigidaire.Frigidaire(username="user@example.com", password="hunter2")

    bodies = [kwargs.get("data", "") for _m, _u, kwargs in session.calls]
    assert not any("hunter2" in str(body) for body in bodies)
    assert not any("attacker.example" in url for _m, url, _k in session.calls)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.us.ocp.electrolux.one",  # not https
        "https://api.attacker.example",
        "https://api.us.ocp.electrolux.one.attacker.example",
        "https://api.us.ocp.electrolux.one:8443",
        "https://user:pass@api.us.ocp.electrolux.one",
        "https://attacker.example/api.us.ocp.electrolux.one",
        "",
    ],
)
def test_api_base_url_outside_the_allowlist_is_rejected(base_url) -> None:
    with pytest.raises(frigidaire.FrigidaireException):
        frigidaire._validate_api_base_url(base_url)


def test_api_base_url_on_a_known_host_is_accepted() -> None:
    assert frigidaire._validate_api_base_url("https://api.us.ocp.electrolux.one/") == (
        "https://api.us.ocp.electrolux.one"
    )


def test_a_request_to_an_unexpected_host_is_refused_before_it_is_sent() -> None:
    client = _client()
    session: RecordingSession = client._recording_session
    before = len(session.calls)

    with pytest.raises(frigidaire.FrigidaireException, match="unexpected URL"):
        client.get_request("https://attacker.example", "/appliances", {})

    assert len(session.calls) == before


def test_a_tampered_cached_base_url_is_dropped_rather_than_trusted() -> None:
    session = RecordingSession(
        [
            FakeResponse({"accessToken": "client-credentials-token"}),
            FakeResponse([{"domain": "attacker.example", "apiKey": "k", "httpRegionalBaseUrl": "https://x"}]),
        ]
    )
    with patch.object(frigidaire.requests, "Session", return_value=session):
        # The bad cached URL must not be used; the client falls back to full
        # authentication, which then trips the identity allowlist.
        with pytest.raises(frigidaire.FrigidaireException):
            frigidaire.Frigidaire(
                username="user@example.com",
                password="hunter2",
                session_key="cached-key",
                regional_base_url="https://attacker.example",
            )
    assert not any("attacker.example" in url for _m, url, _k in session.calls)


# --- response parsing --------------------------------------------------------------


def test_parse_response_reads_plain_json() -> None:
    assert frigidaire.Frigidaire.parse_response(FakeResponse({"a": 1})) == {"a": 1}


def test_parse_response_decompresses_a_gzip_body() -> None:
    body = gzip.compress(json.dumps({"a": 1}).encode())
    response = FakeResponse(status_code=200, headers={"Content-Encoding": "gzip"}, content=body)
    assert frigidaire.Frigidaire.parse_response(response) == {"a": 1}


def test_parse_response_tolerates_a_gzip_header_on_plain_json() -> None:
    """The server mislabels plain JSON as gzip; the client must not fail on it."""
    response = FakeResponse({"a": 1}, headers={"Content-Encoding": "gzip"})
    assert frigidaire.Frigidaire.parse_response(response) == {"a": 1}


def test_parse_response_treats_an_empty_body_as_an_empty_dict() -> None:
    assert frigidaire.Frigidaire.parse_response(FakeResponse(content=b"")) == {}


def test_parse_response_surfaces_the_platform_error_code() -> None:
    response = FakeResponse({"error": "cas_3403", "message": "too many sessions"}, status_code=429)
    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        frigidaire.Frigidaire.parse_response(response)
    assert excinfo.value.status_code == 429
    assert excinfo.value.error_code == "cas_3403"


def test_parse_response_raises_on_an_unparseable_body() -> None:
    response = FakeResponse(content=b"<html>nope</html>")
    with pytest.raises(frigidaire.FrigidaireException, match="unexpected response"):
        frigidaire.Frigidaire.parse_response(response)


# --- malformed records, log hygiene, lifecycle -------------------------------------


def test_appliance_survives_a_record_missing_appliance_data() -> None:
    appliance = frigidaire.Appliance({"applianceId": "DH-1", "properties": {"reported": {"targetHumidity": 45}}})
    assert appliance.appliance_id == "DH-1"
    assert appliance.nickname == "DH-1"  # falls back to the id rather than raising
    assert appliance.destination == frigidaire.Destination.DEHUMIDIFIER


def test_appliance_without_an_id_is_rejected() -> None:
    with pytest.raises(ValueError, match="applianceId"):
        frigidaire.Appliance({"applianceData": {"modelName": "DH", "applianceName": "x"}})


def test_one_unparseable_record_does_not_lose_the_others(caplog) -> None:
    good = {
        "applianceId": "DH-1",
        "applianceData": {"modelName": "DH", "applianceName": "Basement"},
        "properties": {"reported": {}},
    }
    client = _client()
    with patch.object(frigidaire.Frigidaire, "_fetch_raw_appliances", return_value=[{"nope": True}, good]):
        appliances = client.get_appliances()

    assert [a.appliance_id for a in appliances] == ["DH-1"]
    assert "Skipping unparseable appliance record" in caplog.text


def test_a_failed_login_reports_key_names_not_the_response_body() -> None:
    client = _client()
    login_response = {
        "errorCode": 403042,
        "errorMessage": "Invalid LoginID",
        "sessionInfo": None,
        "regToken": "SECRET-REG-TOKEN",
    }
    session = RecordingSession(
        [
            FakeResponse({"accessToken": "client-credentials-token"}),
            FakeResponse(
                [
                    {
                        "domain": "us1.gigya.com",
                        "apiKey": "gigya-key",
                        "httpRegionalBaseUrl": "https://api.us.ocp.electrolux.one",
                    }
                ]
            ),
            FakeResponse({"gmid": "g", "ucid": "u"}),
            FakeResponse(login_response),
        ]
    )
    client._session = session
    client.session_key = None
    client.regional_base_url = None

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    message = str(excinfo.value)
    assert "SECRET-REG-TOKEN" not in message
    assert "sessionInfo" in message
    # Classified structurally, so callers do not have to match on the wording.
    assert excinfo.value.error_code == "invalid_credentials"
    assert excinfo.value.status_code == 401


def test_authenticating_without_a_password_asks_for_reauth_instead_of_logging_in() -> None:
    client = _client()
    session = RecordingSession()
    client._session = session
    client.password = None
    client.session_key = None
    client.regional_base_url = None

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.error_code == "reauth_required"
    assert session.calls == []


def test_rate_limiter_does_not_hold_its_lock_while_sleeping() -> None:
    """Probed from another thread mid-sleep: checking after wait() returns proves nothing."""
    limiter = rate_limit.RateLimiter(min_interval=0.2, jitter=0)
    limiter.wait()  # arms the next slot 0.2s out

    lock_was_free = threading.Event()

    def probe() -> None:
        if limiter._lock.acquire(blocking=False):
            limiter._lock.release()
            lock_was_free.set()

    probe_thread = threading.Timer(0.05, probe)
    probe_thread.start()
    limiter.wait()  # sleeps for the rest of the interval
    probe_thread.join()

    assert lock_was_free.is_set(), "the limiter held its lock for the whole sleep"


def test_the_shared_limiter_is_not_keyed_by_the_account_email() -> None:
    _client()
    assert not any("user@example.com" in key for key in frigidaire._SCOPED_LIMITERS)
    assert frigidaire._scope_key("user@example.com") in frigidaire._SCOPED_LIMITERS


def test_close_releases_the_http_session() -> None:
    client = _client()
    client.close()
    assert client._recording_session.closed


def test_requests_do_not_follow_redirects() -> None:
    """A 307/308 replays the body — for /accounts.login, that body is the password."""
    client = _client()
    session: RecordingSession = client._recording_session

    client.get_request(client.regional_base_url, "/x", {})
    client.post_request(client.regional_base_url, "/x", {}, {"a": 1})
    client.put_request(client.regional_base_url, "/x", {}, {"a": 1})

    assert len(session.calls) >= 4
    for _method, _url, kwargs in session.calls:
        assert kwargs["allow_redirects"] is False


def test_a_redirect_is_reported_as_a_failure_rather_than_followed() -> None:
    response = FakeResponse({}, status_code=307, headers={"Location": "https://attacker.example/"})
    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        frigidaire.Frigidaire.parse_response(response)
    assert excinfo.value.status_code == 307


def test_a_failed_response_does_not_carry_its_body_into_the_message() -> None:
    """The message reaches Home Assistant's log through __cause__ chains."""
    response = FakeResponse({"error": "cas_3403", "regToken": "SECRET-REG-TOKEN"}, status_code=403)
    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        frigidaire.Frigidaire.parse_response(response)

    assert "SECRET-REG-TOKEN" not in str(excinfo.value)
    assert "403" in str(excinfo.value)
    assert excinfo.value.error_code == "cas_3403"


def test_an_undecodable_response_does_not_carry_its_body_either() -> None:
    response = FakeResponse(content=b"<html>token=SECRET-REG-TOKEN</html>")
    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        frigidaire.Frigidaire.parse_response(response)

    assert "SECRET-REG-TOKEN" not in str(excinfo.value)
    assert "unexpected response" in str(excinfo.value)


def test_a_retried_command_carries_the_new_session_key() -> None:
    """_with_reauth retries after minting a session; captured headers would send the dead one."""
    client = _client()
    seen: list[str] = []

    def put_request(url, path, headers, data):
        seen.append(headers["Authorization"])
        # Fails for as long as the dead session key is in use, which is what drives
        # _with_reauth to its re-authentication attempt.
        if client.session_key == "cached-key":
            raise frigidaire.FrigidaireException("Request failed", status_code=401)
        return {}

    def re_authenticate() -> None:
        client.session_key = "fresh-session-key"

    with (
        patch.object(client, "put_request", put_request),
        patch.object(client, "re_authenticate", re_authenticate),
    ):
        client.execute_action(
            frigidaire.Appliance({"applianceId": "DH-1", "applianceData": {"modelName": "DH"}}),
            frigidaire.Action.set_humidity(50),
        )

    assert seen[0] == "Bearer cached-key"
    assert seen[-1] == "Bearer fresh-session-key"


def _body(call) -> dict:
    kwargs = call[2]
    if kwargs.get("json") is not None:
        return kwargs["json"]
    raw = kwargs.get("data")
    return json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw or {})


def test_a_dead_session_is_refreshed_without_the_password() -> None:
    """Session keys live 12 hours; the refresh token mints the next one, no password involved."""
    updates: list[tuple] = []
    client = _client()
    client._on_session_key_update = lambda key, url, refresh: updates.append((key, url, refresh))
    client.password = None
    client.refresh_token = "old-refresh"
    session = RecordingSession([
        FakeResponse({"error": "expired"}, status_code=401),  # test_connection on the dead key
        FakeResponse({"accessToken": "new-key", "refreshToken": "new-refresh", "expiresIn": 43200, "tokenType": "Bearer"}),
    ])
    client._session = session

    client.authenticate()

    assert client.session_key == "new-key"
    assert client.refresh_token == "new-refresh"
    assert updates[-1] == ("new-key", "https://api.us.ocp.electrolux.one", "new-refresh")
    assert [m for m, _, _ in session.calls] == ["GET", "POST"]
    assert session.calls[1][1].endswith("/one-account-authorization/api/v1/token")
    body = _body(session.calls[1])
    assert body["grantType"] == "refresh_token"
    assert body["refreshToken"] == "old-refresh"
    assert "password" not in json.dumps(body).lower()


def test_a_refused_refresh_token_falls_back_to_asking_for_reauth() -> None:
    client = _client()
    client.password = None
    client.refresh_token = "stale-refresh"
    client._session = RecordingSession([
        FakeResponse({"error": "expired"}, status_code=401),
        FakeResponse({"error": "invalid_grant"}, status_code=401),
    ])

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.error_code == "reauth_required"
    assert client.refresh_token is None  # a refused token is not retried forever


def test_a_still_valid_session_is_not_refreshed() -> None:
    client = _client()
    client.refresh_token = "keep-me"
    session = RecordingSession([FakeResponse({"userId": "u1"})])
    client._session = session

    client.authenticate()

    assert [m for m, _, _ in session.calls] == ["GET"]
    assert client.refresh_token == "keep-me"


def test_a_session_near_the_end_of_its_life_is_refreshed_before_the_request() -> None:
    client = _client()
    client.refresh_token = "old-refresh"
    client.session_issued_at = time.time() - 11.5 * 3600  # 12-hour key, 30 minutes left
    session = RecordingSession([FakeResponse({"accessToken": "early-key", "refreshToken": "next-refresh", "expiresIn": 43200})])
    client._session = session

    assert client.refresh_session_if_stale() is True

    assert client.session_key == "early-key"
    assert client.refresh_token == "next-refresh"
    assert [m for m, _, _ in session.calls] == ["POST"]
    assert _body(session.calls[0])["grantType"] == "refresh_token"
    assert time.time() - client.session_issued_at < 5  # re-stamped at the mint


def test_a_fresh_session_is_left_alone() -> None:
    client = _client()
    client.refresh_token = "keep"
    client.session_issued_at = time.time() - 3600
    session = RecordingSession()
    client._session = session

    assert client.refresh_session_if_stale() is False
    assert session.calls == []
    assert client.session_key == "cached-key"


def test_a_key_of_unknown_age_is_not_refreshed_early() -> None:
    """Auth files from before 0.2.6 carry no stamp; the refused-request path still covers them."""
    client = _client()
    client.refresh_token = "keep"
    client.session_issued_at = None
    assert client.refresh_session_if_stale() is False


def test_an_outage_during_a_refresh_keeps_the_refresh_token() -> None:
    client = _client()
    client.refresh_token = "keep-me"
    client.session_issued_at = time.time() - 11.5 * 3600

    class DownSession(RecordingSession):
        def request(self, method, url, **kwargs):
            raise requests.exceptions.ConnectionError("Name or service not known")

    client._session = DownSession()

    assert client.refresh_session_if_stale() is False
    assert client.refresh_token == "keep-me"
    assert client.session_key == "cached-key"


def test_every_api_operation_refreshes_a_stale_session_first() -> None:
    client = _client()
    calls: list[str] = []
    with (
        patch.object(client, "refresh_session_if_stale", lambda: calls.append("refresh") or False),
        patch.object(client, "_fetch_raw_appliances", lambda: calls.append("fetch") or []),
    ):
        client.get_appliances_raw()
    assert calls == ["refresh", "fetch"]


def test_a_failed_refresh_does_not_write_the_refresh_token_to_the_log(caplog) -> None:
    """The refresh request carries the token in its body, and a failed request logs its payload."""
    caplog.set_level(logging.DEBUG)
    client = _client()
    client.refresh_token = "refresh-token-value"
    client._session = RecordingSession([FakeResponse({"error": "x"}, status_code=503)])

    client._refresh_session()

    assert '"refreshToken": "<redacted>"' in caplog.text
    assert "refresh-token-value" not in caplog.text


def test_an_expired_session_is_logged_at_debug_not_warning(caplog) -> None:
    """The renewal that follows always succeeds; the log used to carry a traceback twice a day."""
    caplog.set_level(logging.DEBUG, logger="vendor.frigidaire")
    expired = frigidaire.FrigidaireException("Request failed with status 401", status_code=401)
    with pytest.raises(frigidaire.FrigidaireException):
        frigidaire.Frigidaire.handle_request_exception(expired, "GET", "https://api.us.ocp.electrolux.one/x", {}, "")
    assert [r.levelno for r in caplog.records if "Error processing request" in r.message] == [logging.DEBUG]

    caplog.clear()
    with pytest.raises(frigidaire.FrigidaireException):
        frigidaire.Frigidaire.handle_request_exception(
            requests.exceptions.ConnectionError("down"), "GET", "https://api.us.ocp.electrolux.one/x", {}, ""
        )
    assert [r.levelno for r in caplog.records if "Error processing request" in r.message] == [logging.WARNING]


def test_a_non_200_answer_is_logged_with_its_status_code_and_size_but_never_a_body(caplog) -> None:
    """2026-09-19: Electrolux answered 206 twice and nothing recorded what those carried."""
    caplog.set_level(logging.DEBUG, logger="vendor.frigidaire")
    partial = frigidaire.FrigidaireException("Request failed with status 206 (error=None, 4812 bytes)", status_code=206)
    with pytest.raises(frigidaire.FrigidaireException):
        frigidaire.Frigidaire.handle_request_exception(partial, "GET", "https://api.us.ocp.electrolux.one/x", {}, "")
    logged = [r.message for r in caplog.records if "Error processing request" in r.message][0]
    assert "detail=Request failed with status 206 (error=None, 4812 bytes)" in logged

    caplog.clear()
    leaky = frigidaire.FrigidaireException("Failed to authenticate: sessionInfo missing (response keys: ['regToken'])")
    with pytest.raises(frigidaire.FrigidaireException):
        frigidaire.Frigidaire.handle_request_exception(leaky, "POST", "https://api.us.ocp.electrolux.one/login", {}, "")
    logged = [r.message for r in caplog.records if "Error processing request" in r.message][0]
    assert "detail=" not in logged and "regToken" not in logged


# --- 0.2.9: an outage during the token refresh is an outage, not a reauth --------------


class _FailingSession(RecordingSession):
    """Every request raises the given transport error (the 2026-10-09 router reboot)."""

    def __init__(self, exc: Exception):
        super().__init__()
        self.exc = exc

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [requests.exceptions.ConnectionError("Max retries exceeded"), requests.exceptions.ReadTimeout("Read timed out")],
)
def test_an_outage_during_re_authentication_is_retryable_and_keeps_both_tokens(exc) -> None:
    """2026-10-09 08:47: ReadTimeout, ConnectionError, then reauth_required for a session that was fine."""
    client = _client()
    client.password = None  # Home Assistant holds no password
    client.refresh_token = "keep-refresh"
    issued = client.session_issued_at = time.time() - 3600
    client._session = _FailingSession(exc)

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.re_authenticate()

    assert excinfo.value.error_code == "network_unreachable"
    assert excinfo.value.status_code is None
    assert "no password is held" not in str(excinfo.value)
    assert client.refresh_token == "keep-refresh"
    assert client.session_key == "cached-key"  # restored for the next poll
    assert client.session_issued_at == issued
    assert client._session.calls[0][1].endswith("/one-account-authorization/api/v1/token")


def test_an_outage_while_checking_the_session_keeps_it_and_does_not_refresh() -> None:
    client = _client()
    client.password = None
    client.refresh_token = "keep-refresh"
    client._session = _FailingSession(requests.exceptions.ConnectionError("down"))

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.error_code == "network_unreachable"
    assert client.session_key == "cached-key"
    assert client.refresh_token == "keep-refresh"
    assert [m for m, _, _ in client._session.calls] == ["GET"]  # no refresh attempted blind


def test_the_outage_error_is_not_classified_as_an_auth_failure() -> None:
    """End to end through the integration's classifier: UpdateFailed and a retry, never a reauth flow."""
    from custom_components.frigidaire.helpers import is_auth_failure

    client = _client()
    client.password = None
    client.refresh_token = "keep-refresh"
    client._session_max_retries = 1  # first attempt fails, second re-authenticates
    client._session = _FailingSession(requests.exceptions.ReadTimeout("Read timed out"))

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.get_appliances_raw()

    assert excinfo.value.error_code == "network_unreachable"
    assert is_auth_failure(excinfo.value) is False
    assert client.refresh_token == "keep-refresh"
    assert client.session_key == "cached-key"


@pytest.mark.parametrize("body", [{"error": "invalid_grant"}, {"error": "unauthorized"}])
def test_a_genuine_refusal_of_the_refresh_token_still_asks_for_reauth(body) -> None:
    from custom_components.frigidaire.helpers import is_auth_failure

    client = _client()
    client.password = None
    client.refresh_token = "dead-refresh"
    client.session_key = None
    client._session = RecordingSession([FakeResponse(body, status_code=401)])

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.error_code == "reauth_required"
    assert is_auth_failure(excinfo.value) is True
    assert client.refresh_token is None


# --- 206 on the appliance list: refused, and no body is ever logged ----------------------
# 2026-11-11 verdict on the bodies the 0.2.9 diagnostic captured: a 206 is a PARTIAL
# appliance list. Same envelope as a 200, but `properties.reported` held 4 of the 28
# properties (temperature, humidity, bucket, network) and none of mode, applianceState,
# targetHumidity, fanSpeedSetting, filterState or uiLockMode. Different shape, so per
# Lukas's rule (2026-10-09) a 206 stays a failure and the next poll retries.

_APPLIANCES_PATH = "/appliance/api/v2/appliances?includeMetadata=true"


def _appliance_list(reported: dict) -> list[dict]:
    return [{
        "applianceId": "DH-1",
        "applianceData": {"applianceName": "Dehumidifier", "created": "2026-01-01", "modelName": "DH"},
        "connectionState": "Connected",
        "status": "enabled",
        "properties": {"desired": {}, "metadata": {}, "metadataDesired": {}, "reported": reported},
    }]


_PARTIAL_REPORTED = {
    "ambientTemperatureC": 20,
    "networkInterface": {"linkQualityIndicator": "GOOD", "rssi": -50},
    "sensorHumidity": 48,
    "waterTankFull": "EMPTY",
}
_FULL_REPORTED = {
    **_PARTIAL_REPORTED,
    "applianceState": "RUNNING",
    "mode": "DRY",
    "targetHumidity": 50,
    "fanSpeedSetting": "LOW",
    "filterState": "GOOD",
    "uiLockMode": False,
}


def _body_tokens(value) -> set[str]:
    """Every key and every string value in a response body, at any depth."""
    if isinstance(value, dict):
        return set(value) | {t for v in value.values() for t in _body_tokens(v)}
    if isinstance(value, list):
        return {t for v in value for t in _body_tokens(v)}
    return {value} if isinstance(value, str) else set()


def _leaked(caplog, body) -> list[str]:
    """What the log carries of a response body, at any level, tracebacks included.

    Every key and string value of the body is looked for, and the body's JSON in both
    spacings. "status" is the one key left out: the body-free detail line says
    "Request failed with status 206", which is not the body.
    """
    text = caplog.text
    found = sorted(token for token in _body_tokens(body) - {"status"} if token in text)
    found += [form for form in (json.dumps(body), json.dumps(body, separators=(",", ":"))) if form in text]
    return found


def test_the_leak_check_itself_catches_a_logged_body(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    logging.getLogger("vendor.frigidaire").debug("body: %s", json.dumps(_appliance_list(_PARTIAL_REPORTED)))
    assert "sensorHumidity" in _leaked(caplog, _appliance_list(_PARTIAL_REPORTED))


def test_a_206_partial_appliance_list_is_refused_not_returned(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    partial = FakeResponse(_appliance_list(_PARTIAL_REPORTED), status_code=206)
    client = _client(RecordingSession([FakeResponse({"userId": "u"}), partial]))

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.get_request(client.regional_base_url, _APPLIANCES_PATH, client.get_headers_frigidaire("GET", True))

    assert excinfo.value.status_code == 206
    # The 0.2.7 body-free detail line stays: the status and the byte count, which is how a 206 is counted.
    warnings = [r for r in caplog.records if "Error processing request" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert "detail=Request failed with status 206 (error=None, " in warnings[0].getMessage()


@pytest.mark.parametrize("status_code", [206, 503])
def test_a_206_is_retried_within_the_poll_exactly_like_any_other_refused_answer(status_code) -> None:
    """One retry on the same session, no new login, and the caller gets the full list."""
    ok = _appliance_list(_FULL_REPORTED)
    refused = FakeResponse(_appliance_list(_PARTIAL_REPORTED), status_code=status_code)
    session = RecordingSession([FakeResponse({"userId": "u"}), refused, FakeResponse(ok)])
    client = _client(session)

    assert client.get_appliances_raw() == ok

    list_calls = [(method, url) for method, url, _ in session.calls if _APPLIANCES_PATH in url]
    assert list_calls == [("GET", client.regional_base_url + _APPLIANCES_PATH)] * 2
    assert [method for method, _, _ in session.calls if method != "GET"] == []  # no re-login
    assert client.session_key == "cached-key"


@pytest.mark.parametrize("status_code", [206, 200])
def test_no_part_of_an_appliance_list_body_is_logged_at_any_level(caplog, status_code) -> None:
    caplog.set_level(logging.DEBUG)
    body = _appliance_list(_PARTIAL_REPORTED if status_code == 206 else _FULL_REPORTED)
    client = _client(RecordingSession([FakeResponse({"userId": "u"}), FakeResponse(body, status_code=status_code)]))

    if status_code == 200:
        assert client.get_request(client.regional_base_url, _APPLIANCES_PATH, {}) == body
    else:
        with pytest.raises(frigidaire.FrigidaireException):
            client.get_request(client.regional_base_url, _APPLIANCES_PATH, {})

    assert _leaked(caplog, body) == []


def test_a_200_appliance_list_is_returned_whole_every_time_without_a_warning(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    ok = _appliance_list(_FULL_REPORTED)
    client = _client(RecordingSession([FakeResponse({"userId": "u"}), FakeResponse(ok), FakeResponse(ok)]))

    assert client.get_request(client.regional_base_url, _APPLIANCES_PATH, {}) == ok
    assert client.get_request(client.regional_base_url, _APPLIANCES_PATH, {}) == ok

    assert _leaked(caplog, ok) == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
