"""Select: which firmware source the "Flash firmware" button installs.

* ``official`` - the latest official image from the vendor server (default),
* ``restore``  - the saved stock image (copy of the last official download),
* ``file``     - the local image configured in the integration options.

The choice is kept in memory only and falls back to ``official`` after a restart.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import FIRMWARE_SOURCES
from .coordinator import IWFCamConfigEntry
from .entity import IWFCamFirmwareEntity
from .firmware import IWFCamFirmwareCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the firmware source select."""
    async_add_entities([IWFCamFirmwareSourceSelect(entry.runtime_data.firmware)])


class IWFCamFirmwareSourceSelect(IWFCamFirmwareEntity, SelectEntity):
    """Chooses the source the "Flash firmware" button installs."""

    _attr_translation_key = "firmware_source"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(FIRMWARE_SOURCES)

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware_source")

    @property
    def current_option(self) -> str:
        """The selected source."""
        return self.coordinator.source

    async def async_select_option(self, option: str) -> None:
        """Remember the selected source (nothing is flashed by this)."""
        self.coordinator.source = option
        self.async_write_ha_state()
