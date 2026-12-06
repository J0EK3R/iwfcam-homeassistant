"""Buttons: set the camera clock, flip the picture, mirror the picture.

The time is also set automatically at the start of every session; the sync
button is handy for a camera whose internet access is blocked and that nobody
watches.

Flip and mirror are **toggles** in the camera and their state cannot be read
back, so they are buttons: every press sends exactly one command, never a
second one. Pressing twice restores the picture.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .entity import IWFCamEntity, async_apply_setting
from .protocol import CameraNotFoundError, LoginError, SettingCommand
from .protocol.settings import flip_command, mirror_command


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
