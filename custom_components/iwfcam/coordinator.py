"""Data update coordinator: availability and device details of the camera.

The coordinator does not hold a camera session. Every 30 s it sends a search
request (a single small UDP datagram) and stores the reply: the camera is
online, its UID, and the current session port. While a session is open anyway
(someone watches the picture) the search is skipped.

Once per Home Assistant start (and until it succeeds) it also asks the camera's
second discovery service (UDP 17900) for MAC address and firmware. The MAC is
added to the device as network connection: Home Assistant then merges the
camera device with the device that a router integration (FRITZ!Box Tools,
UniFi, ...) created for the same MAC, exactly like other integrations do.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_FIRMWARE, CONF_MAC, CONF_UID, DOMAIN, POLL_SEARCH_TIMEOUT, SCAN_INTERVAL
from .protocol import CameraInfo, CameraNotFoundError, IWFCamClient
from .protocol.info import DeviceDetails, async_query_device_info

_LOGGER = logging.getLogger(__name__)

# Timeout of the device info query (UDP 17900), seconds.
DEVICE_INFO_TIMEOUT = 1.5


@dataclass(slots=True)
class IWFCamData:
    """Runtime data stored in the config entry."""

    client: IWFCamClient
    coordinator: IWFCamCoordinator
    options: dict  # options at setup time; a change of them reloads the entry


type IWFCamConfigEntry = ConfigEntry[IWFCamData]


class IWFCamCoordinator(DataUpdateCoordinator[CameraInfo]):
    """Polls the camera with search requests."""

    config_entry: IWFCamConfigEntry

    def __init__(self, hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        # Device details of this run; None until the camera answered on 17900.
        self.details: DeviceDetails | None = None

    async def _async_update_data(self) -> CameraInfo:
        """Search the camera; an open session counts as proof of life."""
        if self.client.connected and self.client.camera_info is not None:
            info = self.client.camera_info
        else:
            try:
                info = await self.client.async_search(timeout=POLL_SEARCH_TIMEOUT)
            except CameraNotFoundError as err:
                # A sleeping camera does not answer either (sleep mode must be off).
                raise UpdateFailed(f"camera does not answer: {err}") from err
            except OSError as err:
                raise UpdateFailed(f"search failed: {err}") from err
        if self.details is None:
            await self._async_update_details()
        return info

    async def _async_update_details(self) -> None:
        """Query MAC and firmware once and put them into the device registry."""
        host = self.client.host
        if not host:
            return
        try:
            details = await async_query_device_info(host, timeout=DEVICE_INFO_TIMEOUT)
        except (TimeoutError, OSError) as err:
            # Not fatal: older firmware may lack the service. Retried next poll.
            _LOGGER.debug("no device info from %s: %s", host, err)
            return
        self.details = details
        entry = self.config_entry
        had_mac = bool(entry.data.get(CONF_MAC))
        # Keep MAC and firmware in the entry, so the device keeps its router
        # link even when the camera is offline at the next start.
        if entry.data.get(CONF_MAC) != details.mac or entry.data.get(CONF_FIRMWARE) != details.firmware:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_MAC: details.mac, CONF_FIRMWARE: details.firmware}
            )
        if not had_mac and entry.state is ConfigEntryState.LOADED:
            # The MAC was learned only now (camera was offline at setup): reload,
            # so the device is merged with the router's device before the
            # entities are created again.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        async_register_device(self.hass, entry)


def device_connections(entry: ConfigEntry) -> set[tuple[str, str]]:
    """Network connections of the device (the MAC, when known)."""
    mac = entry.data.get(CONF_MAC)
    return {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))} if mac else set()


def async_register_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create or update the camera device with MAC connection and firmware.

    Home Assistant merges devices that share a connection: when FRITZ!Box Tools
    already created a device for this MAC, the camera's entities join it.
    Must run before the platforms create their entities.
    """
    uid = entry.data.get(CONF_UID) or entry.entry_id
    identifiers = {(DOMAIN, uid)}
    connections = device_connections(entry)
    dev_reg = dr.async_get(hass)
    if connections:
        # An own device created before the MAC was known (camera offline at
        # the first setup) would shadow the router's device: the registry
        # finds devices by identifier first. Remove it, so the camera joins
        # the router's device; its entities are linked again on creation.
        own = dev_reg.async_get_device(identifiers=identifiers)
        other = dev_reg.async_get_device(connections=connections)
        if own and other and own.id != other.id and own.config_entries == {entry.entry_id}:
            _LOGGER.debug("merging camera device into device %s (same MAC)", other.name)
            dev_reg.async_remove_device(own.id)
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=identifiers,
        connections=connections,
        name=entry.title,
        manufacturer="iWFCam",
        sw_version=entry.data.get(CONF_FIRMWARE),
        serial_number=entry.data.get(CONF_UID),
    )
