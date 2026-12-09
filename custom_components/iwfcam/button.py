"""Buttons: set the camera clock, flip the picture, mirror the picture, SD card format and refresh.

The time is also set automatically at the start of every session; the sync
button is handy for a camera whose internet access is blocked and that nobody
watches.

Flip and mirror are **toggles** in the camera and their state cannot be read
back, so they are buttons: every press sends exactly one command, never a
second one. Pressing twice restores the picture.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import IWFCamConfigEntry, IWFCamCoordinator, IWFCamStatusCoordinator
from .entity import IWFCamEntity, IWFCamFirmwareEntity, IWFCamRecordingsEntity, async_apply_setting
from .firmware import IWFCamFirmwareCoordinator
from .protocol import CameraNotFoundError, LoginError, SettingCommand
from .protocol.settings import flip_command, mirror_command
from .recordings import IWFCamRecordingsCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the time sync, flip and mirror buttons."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        [IWFCamSyncTimeButton(coordinator), IWFCamFlipButton(coordinator), IWFCamMirrorButton(coordinator)]
    )
    async_add_entities(
        [IWFCamFlashButton(entry.runtime_data.firmware), IWFCamDownloadFirmwareButton(entry.runtime_data.firmware)]
    )
    recordings = entry.runtime_data.recordings
    async_add_entities([IWFCamRebootButton(coordinator)])
    async_add_entities(
        [
            IWFCamFormatSdButton(recordings, entry.runtime_data.status_coordinator),
            IWFCamRefreshRecordingsButton(recordings),
        ]
    )


class IWFCamSyncTimeButton(IWFCamEntity, ButtonEntity):
    """Sends the time sync command (class 0x15, sub 2)."""

    _attr_translation_key = "sync_time"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "sync_time")

    async def async_press(self) -> None:
        try:
            await self.client.async_sync_time()
        except (CameraNotFoundError, LoginError, OSError) as err:
            raise HomeAssistantError(f"time sync failed: {err}") from err


class IWFCamToggleButton(IWFCamEntity, ButtonEntity):
    """Base of the picture toggle buttons: sends one settings command per press."""

    _attr_entity_category = EntityCategory.CONFIG
    _command: SettingCommand  # the toggle command this button sends

    async def async_press(self) -> None:
        await async_apply_setting(self.client, self._command)


class IWFCamFlipButton(IWFCamToggleButton):
    """Flips the picture upside down (class 8, sub 1); a second press undoes it."""

    _attr_translation_key = "flip_vertical"
    _attr_icon = "mdi:flip-vertical"
    _command = flip_command()

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "flip_vertical")


class IWFCamMirrorButton(IWFCamToggleButton):
    """Mirrors the picture left to right (class 8, sub 2); a second press undoes it."""

    _attr_translation_key = "mirror_horizontal"
    _attr_icon = "mdi:flip-horizontal"
    _command = mirror_command()

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "mirror_horizontal")


class IWFCamRebootButton(IWFCamEntity, ButtonEntity):
    """Restarts the camera (control class 0x50, sent twice).

    The camera restarts and its session port changes; the integration searches again by itself, so
    the entities are unavailable for a short time. No confirmation is needed, the camera recovers
    on its own.
    """

    _attr_translation_key = "reboot"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = ButtonDeviceClass.RESTART

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        try:
            await self.client.async_reboot()
        except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise HomeAssistantError(f"reboot failed: {err}") from err


class IWFCamFlashButton(IWFCamFirmwareEntity, ButtonEntity):
    """Flashes the firmware source selected in the "Firmware source" select entity.

    Official = latest official image, restore = the saved stock image, file = the
    local image of the options. Refused unless the "Allow firmware flashing"
    switch is on; see :mod:`.firmware` for the risks.
    """

    _attr_translation_key = "flash_firmware"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "flash_firmware")

    async def async_press(self) -> None:
        """Flash the selected source (errors surface as Home Assistant errors)."""
        await self.coordinator.async_flash(self.coordinator.source)


class IWFCamDownloadFirmwareButton(IWFCamFirmwareEntity, ButtonEntity):
    """Fetches the latest official firmware image now and caches it on disk.

    The same store logic as the automatic caching on the firmware poll, but it
    downloads again even when that version is already cached. It flashes nothing.
    """

    _attr_translation_key = "download_firmware"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:download"

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "download_firmware")

    async def async_press(self) -> None:
        """Refresh the cached image (errors surface as Home Assistant errors)."""
        await self.coordinator.async_download_stock()


class IWFCamFormatSdButton(IWFCamRecordingsEntity, ButtonEntity):
    """ERASES the SD card. Refused unless "Allow SD card format" is on, no format runs and a card is present.

    The arming is consumed by every attempt, so each format needs its own confirmation. There is
    deliberately no format service.
    """

    _attr_translation_key = "format_sd_card"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:sd"

    def __init__(self, coordinator: IWFCamRecordingsCoordinator, status: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "format_sd_card")
        self._status = status

    @property
    def available(self) -> bool:
        """Always available, so that a refused press explains itself."""
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_format(self._status.async_refresh)


class IWFCamRefreshRecordingsButton(IWFCamRecordingsEntity, ButtonEntity):
    """Reads the recordings list now (it is read every 15 minutes otherwise)."""

    _attr_translation_key = "refresh_recordings"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: IWFCamRecordingsCoordinator) -> None:
        super().__init__(coordinator, "refresh_recordings")

    @property
    def available(self) -> bool:
        """Always available: a failed list is the reason to press it again."""
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_list_failed")
