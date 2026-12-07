"""Switches: night vision (IR) and the status LED of the camera.

Both are confirmed switches: the command is acknowledged by the camera, which
then pushes its settings record; the switch shows what the camera reports, not
what was asked for. When the state did not change, the action fails.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import IWFCamConfigEntry, IWFCamStatusCoordinator
from .entity import IWFCamFirmwareEntity, IWFCamStatusEntity, async_apply_setting
from .firmware import IWFCamFirmwareCoordinator
from .protocol import SettingCommand
from .protocol.settings import night_vision_command, status_led_command


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the two switches of one camera."""
    coordinator = entry.runtime_data.status_coordinator
    async_add_entities([IWFCamNightVisionSwitch(coordinator), IWFCamStatusLedSwitch(coordinator)])
    async_add_entities([IWFCamFirmwareArmSwitch(entry.runtime_data.firmware)])


class IWFCamSettingSwitch(IWFCamStatusEntity, SwitchEntity):
    """Base of the confirmed switches: one boolean field of the camera status."""

    _field: str  # attribute of CameraStatus holding the state
    _command: Callable[[bool], SettingCommand]  # builds the on / off command

    def __init__(self, coordinator: IWFCamStatusCoordinator, key: str) -> None:
        super().__init__(coordinator, key)

    def _status_value(self) -> bool | None:
        return getattr(self.coordinator.data, self._field, None)

    @property
    def is_on(self) -> bool | None:
        """The state the camera reported last."""
        return self._status_value()

    async def _async_set(self, on: bool) -> None:
        """Send the command and require that the camera reports the new state."""
        field = self._field
        confirmed = await async_apply_setting(
            self.coordinator.client,
            self._command(on),
            confirm=lambda status: getattr(status, field) is on,
        )
        if not confirmed:
            # Keep the old value: the camera acknowledged but did not change.
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="setting_not_confirmed")

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)


class IWFCamNightVisionSwitch(IWFCamSettingSwitch):
    """Night vision: IR LEDs and IR cut filter (class 0x13, sub 3 / 4)."""

    _attr_translation_key = "night_vision"
    _attr_icon = "mdi:weather-night"
    _field = "night_vision"
    _command = staticmethod(night_vision_command)

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "night_vision")


class IWFCamStatusLedSwitch(IWFCamSettingSwitch):
    """The red status LEDs of the camera (class 0x13, sub 5)."""

    _attr_translation_key = "status_led"
    _attr_entity_category = EntityCategory.CONFIG
    _field = "status_led"
    _command = staticmethod(status_led_command)

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "status_led")



class IWFCamFirmwareArmSwitch(IWFCamFirmwareEntity, SwitchEntity):
    """Confirmation for flashing: off by default and switched off again after every flash attempt.

    Flashing is unvalidated on real hardware and can brick the camera, so the
    update entity and the flash button refuse to work until this switch is on.
    """

    _attr_translation_key = "firmware_flash_armed"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:alert-octagon"

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware_flash_armed")

    @property
    def is_on(self) -> bool:
        """True while flashing is armed."""
        return self.coordinator.armed

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Arm flashing (the user confirms the risk)."""
        self.coordinator.armed = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disarm flashing."""
        self.coordinator.armed = False
        self.async_write_ha_state()
