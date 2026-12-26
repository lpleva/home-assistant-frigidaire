# Vendored `frigidaire` client

**Upstream:** https://github.com/bm1549/frigidaire (PyPI `frigidaire`)
**Vendored from version:** 0.18.54 (0.18.53 on 2026-09-07; 0.18.54's only change, the `DisplayLight` enum and `Action.set_display_light`, was copied in on 2026-09-12)
**Vendored on:** 2026-09-07
**License:** MIT (`LICENSE`, copied from the 0.18.53 wheel).
`signature_generator.py` is a port of https://github.com/SAP/gigya-android-sdk,
Apache 2.0; that notice stays at the top of the file.

## Why it is vendored

The published 0.18.53 wheel passes `verify=False` on every HTTP request,
including the POST that carries the account password, and it takes the host for
that POST out of a response fetched over the same unverified connection. Anyone
in a network-middle position could read the password in cleartext. That is
finding **C1** in the audit this fork answers. Fixing it needs a change to the
library, not the integration, so the package is copied in-tree and imported as
`custom_components.frigidaire.vendor.frigidaire`. `manifest.json` no longer
requires `frigidaire` from PyPI; it lists `requests`, which the vendored code
imports directly.

## Changes made to the upstream 0.18.53 source

Each entry names the audit finding it answers.

- **C1 — TLS verification is on everywhere.** `verify=False` is gone from
  `get_request`, `post_request`, and `put_request`; `requests` uses the system
  trust store. The wrapper in `rate_limit.py` rejects any call that tries to
  pass `verify=False`, so the flag cannot come back through a keyword argument.
- **C1 — identity and API hosts are checked against an allowlist.** The
  `domain`, `apiKey`, and `httpRegionalBaseUrl` values taken from the
  `identity-providers` response are validated before the credential POST:
  the identity domain must sit under a known Electrolux/Gigya domain
  (`_ALLOWED_IDENTITY_DOMAIN_SUFFIXES`), and the regional base URL must be
  `https://` on a known Electrolux host (`_ALLOWED_API_HOST_SUFFIXES`). A value
  outside the allowlist raises `FrigidaireException` and no credentials are
  sent. Every request URL is re-checked at the point it is built
  (`_validate_request_url`), so a malformed base URL restored from the caller's
  own cache cannot leak the bearer token either.
- **C1 — redirects are not followed.** All three request methods pass
  `allow_redirects=False`. The allowlist checks the URL this client builds, not
  the host a 3xx would send it to, and `requests` replays the request body on a
  307/308 — which for `/accounts.login` is the account password. Electrolux does
  not redirect in this flow, so a 3xx is now reported as a failure like any
  other non-200 status.
- **H1 — no process-wide warning suppression.** The import-time
  `urllib3.disable_warnings(InsecureRequestWarning)` call and the comment that
  justified it are deleted, along with the now-unused `urllib3` import.
- **H6 — a malformed appliance record is skipped, not fatal.**
  `Appliance.__init__` uses `.get()` for `applianceData`, `modelName`, and
  `applianceName`, raising `ValueError` only when `applianceId` is missing, and
  `get_appliances()` logs and skips a record it cannot parse instead of letting
  one bad record kill the whole list. The auth flow's other blind subscripts go
  the same way: `accessToken`, `gmid`, `ucid` and `id_token` go through
  `_require_field`, and an empty `identity-providers` list is a named error
  rather than an `IndexError`.
- **M3 — module logger.** Every `logging.<level>()` call in `__init__.py` and
  `signature_generator.py` goes through `_LOGGER = logging.getLogger(__name__)`,
  so `logger:` config in Home Assistant can control this library's verbosity.
- **M4 — no response bodies in exception messages, anywhere.** The two
  `authenticate()` failures report the response's key names and `errorCode`
  rather than the body, which on those endpoints carries session tokens.
  `parse_response` does the same for every other request: the status, the
  platform error code, and the body's byte length, but not the body. These
  messages travel to the caller's log through `__cause__` chains, and an auth
  endpoint's error body can carry a `regToken`. `authenticate()` also raises
  with `status_code=401` and `error_code="invalid_credentials"` when Gigya
  reports a login failure, so callers can classify it without string matching.
- **Retry correctness — `execute_action` builds its headers per attempt.**
  `_with_reauth` retries the closure after minting a new session key; headers
  built once outside it kept sending the dead bearer token on every retry, so
  the re-authentication could never help.
- **M9 — the rate limiter no longer sleeps while holding its lock.**
  `RateLimiter.wait()` computes the delay under the lock and sleeps outside it.
- **M10 — scope keys are hashed and the session can be closed.** The shared
  limiter and re-auth lock are keyed by a SHA-256 prefix of the account
  identifier rather than by the email address itself, and `Frigidaire.close()`
  releases the `requests.Session` so an integration reload does not leak its
  connection pool.
- **L3 — no `print()`.** `signature_generator.get_signature` logs the failure
  through `_LOGGER.exception` instead of printing to stdout.
- **H3 support — no password, no login attempt.** `password` is typed
  `str | None` and documented as such, and `authenticate()` raises
  `FrigidaireException(..., error_code="reauth_required")` when the cached
  session is gone and no password is held, instead of POSTing an empty
  password. This is what lets the integration keep the password out of the
  config entry and prompt for it only when the session actually dies.
- **Our fix — a temporary answer is not a refused login.** `authenticate()`
  re-raises the active-session cap (cas_3403), a 423, a 429 or a 5xx from the
  stored-session check and keeps the session (the cap part is our version of
  upstream f5f387bcc). `_refresh_session()` keeps the refresh token for the same
  answers, for a 206, 408 or 425 and for a 200 it cannot read, and `authenticate()` raises them with
  their own status and code; any other refusal (400, 401, 403) and a readable 200
  without an `accessToken` still drop the token. `re_authenticate()` puts the old key back,
  also over the client-credentials token of a password login that failed midway, and
  `refresh_session_if_stale()` tries once per session key after such an answer.
  `parse_response` returns `_EmptyBody` (an empty dict) for a 200 with no body so
  the refresh can tell it from `{}`. `tests/test_temporary_refusals.py` covers it.
- **M4 — the refresh token is redacted too.** `refreshToken` is in
  `_REDACT_PAYLOAD_KEYS`, so a failed refresh no longer logs it.

## Keeping it current

Upstream releases do not land here automatically. To take a new upstream
version: copy the three modules over this directory, re-apply the changes above
(they are small and self-contained), bump "Vendored from version", and run
`.venv/bin/python -m pytest -q` — `tests/test_vendored_client.py` covers the TLS
and allowlist behaviour and will fail loudly if a fix is dropped.
