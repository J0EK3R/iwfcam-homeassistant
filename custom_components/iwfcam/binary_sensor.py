"""Binary sensor: does the camera answer on the LAN?"""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .entity import IWFCamEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the connectivity sensor."""
    async_add_entities([IWFCamConnectivity(entry.runtime_data.coordinator)])


class IWFCamConnectivity(IWFCamEntity, BinarySensorEntity):
    """On while the camera answers search requests (or a session is open).

    A camera in sleep mode does not answer: disable sleep mode in the app.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "connectivity")

    @property
    def available(self) -> bool:
        """Always available: "off" is the information when the camera is gone."""
        return True

    @property
    def is_on(self) -> bool:
        """True when the last search succeeded or a session is open."""
        return self.coordinator.last_update_success or self.client.connected
