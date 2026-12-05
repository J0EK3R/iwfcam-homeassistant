"""Base entity of the iWFCam integration."""

from __future__ import annotations

from homeassistant.const import CONF_HOST
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_FIRMWARE, CONF_UID, DOMAIN
from .coordinator import IWFCamCoordinator, device_connections


class IWFCamEntity(CoordinatorEntity[IWFCamCoordinator]):
    """Common device info, unique id and client state updates."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IWFCamCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        uid = entry.data.get(CONF_UID) or entry.entry_id
        self.client = coordinator.client
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uid)},
            # MAC as network connection: merges with the router's device (FRITZ!Box Tools).
            connections=device_connections(entry),
            name=entry.title,
            manufacturer="iWFCam",
            model=f"UID prefix {uid[:3]}" if entry.data.get(CONF_UID) else None,
            sw_version=entry.data.get(CONF_FIRMWARE),
            serial_number=entry.data.get(CONF_UID),
            configuration_url=None,  # the camera has no web interface
        )
        self._host = entry.data[CONF_HOST]

    async def async_added_to_hass(self) -> None:
        """Also refresh the state when the client opens or closes a session."""
        await super().async_added_to_hass()
        self.async_on_remove(self.client.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Available when the last search succeeded or a session is open."""
        return super().available or self.client.connected
