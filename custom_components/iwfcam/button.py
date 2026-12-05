"""Button: set the camera clock to the time of the Home Assistant host.

The time is also set automatically at the start of every session; the button
is handy for a camera whose internet access is blocked and that nobody watches.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .entity import IWFCamEntity
from .protocol import CameraNotFoundError, LoginError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the time sync button."""
    async_add_entities([IWFCamSyncTimeButton(entry.runtime_data.coordinator)])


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
