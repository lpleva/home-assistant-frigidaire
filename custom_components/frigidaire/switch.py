"""Switch entities for frigidaire integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import FrigidaireApplianceCoordinator
from .entity import FrigidaireEntity
from .helpers import execute_or_raise, normalize_enum_value, suggest_area
from .vendor import frigidaire
from .vendor.frigidaire import Component, Detail, Setting


@dataclass
class SwitchDescription:
    key: str
    name: str
    detail: Detail
    setting: Setting
    on_value: Any
    off_value: Any
    device_class: SwitchDeviceClass | None = None
    icon: str | None = None

    def make_action(self, turn_on: bool) -> list[Component]:
        return [Component(self.setting, self.on_value if turn_on else self.off_value)]


SWITCH_DESCRIPTIONS: dict[str, SwitchDescription] = {
    d.key: d
    for d in [
        SwitchDescription(
            key="clean_air_mode",
            name="Ionizer",
            detail=Detail.CLEAN_AIR_MODE,
            setting=Setting.CLEAN_AIR_MODE,
            on_value="ON",
            off_value="OFF",
            icon="mdi:air-purifier",
        ),
        SwitchDescription(
            key="display_light",
            name="Display Light",
            detail=Detail.DISPLAY_LIGHT,
            setting=Setting.DISPLAY_LIGHT,
            on_value=frigidaire.DisplayLight.ON,
            off_value=frigidaire.DisplayLight.OFF,
            icon="mdi:lightbulb-outline",
        ),
        SwitchDescription(
            key="ui_lock",
            name="Child Lock",
            detail=Detail.UI_LOCK_MODE,
            setting=Setting.UI_LOCK_MODE,
            on_value=True,
            off_value=False,
            device_class=SwitchDeviceClass.SWITCH,
            icon="mdi:lock",
        ),
    ]
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up frigidaire switch entities from a config entry."""
    coordinators: dict[str, FrigidaireApplianceCoordinator] = hass.data[DOMAIN][entry.entry_id]["coordinators"]
    appliances: list[frigidaire.Appliance] = hass.data[DOMAIN][entry.entry_id]["appliances"]
    # options is keyed by appliance_id -> {switch_key: bool}
    # No early return on empty options: the comprehension below already yields nothing,
    # and an unconditional switch added later would have been skipped silently.
    options: dict[str, dict[str, bool]] = entry.options

    entities = [
        FrigidaireSwitch(
            coordinators[appliance.appliance_id], SWITCH_DESCRIPTIONS[key], suggest_area(hass, appliance.nickname)
        )
        for appliance in appliances
        for key, enabled in options.get(appliance.appliance_id, {}).items()
        if enabled and key in SWITCH_DESCRIPTIONS
    ]

    async_add_entities(entities)


class FrigidaireSwitch(FrigidaireEntity, SwitchEntity):
    """A switch for a single Frigidaire boolean setting."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FrigidaireApplianceCoordinator,
        desc: SwitchDescription,
        suggested_area: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._client = coordinator.client
        self._appliance = coordinator.appliance
        self._desc = desc
        self._attr_unique_id = f"{self._appliance.appliance_id}_{desc.key}"
        self._attr_name = desc.name
        self._attr_device_class = desc.device_class
        self._attr_icon = desc.icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._appliance.appliance_id)},
            name=self._appliance.nickname,
            manufacturer="Frigidaire",
            model=self._appliance.appliance_type or None,
            suggested_area=suggested_area,
        )

    @property
    def _details(self) -> dict:
        return self.coordinator.data or {}

    @property
    def is_on(self) -> bool | None:
        raw = self._details.get(self._desc.detail)
        if raw is None:
            return None
        on_val = self._desc.on_value
        if isinstance(on_val, bool):
            # API may return a bool or a string "true"/"false"
            if isinstance(raw, bool):
                return raw == on_val
            return str(raw).upper() == "TRUE" if on_val else str(raw).upper() == "FALSE"
        # Both sides through the same normaliser: on_val may be a str enum member,
        # and str() of one is its qualified name, not its value (Python 3.11+).
        return normalize_enum_value(raw) == normalize_enum_value(on_val)

    def _execute(self, appliance: Any, action: Any) -> None:
        """Send a command; a refusal becomes a readable HomeAssistantError."""
        execute_or_raise(self._client, appliance, action, self.name, self._refresh_after_refusal)

    def _refresh_after_refusal(self) -> None:
        """Fetch the appliance again so a step that did go through shows now."""
        self.schedule_update_ha_state(force_refresh=True)

    def turn_on(self, **kwargs: Any) -> None:
        self._execute(self._appliance, self._desc.make_action(True))
        self.schedule_update_ha_state(force_refresh=True)

    def turn_off(self, **kwargs: Any) -> None:
        self._execute(self._appliance, self._desc.make_action(False))
        self.schedule_update_ha_state(force_refresh=True)
