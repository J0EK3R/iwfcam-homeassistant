"""Switches: night vision (IR), the status LED, the record audio / loop settings and the format arming.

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
from .entity import (
    IWFCamFirmwareEntity,
    IWFCamRecordingsEntity,
    IWFCamStatusEntity,
    async_apply_ir_change,
    async_apply_sd_change,
    async_apply_setting,
)
from .firmware import IWFCamFirmwareCoordinator
from .protocol import IrChange, SdMutation, SettingCommand
from .protocol.sdcard import DEFAULT_IR_OFF, DEFAULT_IR_ON, IR_MODE_ACTIVE
from .protocol.settings import night_vision_command, status_led_command
from .recordings import IWFCamRecordingsCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the two switches of one camera."""
    coordinator = entry.runtime_data.status_coordinator
    async_add_entities([IWFCamNightVisionSwitch(coordinator), IWFCamStatusLedSwitch(coordinator)])
    async_add_entities(
        [IWFCamRecordAudioSwitch(coordinator), IWFCamRecordLoopSwitch(coordinator), IWFCamIrScheduleSwitch(coordinator)]
    )
    async_add_entities([IWFCamFirmwareArmSwitch(entry.runtime_data.firmware)])
    recordings = entry.runtime_data.recordings
    async_add_entities([IWFCamFormatArmSwitch(recordings)])
    entry.async_on_unload(recordings.format_guard.disarm)  # cancel the expiry timer on unload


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


class IWFCamSdSettingSwitch(IWFCamStatusEntity, SwitchEntity):
    """Base of the SD card record settings (audio, loop): written by read-modify-write with read-back.

    Derived from static analysis and not verified on real hardware (docs/sdcard.md).
    """

    _attr_entity_category = EntityCategory.CONFIG
    # Shown in the attributes (translated): the write is not verified on real hardware yet.
    _attr_extra_state_attributes = {"verification": "unverified"}
    _field: str  # attribute of CameraStatus holding the state
    _mutation: str  # keyword of SdMutation this switch sets

    def _status_value(self) -> bool | None:
        return getattr(self.coordinator.data, self._field, None)

    @property
    def is_on(self) -> bool | None:
        """The state the camera reported last."""
        return self._status_value()

    async def _async_set(self, on: bool) -> None:
        await async_apply_sd_change(self.coordinator.client, SdMutation(**{self._mutation: on}))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)


class IWFCamRecordAudioSwitch(IWFCamSdSettingSwitch):
    """Record audio with the video (bRecVoice)."""

    _attr_translation_key = "record_audio"
    _attr_icon = "mdi:microphone"
    _field = "rec_audio"
    _mutation = "voice"

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "record_audio")


class IWFCamRecordLoopSwitch(IWFCamSdSettingSwitch):
    """Overwrite the oldest recordings when the card is full (loop recording, bRecLoop)."""

    _attr_translation_key = "record_loop"
    _attr_icon = "mdi:backup-restore"
    _field = "rec_loop"
    _mutation = "loop"

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "record_loop")


class IWFCamIrScheduleSwitch(IWFCamStatusEntity, SwitchEntity):
    """Night-vision schedule on / off (mode 2 / 0); the window itself is set with the two time entities.

    Turning it off keeps the window, turning it on uses the window the camera holds. If the camera
    holds no window yet, 19:15-05:15 is written with it. Written by read-modify-write with read-back;
    derived from static analysis and not verified on real hardware (docs/sdcard.md).
    """

    _attr_translation_key = "ir_schedule"
    _attr_icon = "mdi:weather-night"
    _attr_entity_category = EntityCategory.CONFIG
    # Shown in the attributes (translated): the write is not verified on real hardware yet.
    _attr_extra_state_attributes = {"verification": "unverified"}

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "ir_schedule")

    def _status_value(self) -> int | None:
        return getattr(self.coordinator.data, "ir_mode", None)

    @property
    def is_on(self) -> bool | None:
        """True while the schedule is active (mode other than 0)."""
        mode = self._status_value()
        return None if mode is None else mode != 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Activate the schedule; an empty mask gets the default window with it."""
        status = self.coordinator.data
        if status is not None and status.ir_words == (0, 0, 0):
            change = IrChange(mode=IR_MODE_ACTIVE, on_min=DEFAULT_IR_ON, off_min=DEFAULT_IR_OFF)
        else:
            change = IrChange(mode=IR_MODE_ACTIVE)
        await async_apply_ir_change(self.coordinator.client, change)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the schedule off (mode 0), the window is kept."""
        await async_apply_ir_change(self.coordinator.client, IrChange(mode=0))


class IWFCamFormatArmSwitch(IWFCamRecordingsEntity, SwitchEntity):
    """Confirmation for the SD card format: off by default and off after restarts.

    Turning it on allows ONE format for the next 60 seconds; it switches itself off when the time
    runs out and after every format attempt. The "Format SD card" button refuses while it is off.
    """

    _attr_translation_key = "sd_format_armed"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:alert-octagon"

    def __init__(self, coordinator: IWFCamRecordingsCoordinator) -> None:
        super().__init__(coordinator, "sd_format_armed")

    async def async_added_to_hass(self) -> None:
        """Follow the arming state, which also changes by the expiry timer."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.format_guard.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Always available: arming does not need the list."""
        return True

    @property
    def is_on(self) -> bool:
        """True while a format is allowed."""
        return self.coordinator.format_guard.armed

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Allow a format for the next 60 seconds."""
        self.coordinator.format_guard.arm()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Forbid the format again."""
        self.coordinator.format_guard.disarm()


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
