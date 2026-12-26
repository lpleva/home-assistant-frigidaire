"""A temporary answer from Electrolux is not a verdict on the login.

The active-session cap (cas_3403), a rate limit, a server error or an unreadable answer,
on the session check or on the token refresh, must keep both tokens and be retried at the
next poll. Only a real refusal of the refresh token asks for the password. The client
tests run the vendored client on a fake HTTP session; the Home Assistant tests run the
integration on that same real client, so the whole path is covered.
"""

from __future__ import annotations

import gzip
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from auth_store import load_auth, per_entry_auth_path, save_auth
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from payloads import DEHUMIDIFIER
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from test_vendored_client import FakeResponse, RecordingSession, _client
from vendor import frigidaire
from vendor.frigidaire import rate_limit

from custom_components.frigidaire.helpers import is_auth_failure

BASE_URL = "https://api.us.ocp.electrolux.one"
REFRESH = "refresh-token-value"


def cap() -> FakeResponse:
    return FakeResponse({"error": "cas_3403", "message": "body-text"}, status_code=403)


def status(code: int) -> FakeResponse:
    return FakeResponse({"error": "some_code", "message": "body-text"}, status_code=code)


def json_200(body: bytes) -> FakeResponse:
    """A 200 carrying exactly this JSON text (gzipped, so parse_response decodes the bytes itself)."""
    return FakeResponse(headers={"Content-Encoding": "gzip"}, content=gzip.compress(body))


# (answer, status_code, error_code) for every refresh answer that proves nothing about the token.
TEMPORARY_REFRESH = {
    "500": (lambda: status(500), 500, "some_code"),
    "503": (lambda: status(503), 503, "some_code"),
    "429": (lambda: status(429), 429, "some_code"),
    "423": (lambda: status(423), 423, "some_code"),
    "206": (lambda: status(206), 206, "some_code"),
    "408": (lambda: status(408), 408, "some_code"),
    "425": (lambda: status(425), 425, "some_code"),
    "cap": (cap, 403, "cas_3403"),
    "html": (lambda: FakeResponse(content=b"<html>body-text</html>"), None, None),
    "empty": (lambda: FakeResponse(content=b""), None, None),
}
temporary_refresh = pytest.mark.parametrize(
    ("answer", "status_code", "error_code"), TEMPORARY_REFRESH.values(), ids=TEMPORARY_REFRESH.keys()
)


def held_client(responses: list[FakeResponse], password: str | None = None) -> frigidaire.Frigidaire:
    """A client holding a session key and a refresh token, about to get these answers."""
    client = _client()
    client.password = password
    client.refresh_token = REFRESH
    client._session = RecordingSession(responses)
    return client


def methods(client: frigidaire.Frigidaire) -> list[str]:
    return [method for method, _, _ in client._session.calls]


# --- the session check ---------------------------------------------------------------


@pytest.mark.parametrize("password", [None, "hunter2"])
def test_the_cap_on_the_session_check_is_raised_and_nothing_else_is_sent(password) -> None:
    client = held_client([cap()], password)

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert (excinfo.value.status_code, excinfo.value.error_code) == (403, "cas_3403")
    assert is_auth_failure(excinfo.value) is False
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)
    assert methods(client) == ["GET"]  # no refresh, no login


@pytest.mark.parametrize("password", [None, "hunter2"])
@pytest.mark.parametrize("code", [500, 502, 503, 429, 423])
def test_a_server_error_or_rate_limit_on_the_session_check_keeps_the_session(code, password) -> None:
    client = held_client([status(code)], password)

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.status_code == code
    assert is_auth_failure(excinfo.value) is False
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)
    assert methods(client) == ["GET"]


# --- the token refresh ---------------------------------------------------------------


@pytest.mark.parametrize("password", [None, "hunter2"])
@temporary_refresh
def test_a_temporary_refresh_failure_keeps_both_tokens(answer, status_code, error_code, password) -> None:
    client = held_client([status(401), answer()], password)

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert (excinfo.value.status_code, excinfo.value.error_code) == (status_code, error_code)
    assert is_auth_failure(excinfo.value) is False
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)
    assert methods(client) == ["GET", "POST"]  # one refresh, no login


@pytest.mark.parametrize(
    "answer",
    [
        FakeResponse({"error": "invalid_request"}, status_code=400),
        FakeResponse({"error": "invalid_grant"}, status_code=401),
        FakeResponse({"error": "unauthorized"}, status_code=401),
        FakeResponse({"error": "forbidden"}, status_code=403),
        FakeResponse({"tokenType": "Bearer"}),
        FakeResponse({}),
        json_200(b"null"),
        json_200(b'["body-text"]'),
        json_200(b'"body-text"'),
        FakeResponse({"error": "moved"}, status_code=302),
        FakeResponse({"error": "not_found"}, status_code=404),
        FakeResponse({"error": "conflict"}, status_code=409),
    ],
    ids=[
        "400",
        "401-invalid_grant",
        "401-unauthorized",
        "403",
        "200-no-accessToken",
        "200-empty-object",
        "200-null",
        "200-list",
        "200-string",
        "302",
        "404",
        "409",
    ],
)
def test_a_real_refusal_still_drops_the_token_and_asks_for_the_password(answer) -> None:
    client = held_client([status(401), answer])

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.authenticate()

    assert excinfo.value.error_code == "reauth_required"
    assert is_auth_failure(excinfo.value) is True
    assert client.refresh_token is None
    assert methods(client) == ["GET", "POST"]


@temporary_refresh
def test_re_authenticate_puts_the_old_key_back_after_a_temporary_failure(answer, status_code, error_code) -> None:
    client = held_client([answer()])
    issued = client.session_issued_at = time.time() - 3600

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.re_authenticate()

    assert (excinfo.value.status_code, excinfo.value.error_code) == (status_code, error_code)
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)
    assert client.session_issued_at == issued


@temporary_refresh
def test_a_failed_early_refresh_is_tried_once_and_requests_go_ahead(answer, status_code, error_code) -> None:
    """One early attempt per session key: a poll every 30 seconds must not mean a refresh every 30 seconds."""
    client = held_client([answer(), FakeResponse([]), FakeResponse([])])
    client.session_issued_at = time.time() - 11.5 * 3600

    assert client.get_appliances_raw() == []
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)
    assert client.get_appliances_raw() == []

    assert methods(client) == ["POST", "GET", "GET"]
    sent = [kwargs["headers"]["Authorization"] for method, _, kwargs in client._session.calls if method == "GET"]
    assert sent == ["Bearer cached-key"] * 2


def test_a_network_failure_does_not_use_up_the_early_refresh() -> None:
    """Nothing reached Electrolux, so the next request may try the early refresh again."""
    fresh = {"accessToken": "new-key", "refreshToken": "new-refresh", "expiresIn": 43200}
    client = held_client([FakeResponse([])])
    client.session_issued_at = time.time() - 11.5 * 3600
    with patch.object(client._session, "post", side_effect=requests.exceptions.ConnectionError("down")):
        assert client.get_appliances_raw() == []
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)

    client._session = RecordingSession([FakeResponse(fresh), FakeResponse([])])
    assert client.get_appliances_raw() == []

    assert methods(client) == ["POST", "GET"]
    assert client.session_key == "new-key"


@pytest.mark.parametrize("login_answer", [lambda: status(503), lambda: status(400)], ids=["503", "400"])
def test_a_password_login_that_fails_midway_puts_the_old_key_back(login_answer) -> None:
    """The first login step yields a client-credentials token that opens no appliance."""
    client = held_client([FakeResponse({"accessToken": "client-credentials"}), login_answer()], "hunter2")
    client.refresh_token = None
    issued = client.session_issued_at = time.time() - 3600

    with pytest.raises(frigidaire.FrigidaireException):
        client.re_authenticate()

    assert (client.session_key, client.session_issued_at) == ("cached-key", issued)


@pytest.mark.parametrize("failure", ["answer", "outage"])
def test_the_temporary_failure_text_is_true_for_a_command_too(failure) -> None:
    """execute_or_raise shows it to the user, and a failed command is not sent again."""
    client = held_client([status(503)])
    outage = (
        {"side_effect": requests.exceptions.ConnectionError("down")}
        if failure == "outage"
        else {"wraps": client._session.post}
    )
    with patch.object(client._session, "post", **outage), pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.re_authenticate()

    assert "poll" not in str(excinfo.value)
    assert "retries" not in str(excinfo.value)
    assert "sign-in is kept" in str(excinfo.value)


def test_the_token_kept_by_a_failed_early_refresh_renews_the_session_once_it_expires() -> None:
    fresh = {"accessToken": "new-key", "refreshToken": "new-refresh", "expiresIn": 43200}
    client = held_client([status(503), status(401), FakeResponse(fresh), FakeResponse([])])
    client._session_max_retries = 1
    client.session_issued_at = time.time() - 11.5 * 3600

    assert client.get_appliances_raw() == []

    assert methods(client) == ["POST", "GET", "POST", "GET"]
    assert (client.session_key, client.refresh_token) == ("new-key", "new-refresh")


@pytest.mark.parametrize(
    "answer", [*(a for a, _, _ in TEMPORARY_REFRESH.values()), lambda: status(401)], ids=[*TEMPORARY_REFRESH, "401"]
)
def test_a_failed_refresh_leaks_neither_the_token_nor_the_body(answer, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    client = held_client([answer()])

    with pytest.raises(frigidaire.FrigidaireException) as excinfo:
        client.re_authenticate()

    texts = [caplog.text]
    err: BaseException | None = excinfo.value
    while err is not None:
        texts.append(str(err))
        err = err.__cause__ or err.__context__
    for text in texts:
        assert REFRESH not in text
        assert "body-text" not in text
        assert "cached-key" not in text


def test_a_connection_cut_in_the_middle_of_the_refresh_answer_keeps_the_token() -> None:
    client = held_client([])
    broken = requests.exceptions.ChunkedEncodingError("Response ended prematurely")
    with patch.object(client._session, "post", side_effect=broken), pytest.raises(frigidaire.FrigidaireException) as e:
        client.re_authenticate()

    assert is_auth_failure(e.value) is False
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)


def test_a_timed_out_poll_followed_by_a_busy_refresh_reports_the_refresh_answer() -> None:
    """The timeout stays in the exception chain; it must not hide the status Electrolux gave."""
    client = held_client([status(503)])
    client._session_max_retries = 1
    timeout = requests.exceptions.ReadTimeout("Read timed out")
    with patch.object(client._session, "get", side_effect=timeout), pytest.raises(frigidaire.FrigidaireException) as e:
        client.get_appliances_raw()

    assert e.value.status_code == 503
    assert is_auth_failure(e.value) is False
    assert (client.session_key, client.refresh_token) == ("cached-key", REFRESH)


# --- through Home Assistant, on the real client ---------------------------------------


class Cloud(RecordingSession):
    """Electrolux as the integration sees it; each endpoint's answer can be swapped mid-test."""

    def __init__(self) -> None:
        super().__init__()
        self.check: Callable[[], FakeResponse] = lambda: FakeResponse({"userId": "u"})
        self.appliances: Callable[[], FakeResponse] = lambda: FakeResponse([DEHUMIDIFIER])
        self.refresh: Callable[[], FakeResponse] = lambda: status(503)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if method == "POST":
            return self.refresh()
        return self.check() if "/users/current" in url else self.appliances()


@pytest.fixture
def cloud(hass: HomeAssistant, tmp_path):
    hass.config.config_dir = str(tmp_path)
    session = Cloud()

    def new_session() -> Cloud:
        session.__dict__.pop("request", None)  # drop the wrapper an earlier client put on it
        return session

    with (
        patch.object(frigidaire.requests, "Session", side_effect=new_session),
        patch.object(rate_limit.RateLimiter, "wait"),
        patch.object(rate_limit.RateLimiter, "cool_down"),  # the limiter is shared with later tests
        patch.object(rate_limit.time, "sleep"),
    ):
        yield session


async def start(hass: HomeAssistant) -> MockConfigEntry:
    """Set up an entry that has a stored session and no password, like the house's."""
    entry = MockConfigEntry(
        domain="frigidaire", data={"username": "user@example.com"}, unique_id="user@example.com", version=2
    )
    entry.add_to_hass(hass)
    path = per_entry_auth_path(hass.config.path(), entry.entry_id)
    save_auth(path, "cached-key", BASE_URL, REFRESH, time.time() - 3600)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def sign_in_prompts(hass: HomeAssistant) -> list[dict]:
    return [flow for flow in hass.config_entries.flow.async_progress() if flow["context"]["source"] == SOURCE_REAUTH]


async def poll(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)


def dehumidifier_state(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("humidifier", "frigidaire", "DH-1")
    assert entity_id is not None
    return hass.states.get(entity_id).state


@pytest.mark.parametrize("listed", [401, 503])
@temporary_refresh
async def test_a_poll_during_an_outage_is_retried_without_a_sign_in_prompt(
    hass: HomeAssistant, cloud: Cloud, answer, status_code, error_code, listed
) -> None:
    entry = await start(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert dehumidifier_state(hass) == "on"
    healthy = cloud.appliances

    cloud.appliances, cloud.refresh = lambda: status(listed), answer
    await poll(hass)

    assert dehumidifier_state(hass) == "unavailable"
    assert sign_in_prompts(hass) == []
    assert hass.data["frigidaire"][entry.entry_id]["account"].update_interval == timedelta(seconds=30)

    cloud.appliances = healthy
    await poll(hass)

    assert dehumidifier_state(hass) == "on"
    assert sign_in_prompts(hass) == []


@pytest.mark.parametrize(
    ("check", "refresh"),
    [
        (cap, cap),
        (lambda: status(503), lambda: status(503)),
        (lambda: status(401), cap),
        (lambda: status(401), lambda: status(503)),
    ],
    ids=["check-cap", "check-503", "refresh-cap", "refresh-503"],
)
async def test_setup_during_an_outage_retries_and_keeps_the_stored_session(
    hass: HomeAssistant, cloud: Cloud, check, refresh
) -> None:
    cloud.check, cloud.refresh = check, refresh

    entry = await start(hass)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert sign_in_prompts(hass) == []
    stored = load_auth(per_entry_auth_path(hass.config.path(), entry.entry_id))
    assert tuple(stored) == ("cached-key", BASE_URL, REFRESH)


async def test_a_refused_refresh_token_still_prompts_for_the_password(hass: HomeAssistant, cloud: Cloud) -> None:
    cloud.check = cloud.refresh = lambda: FakeResponse({"error": "invalid_grant"}, status_code=401)

    entry = await start(hass)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(sign_in_prompts(hass)) == 1
