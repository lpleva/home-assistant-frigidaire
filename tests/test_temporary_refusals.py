"""A temporary answer from Electrolux is not a verdict on the login.

The active-session cap (cas_3403), a rate limit, a server error or an unreadable answer,
on the session check or on the token refresh, must keep both tokens and be retried at the
next poll. Only a real refusal of the refresh token asks for the password. The client
tests run the vendored client on a fake HTTP session; the Home Assistant tests run the
integration on that same real client, so the whole path is covered.
"""

from __future__ import annotations

import pytest
from test_vendored_client import FakeResponse, RecordingSession, _client
from vendor import frigidaire

from custom_components.frigidaire.helpers import is_auth_failure

BASE_URL = "https://api.us.ocp.electrolux.one"
REFRESH = "refresh-token-value"


def cap() -> FakeResponse:
    return FakeResponse({"error": "cas_3403", "message": "body-text"}, status_code=403)


def status(code: int) -> FakeResponse:
    return FakeResponse({"error": "some_code", "message": "body-text"}, status_code=code)


# (answer, status_code, error_code) for every refresh answer that proves nothing about the token.
TEMPORARY_REFRESH = {
    "500": (lambda: status(500), 500, "some_code"),
    "503": (lambda: status(503), 503, "some_code"),
    "429": (lambda: status(429), 429, "some_code"),
    "423": (lambda: status(423), 423, "some_code"),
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
