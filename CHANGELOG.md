# Changelog

## Unreleased

- A temporary answer from Electrolux no longer asks for the Frigidaire password. The active-session cap (cas_3403), a rate limit (429, 423) or a server error (5xx) was read as a dead login in two places, although the session was fine.
  - The check of a stored session at startup: it now stops there, reports the answer as it came, keeps the session key and the refresh token, and sends no refresh and no login. Before, the client went on to mint another session, which is what the cap punishes. The cap part is our version of upstream f5f387bcc (#206, the library's fix), not a cherry-pick; the rest of this entry is our own fix.
  - The token refresh: the same answers, a 206, 408 or 425, and a 200 whose body is empty or cannot be read, keep both tokens and are raised with their own status and code. Before, any of them dropped the refresh token and ended as `reauth_required`. The entities go unavailable, the next poll retries, and at startup Home Assistant retries the setup. A real refusal (400, 401, 403, or a readable 200 with no accessToken, now including `null`, a list or a string, which used to raise an AttributeError) still drops the token and asks for the password, and an outage is still `network_unreachable`.
  - The early refresh in a session's last hour: after a temporary answer the token is kept and requests go ahead on the current key. It is tried once per session key, so a poll every 30 seconds does not become a refresh every 30 seconds; the session is renewed when the key expires.
  - A command that ends in one of these answers does not fetch the appliance again (423, 408 and 425 join 429 there), and the error text says the sign-in is kept, without promising a retry, since a failed command is not sent again.
  - A password login that fails after its first step puts the old session key back instead of leaving the temporary client-credentials token in its place.
  - The refresh token no longer reaches the log. A failed request logs its payload with the credentials redacted, and `refreshToken` was missing from that list, so a refresh that failed on an outage or a server error wrote the token at WARNING.
  - Tests: `tests/test_temporary_refusals.py` covers each answer on the client alone and through Home Assistant on the real client (a poll, a setup, and the recovery after), and one test in `tests/test_vendored_client.py` covers the log.
- A command Electrolux refuses still refreshes the appliance at once. An operation can be several commands (the dehumidifier's mode change powers it on first; a target humidity in a mode that ignores it switches to Dry first), and when a later command was refused the earlier ones had still taken effect, but the dashboard kept the old state until the next poll. Now the same "<device> refused the command: ..." error reaches the user and the appliance is fetched again right away, for the dehumidifier, the air conditioner and the switches. Only a refusal does this (a 4xx answer other than 401, 403, 408, 423, 425 and 429): after a rate limit, the active-session cap (cas_3403), a login problem, a server error or an outage, another request would only add load or trip the cap again, so nothing extra is fetched. An accepted command is unchanged (one fetch per operation). Our version of one part of upstream 325d186fa (#185); its API key sign-in is a separate question for Lukas. Sixteen tests.
- The `frigidaire.set_fan_mode` action accepts only `low`, `medium` or `high` and refuses anything else with a validation error naming the allowed values; it used to take any text and silently do nothing for an unknown one. Its form offers a dropdown of the three speeds and only Frigidaire dehumidifiers as targets. Nothing in the house calls the action (checked in automations.yaml, scripts.yaml and scenes.yaml). Likewise `humidifier.set_mode` with a mode the dehumidifier does not have (core passes any string through to the entity) now fails with "\"turbo\" is not a dehumidifier mode. Choose one of: normal, boost, auto, sleep." instead of silently doing nothing; the TV-pause automation only ever restores one of those four. Our version of one part of upstream 4f53b4c8b (#192); the rest of that commit (translated entity names, icon translations, the quality-scale file, the device-delete hook and more) is built on upstream's rewrite and was not taken. Eleven tests.
- The air conditioner entity provides Home Assistant 2026.11's `native_*` temperature properties (`native_temperature_unit`, `native_current_temperature`, `native_target_temperature`) and keeps the three old names as aliases that return the native twin.
  - What changed: each property body moved to its `native_` name, and the entity's own code (the setpoint limits, the unit sent to Electrolux with a setpoint, the setpoint re-sent after power-on) reads the native names. No logic changed. The entity never provided `target_temperature_high` or `target_temperature_low`, so those are untouched.
  - Why: Home Assistant 2026.11 renamed the properties and reads only the native ones (its `climate/entity.py` turns each old name into a `DeprecatedEntityProperty` that stops working in 2027.11), and on 2026.11.1 the house logged "FrigidaireClimate provides the deprecated temperature_unit ... use native_temperature_unit" for each of the three. Home Assistant 2026.10 has no `native_*` and reads only the old names. With both in the class, 2026.10 keeps working and 2026.11 logs nothing.
  - Checked on Home Assistant 2026.11.1 by importing the class outside the test harness, which only runs 2026.10.4 so far: three warnings before, none after. The aliases can go once the minimum Home Assistant is 2026.11.
  - Tests: twelve cases. Each native property and its old name in Fahrenheit and Celsius, the Fahrenheit fallback, the optimistic setpoint under both names, the unit and limits sent for a setpoint in each unit, a check that every old name the class defines has its native twin, and a check that defining the class logs no "provides the deprecated" line (it passes trivially on 2026.10.4, which has no such check).
- HTTP 206 on the appliance-list poll stays a failure, and the temporary diagnostic from 0.2.9 is removed.
  - What was captured: three 206 answers between 2026-11-10 3:17 PM and 2026-11-11 5:49 AM, 717 bytes each, and one 200 to compare, 2,610 bytes.
  - What a 206 is: a partial appliance list. It has the same top-level keys as a 200, but `properties.reported` holds 4 of the 200's 28 properties: `ambientTemperatureC`, `sensorHumidity`, `waterTankFull` and `networkInterface`.
  - What it lacks: `mode`, `applianceState`, `targetHumidity`, `fanSpeedSetting`, `filterState`, `uiLockMode` and the rest, and `properties.desired` is empty. Accepted, it would leave the dehumidifier without its on/off state, mode and setpoint.
  - The decision: Lukas's rule of 2026-10-09 was "same shape as the 200 = accept, different = keep retrying". The shape is different, so the client refuses a 206 as before. It retries once within the poll, and Home Assistant polls again after that.
  - Logging: no response body is logged any more. The body-free line from 0.2.7 (status, error code, byte count) stays.
  - Tests: the four diagnostic tests are replaced by nine cases. A partial 206 is refused with status 206. A 206 and a 503 are both retried once on the same session with no new login. A 206 and a 503 poll both make the entities unavailable with no password prompt, and the next poll brings them back unchanged. No key or value of a 200 or 206 body reaches the log at any level, and the check that proves it is itself tested.
- The minimum Home Assistant in `hacs.json` rises from 2025.8.0 to 2026.9.0. `sensor.py` has imported `UnitOfDensity` since 0.2.0, and core only gained it in 2026.7.0 (it is absent from every 2026.6.x tag), so HACS was offering releases to installs on 2025.8 through 2026.6 that could not load them (upstream hit this as #176). The code needs 2026.7.0; 2026.9.0 is set to match upstream's `hacs.json`, two releases stricter than the code requires. A new `scripts/check_minimum_home_assistant.py` holds the code to that promise. Its default run needs only the standard library: it reads the minimum, walks every `from homeassistant ... import` in the integration, and fails when a name with a known first release (`UnitOfDensity` 2026.7, `OptionsFlowWithReload` 2025.8) needs a newer release than the minimum. `--import` adds upstream's check, importing every module of the integration, and refuses to run unless the installed Home Assistant is the minimum's release. Re-implemented from upstream #177 (1e22d8be8), not merged; upstream's GitHub Actions job that installs the minimum release is not taken, and upstream's claim that `UnitOfDensity` dates from 2026.9 was wrong. Nine tests, the import one skipped unless the minimum's release is installed (it is, in this fork's test venv).
- Every entity backed by the appliance's reported properties (the dehumidifier and climate entities, the temperature, humidity, PM2.5, Wi-Fi and filter-runtime sensors, the bucket, check-filter and compressor-estimate binary sensors, the switches and the AC timers) is unavailable while the cloud reports the appliance disconnected. On 2026-10-21 at 12:26 AM the basement dehumidifier was unplugged: its connectivity sensor read off, but the cloud kept serving the last reported properties, so `humidifier.dehumidifier` showed "on" at a frozen 42 % and 71.6 °F all night, and the sensors did the same. The check lives in one base class (`entity.py`, `FrigidaireEntity`) that every entity derives from except the connectivity sensor, which keeps reading off. A model that reports no `connectionState` keeps today's behaviour, and the next connected poll brings the entities back with live values, no restart. A side effect worth knowing: Home Assistant does not deliver a service call to an unavailable entity, so a command sent while the appliance is unplugged is dropped rather than queued at Electrolux. Six tests.
- Saving options reloads the entry through Home Assistant's `OptionsFlowWithReload` instead of an update listener registered in `__init__`, and re-authentication now schedules its own reload whether or not the entry changed (when it did change, the listener used to do it). Home Assistant 2026.12 stops reloading entries that carry an update listener, from the options flow and from a reauth flow alike, so the 0.2.3 arrangement would have stopped working then. Re-implemented from upstream #169 (ea8d49660), not merged. The minimum Home Assistant in `hacs.json` rises from 0.96.0 to 2025.8.0, the first release with `OptionsFlowWithReload`. One test added, two extended: no "update listener" warning is logged, a reauth that changes the entry still ends with the entry loaded on the fresh session key, and saving options still reloads.

## 0.2.9

- A network outage during the session refresh is reported as an outage, not as an expired login. On 2026-10-09 at 8:47 AM a two-minute router reboot hit a poll: the request timed out, the retry could not connect, and the client's re-authentication tried the refresh token, could not reach Electrolux, then fell through to "Session expired and no password is held" (`reauth_required`, status 401) for a session that was fine. It now raises `error_code="network_unreachable"` with no status code, chained to the transport error, so the coordinator backs off and retries on the next poll. The refresh token is kept, and the session key that re-authentication cleared is put back. An outage while checking a cached key also keeps the key instead of dropping it. A refresh token Electrolux actually refuses (401, `invalid_grant`) still asks for the password. Four tests.
- TEMPORARY diagnostic, to be removed once a 206 has been captured: when the appliance-list poll (GET `/appliance/api/v2/appliances`, the request behind both "Error fetching frigidaire account data" and "Error requesting frigidaire Dehumidifier data") gets HTTP 206, the full body is logged at WARNING as "Frigidaire 206 body (temporary diagnostic): ...", and the first 200 body of the same request in each Home Assistant run is logged once for comparison. Any key named like a token, password or secret is redacted at any depth; request headers and the auth endpoints are never logged. A 206 is still treated as a failure. Four tests.

## 0.2.8

- Upstream 0.1.51 (#159) rewrote the integration onto the `frigidaire` 1.0.0 PyPI library and was reviewed commit by commit, not merged: that library still disables TLS verification on every request, silences the insecure-request warning process-wide, follows redirects, prints from the signature generator and writes the session file world-readable, and the rewrite stores the account password in the config entry again. Those are findings C1, H1, H3, H4 and L3 of the 0.2.0 audit, so the fork stays on its vendored, hardened client. Three small pieces that do not depend on the library were taken:
  - The dehumidifier's room humidity is Home Assistant's own `current_humidity` property instead of a hand-written state attribute, so the humidifier card and `humidifier` conditions read it, and it goes through the same 0-100 % range check as the humidity sensor (a placeholder reading is left out rather than shown). The attribute name on the entity is unchanged.
  - Diagnostics also redact `TimeZoneStandardName` and `TimeZoneDaylightRule`, which narrow down where the house is.
  - Every entity's device carries the reported model name, so the device page shows it.
- Four tests.

## 0.2.7

- A refused request is logged with the client's own body-free detail line ("Request failed with status 206 (error=None, 4812 bytes)"): the status, the platform error code and the byte count. On 2026-09-19 Electrolux answered two polls with 206 and nothing recorded whether those carried the appliance list or a stub, so no decision on accepting 206 could be made. Other exception text is still kept out of the log. One test.

## 0.2.6

- The 12-hour session renewal is silent. The client now records when a session key was minted (`session_issued_at`, stored beside the key and refresh token) and mints the next one an hour before expiry, ahead of the next request, so the routine renewal no longer starts with a refused request. If a request is refused with a 401 anyway (a session that expired while Home Assistant was down, say), the vendored client logs it at DEBUG instead of WARNING with a traceback; the refresh-then-retry that follows is unchanged, and every other failure (an outage, a 5xx, a malformed body) keeps its warning. Eighteen such warnings a week were noise and once misled the weekly health check.
- A refresh attempt that fails because the network is down keeps the refresh token. Before, any failure dropped it, so an outage at the wrong moment turned into a password prompt at the next expiry.
- Eight tests.

## 0.2.5

- An internet outage no longer asks for the Frigidaire password. On 2026-09-16 at 1:20 AM a three-minute outage hit while the client was re-authenticating; the resulting exception carried no error code but its wording matched the "Failed to authenticate" fallback in `is_auth_failure`, so the coordinator raised `ConfigEntryAuthFailed`, opened a re-login flow and stopped polling. The classifier is now structural only (a wrong password always arrives as `invalid_credentials` / 401 from the vendored client; the wording-only messages are malformed or missing responses), and a requests `ConnectionError` or `Timeout` anywhere in the exception chain settles it as "cannot connect" first. The coordinator then backs off as it does for any transient failure. Five tests.

## 0.2.4

- A command Electrolux refuses (a target humidity while the unit is in Auto mode, say) now reaches the dashboard as "Dehumidifier refused the command: Request failed with status 400 (...)" instead of "Unexpected exception" with a traceback in the log. Every command the humidifier, climate and switch entities send goes through one helper; two tests.

## 0.2.3

- Display light switch: the appliance reports and accepts `DISPLAY_LIGHT_1` / `DISPLAY_LIGHT_0`, not `ON` / `OFF`, so the switch showed the wrong state and its commands were rejected. Taken from upstream 0.1.49 (#158), with the vendored client's new `DisplayLight` enum (upstream client 0.18.54) and upstream's seven switch tests. The ionizer and child-lock switches are unchanged.
- Re-authentication no longer reloads the entry from the config flow. Home Assistant 2026.9 warns that an integration with an update listener must let the listener schedule the reload, and 2026.12 stops reloading from the flow. The reauth step updates the entry (the listener reloads it) or, when nothing in the entry changed, schedules the reload itself.
- Tests run on the Home Assistant 2026.9 test package (`pytest-homeassistant-custom-component` 0.13.364; the options-flow test uses `probatio` instead of the removed `voluptuous_serialize`), from upstream 0.1.50 (#165). Upstream's daily deprecation-scanning GitHub workflow (#163) was reviewed and not taken: this fork's weekly health check reads the same warnings from the running Home Assistant.

## 0.2.2

- Session keys turn out to live 12 hours, not "a long time", so the no-password design of 0.2.0 asked for the password twice a day. The client now keeps the refresh token Electrolux issues with each session key (stored beside it, owner-only) and uses it to mint the next key itself, the way Electrolux's own app does; the reauth prompt is only for a refresh Electrolux refuses. Auth files from before this load with no refresh token and get one on the next login. Three tests.

## 0.2.1

- Config flow: mark username and password as required in the form schema, so an empty password is refused by the form instead of crashing validation with a KeyError ("Could not parse the Frigidaire appliance list: 'password'").

## 0.2.0 — 2026-09-07

A security and correctness release answering a full audit of the integration and the
`frigidaire` PyPI client it used. Every finding is listed with its audit ID.

Start here if you are upgrading: **your Frigidaire password is no longer stored in Home
Assistant**, the session key moves to `.storage/` with mode 0600, and new entities get
device-prefixed names. The README's "Upgrading to 0.2.0" section covers what you might
notice.

### Critical

- **C1 — TLS certificate verification was disabled on every request, including the POST
  carrying the account email and password, and the host for that POST was taken from a
  response fetched over the same unverified connection.** The client is now vendored into
  `custom_components/frigidaire/vendor/frigidaire/` (upstream 0.18.53, MIT, changes
  recorded in `vendor/frigidaire/VENDORED.md`) and `manifest.json` no longer installs it
  from PyPI. In the vendored copy: `verify=False` is gone from all three request methods,
  the session wrapper rejects any attempt to reintroduce it, and the Gigya identity domain
  and the regional API base URL are validated against an allowlist of Electrolux and Gigya
  hosts before any credential is sent. Every request URL is re-checked at send time, which
  also covers a tampered base URL restored from the caller's own cache, and redirects are
  not followed — the allowlist checks the URL this client builds, and `requests` replays
  the body of a 307/308, which for the login call is the password.

### High

- **H1** — the import-time `urllib3.disable_warnings(InsecureRequestWarning)` call, which
  silenced insecure-request warnings for every other integration in the process, is gone.
- **H2** — authentication failures raise `ConfigEntryAuthFailed` from both setup and the
  coordinator, and the config flow gained `reauth` / `reauth_confirm` steps. A password
  change now shows a "re-enter your credentials" card instead of retrying forever with no
  way to fix it from the UI.
- **H3** — the config entry stores only the username. The session key is the credential the
  integration runs on; the password is asked for only when that key stops working. Entries
  created by older versions are migrated to config-entry version 2, which drops the stored
  password. Adding an account (or re-authenticating) always mints a fresh session rather
  than reusing a cached one, so the password you type is actually checked.
- **H4** — the session key is written atomically, mode 0600, into `.storage/` instead of
  world-readable next to `configuration.yaml`. The old files are migrated once and deleted,
  the staged copy the config flow writes is removed once the entry has its own, and
  deleting the integration deletes the key with it.
- **H5** — `set_humidity` switches the appliance to Dry only when the active mode ignores
  the setpoint, and refreshes once instead of three times. A unit in Continuous stays in
  Continuous when the humidity slider moves.
- **H6** — a cloud record missing `applianceData` no longer raises `KeyError` and takes the
  whole appliance list (and setup) with it: the record is skipped with a warning, and setup
  treats any unexpected exception as a retryable condition.

### Medium

- **M1** — `climate.temperature_unit` falls back to Fahrenheit instead of raising
  `KeyError` when the appliance omits `temperatureRepresentation`.
- **M2** — an unmapped mode warns once per distinct value rather than on every poll, and
  the dehumidifier's `FANONLY` is mapped rather than warned about.
- **M3** — the vendored client logs through a module logger, so `logger:` configuration in
  Home Assistant can control its verbosity.
- **M4** — the two `authenticate()` failures report the response's key names and error code
  instead of interpolating a body that carries session tokens.
- **M5** — the reserved `diagnostics.py` filename now holds a real diagnostics platform
  (redacted entry, coordinator state, and reported properties). The value parsers that used
  to occupy it moved to `parsers.py`.
- **M6** — every entity sets `has_entity_name`, so names and entity IDs carry the device and
  a second appliance no longer produces `binary_sensor.connectivity_2`.
- **M7** — the dehumidifier's write paths are tested: rounding, mode preservation, power
  commands, the delayed-start case, the mode round trip, and the warn-once behaviour.
- **M8** — auth failures are classified on `status_code` / `error_code` rather than by
  matching English text in a library message, with the string kept only as a fallback.
- **M9** — the rate limiter no longer sleeps while holding its lock, and setup uses a 30s
  timeout with one in-library retry so a hung endpoint cannot pin an executor thread for
  minutes.
- **M10** — the process-global limiter and re-auth lock are keyed by a hash rather than the
  account's email address, and unloading the entry closes the `requests.Session` that every
  reload used to leak.

### Low

- **L1** — the commented-out `fan_modes` block is replaced by the reason fan speed lives on
  the custom service.
- **L2** — six copies of the enum normalizer collapse into `helpers.normalize_enum_value`.
- **L3** — `signature_generator` logs its failure instead of `print()`ing it to stdout.
- **L4** — Smart gets its own Home Assistant mode, so selecting the displayed mode no longer
  switches the appliance out of Smart.
- **L5** — the switch platform's dead early return on empty options is gone.
- **L6** — the config flow names the parse failures it expects and keeps the exception chain
  (which can carry a response body) out of the log.
- **L7** — the options flow aborts with a message instead of raising `KeyError` when the
  entry is not loaded.
- **L8** — `DELAYED_START` no longer falls through both power checks: `set_mode` leaves a
  pending start timer alone instead of cancelling it.

### Also fixed, from the review of these fixes

- Redirects are no longer followed on any request (see C1 above).
- An unexpected setup failure is logged with its traceback before it becomes a retry, so a
  bug in the integration cannot hide behind a silent retry loop.
- Adding an account no longer validates the typed password against a cached session key,
  which accepted a wrong password and could reuse another account's session.
- `Smart` and `Fan` stay in the dehumidifier's mode list once the unit has been seen in
  them, instead of vanishing as soon as you switch away.
- The deprecated `CONCENTRATION_MICROGRAMS_PER_CUBIC_METER` constant (which logged a
  warning naming this integration on every start) is replaced by `UnitOfDensity`.
- A retried appliance command carries the newly minted session key rather than the dead one.
- Response bodies are kept out of every client exception message, not just the two in the
  login flow.
- Diagnostics redact an appliance nickname that is really the appliance id.

### Testing

133 tests before, 234 after. New coverage: the vendored client's TLS, host allowlist and
response parsing; the reauth flow and the session-cap case that must not trigger it; the
auth file's permissions and migration; the dehumidifier write paths; and the diagnostics
platform's redaction; the user config flow, which had no tests at all; and the entry
migration and removal paths.

The PyPI `frigidaire` wheel is uninstalled from the development venv and a test asserts it
is not importable, so the suite proves the vendored copy is the one in use rather than
quietly falling back to the package with `verify=False`.
