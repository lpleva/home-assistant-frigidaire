"""A command Electrolux refuses reaches the user as a sentence, not a traceback."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from payloads import DEHUMIDIFIER, LEGACY_AC, with_reported

from custom_components.frigidaire.vendor import frigidaire


def dehumidifier_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("humidifier", "frigidaire", "DH-1")
    assert entity_id is not None
    return entity_id


async def test_refused_command_is_a_home_assistant_error(hass: HomeAssistant, setup_entry) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER])
    stub.command_error = frigidaire.FrigidaireException(
        "Request failed with status 400 (error=ocp_020300, 74 bytes)", status_code=400, error_code="ocp_020300"
    )

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "humidifier", "set_humidity", {"entity_id": dehumidifier_id(hass), "humidity": 50}, blocking=True
        )

    assert excinfo.value.translation_key == "command_refused"
    assert excinfo.value.translation_placeholders["device"]
    assert "ocp_020300" in excinfo.value.translation_placeholders["error"]
    assert stub.commands == []


async def test_accepted_command_still_goes_through(hass: HomeAssistant, setup_entry) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER])

    await hass.services.async_call(
        "humidifier", "set_humidity", {"entity_id": dehumidifier_id(hass), "humidity": 50}, blocking=True
    )

    assert ("targetHumidity", 50) in stub.commands


# --- A refused command still refreshes the appliance (upstream 325d186fa) -------------
# Requirements 7 and 8: the refusal still reaches the user as the same sentence, and the
# appliance is fetched again at once, so a step of the same operation that did go through
# shows without waiting for the next poll.

REFUSAL = frigidaire.FrigidaireException(
    "Request failed with status 400 (error=ocp_020300, 74 bytes)", status_code=400, error_code="ocp_020300"
)


def refuse_setting(stub, setting: str) -> None:
    """Make the stub refuse any command that carries `setting`; the others go through."""
    original = stub.execute_action

    def execute_action(appliance, action):
        if any(component.name == setting for component in action):
            raise REFUSAL
        original(appliance, action)

    stub.execute_action = execute_action


async def test_a_refused_mode_after_a_power_on_still_refreshes(hass: HomeAssistant, setup_entry) -> None:
    """Power-on goes through, the mode is refused: the dashboard learns the unit is on now."""
    _entry, stub = await setup_entry([with_reported(DEHUMIDIFIER, applianceState="OFF")])
    refuse_setting(stub, frigidaire.Setting.MODE.value)
    fetches = stub.raw_fetch_count

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "humidifier", "set_mode", {"entity_id": dehumidifier_id(hass), "mode": "boost"}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert excinfo.value.translation_key == "command_refused"
    assert stub.commands  # the power-on was sent
    assert stub.raw_fetch_count == fetches + 1


async def test_a_refused_humidity_still_refreshes(hass: HomeAssistant, setup_entry) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER])
    stub.command_error = REFUSAL
    fetches = stub.raw_fetch_count

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "humidifier", "set_humidity", {"entity_id": dehumidifier_id(hass), "humidity": 50}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stub.raw_fetch_count == fetches + 1


async def test_a_refused_switch_command_still_refreshes(hass: HomeAssistant, setup_entry) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER], options={"DH-1": {"display_light": True}})
    stub.command_error = REFUSAL
    fetches = stub.raw_fetch_count
    entity_id = er.async_get(hass).async_get_entity_id("switch", "frigidaire", "DH-1_display_light")

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert excinfo.value.translation_key == "command_refused"
    assert stub.raw_fetch_count == fetches + 1


async def test_a_refused_air_conditioner_command_still_refreshes(hass: HomeAssistant, setup_entry) -> None:
    _entry, stub = await setup_entry([LEGACY_AC])
    stub.command_error = REFUSAL
    fetches = stub.raw_fetch_count
    entity_id = er.async_get(hass).async_get_entity_id("climate", "frigidaire", "AC-LEGACY-1")

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "fan_only"}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert excinfo.value.translation_key == "command_refused"
    assert stub.raw_fetch_count == fetches + 1


async def test_an_accepted_command_refreshes_once(hass: HomeAssistant, setup_entry) -> None:
    """Requirement 8: unchanged, one fetch for the whole operation."""
    _entry, stub = await setup_entry([with_reported(DEHUMIDIFIER, applianceState="OFF")])
    fetches = stub.raw_fetch_count

    await hass.services.async_call(
        "humidifier", "set_mode", {"entity_id": dehumidifier_id(hass), "mode": "boost"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stub.raw_fetch_count == fetches + 1


# Only a refused command (a 4xx other than 401, 403, 408, 423, 425 and 429) is followed by a fetch: a rate
# limit, the session cap, a server error or an outage would only be made worse by another
# request, and the next poll comes anyway.


@pytest.mark.parametrize(
    ("status_code", "error_code"),
    [(429, None), (423, None), (408, None), (425, None), (400, "cas_3403"), (403, "cas_3403"), (500, None), (503, None), (401, "reauth_required"), (None, "network_unreachable")],
)
async def test_no_refresh_after_a_rate_limit_session_cap_server_error_or_outage(
    hass: HomeAssistant, setup_entry, status_code, error_code
) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER])
    stub.command_error = frigidaire.FrigidaireException("failed", status_code=status_code, error_code=error_code)
    fetches = stub.raw_fetch_count

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "humidifier", "set_humidity", {"entity_id": dehumidifier_id(hass), "humidity": 50}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert excinfo.value.translation_key == "command_refused"
    assert stub.raw_fetch_count == fetches


@pytest.mark.parametrize("status_code", [400, 404, 409, 422])
async def test_a_refusal_status_refreshes(hass: HomeAssistant, setup_entry, status_code) -> None:
    _entry, stub = await setup_entry([DEHUMIDIFIER])
    stub.command_error = frigidaire.FrigidaireException("refused", status_code=status_code, error_code="ocp_020300")
    fetches = stub.raw_fetch_count

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "humidifier", "set_humidity", {"entity_id": dehumidifier_id(hass), "humidity": 50}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stub.raw_fetch_count == fetches + 1

