"""Data update coordinator: availability and device details of the camera.

The coordinator does not hold a camera session. Every 30 s it sends a search
request (a single small UDP datagram) and stores the reply: the camera is
online, its UID, and the current session port. While a session is open anyway
(someone watches the picture) the search is skipped.

A second coordinator (:class:`IWFCamStatusCoordinator`) reads the status values
(battery, sleep mode, Wi-Fi signal, versions) once a minute with a short session
and follows the camera's own pushes while a session is open for other reasons.

Once per Home Assistant start (and until it succeeds) it also asks the camera's
second discovery service (UDP 17900) for MAC address and firmware. The MAC is
added to the device as network connection: Home Assistant then merges the
camera device with the device that a router integration (FRITZ!Box Tools,
UniFi, ...) created for the same MAC, exactly like other integrations do.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_FIRMWARE,
    CONF_HW_VERSION,
    CONF_MAC,
    CONF_UID,
    DOMAIN,
    POLL_SEARCH_TIMEOUT,
    SCAN_INTERVAL,
    STATUS_INTERVAL,
)
from .protocol import (
    AuthError,
    CameraInfo,
    CameraNotFoundError,
    CameraStatus,
    IWFCamClient,
    LoginError,
    SessionsFullError,
    resolve_host,
)
from .protocol.info import DeviceDetails, async_query_device_info
from .stream.rtsp import RtspServer

if TYPE_CHECKING:  # only for the annotation: firmware.py and recordings.py import this module
    from .firmware import IWFCamFirmwareCoordinator
    from .playback import IWFCamPlaybackManager
    from .recording_store import IWFCamRecordingStore
    from .recordings import IWFCamRecordingsCoordinator

_LOGGER = logging.getLogger(__name__)

# Timeout of the device info query (UDP 17900), seconds.
DEVICE_INFO_TIMEOUT = 1.5


@dataclass(slots=True)
class IWFCamData:
    """Runtime data stored in the config entry."""

    client: IWFCamClient
    coordinator: IWFCamCoordinator
    status_coordinator: IWFCamStatusCoordinator
    firmware: IWFCamFirmwareCoordinator
    recordings: IWFCamRecordingsCoordinator
    recording_store: IWFCamRecordingStore
    playback: IWFCamPlaybackManager
    options: dict  # options at setup time; a change of them reloads the entry
    stream_server: RtspServer | None = None  # shared server, set while the built-in source is on
    external_server: RtspServer | None = None  # own listener of the external go2rtc stream, when enabled and bound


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
            # The device info service needs an address, a host name is resolved first.
            details = await async_query_device_info(await resolve_host(host), timeout=DEVICE_INFO_TIMEOUT)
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


class IWFCamStatusCoordinator(DataUpdateCoordinator[CameraStatus]):
    """Reads the camera status once a minute and follows its pushes.

    The poll opens a short session only when none is open (see
    :meth:`IWFCamClient.async_read_status`). While a session is open anyway
    (somebody watches the picture) the battery push of the camera (~every 2 s)
    updates the entities without any extra traffic.
    """

    config_entry: IWFCamConfigEntry

    def __init__(self, hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title} status",
            update_interval=STATUS_INTERVAL,
        )
        self.client = client
        # Pushed status records update the entities at once; removed on unload.
        entry.async_on_unload(client.add_status_listener(self._on_status_push))

    @callback
    def _on_status_push(self) -> None:
        """A status record changed the client's status: publish it."""
        self.async_set_updated_data(self.client.status)
        self._store_versions(self.client.status)

    async def _async_update_data(self) -> CameraStatus:
        """Read the status; map login and network errors to coordinator errors."""
        try:
            status = await self.client.async_read_status()
        except AuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SessionsFullError:
            # All slots are taken (app, bridge): keep the old values, try again later.
            _LOGGER.debug("no free session slot for the status poll, keeping old values")
            return self.client.status
        except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise UpdateFailed(f"status poll failed: {err}") from err
        self._store_versions(status)
        return status

    def _store_versions(self, status: CameraStatus) -> None:
        """Keep hardware / firmware version in the entry and the device registry.

        Stored in the entry data, so the device keeps them when the camera is
        offline at the next start. The firmware string of the device info
        service (UDP 17900) is preferred and only replaced when missing.
        """
        entry = self.config_entry
        data = dict(entry.data)
        if status.hardware:
            data[CONF_HW_VERSION] = status.hardware
        if status.firmware and not data.get(CONF_FIRMWARE):
            data[CONF_FIRMWARE] = status.firmware
        if data != dict(entry.data):
            # No reload: the update listener only reacts to option changes.
            self.hass.config_entries.async_update_entry(entry, data=data)
            async_register_device(self.hass, entry)


def sleep_issue_id(entry: ConfigEntry) -> str:
    """Id of the "sleep mode enabled" repair issue of one camera."""
    return f"sleep_mode_enabled_{entry.entry_id}"


def device_connections(entry: ConfigEntry) -> set[tuple[str, str]]:
    """Network connections of the device (the MAC, when known)."""
    mac = entry.data.get(CONF_MAC)
    return {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))} if mac else set()


_fallback_logged = False  # the reason for the classic lookups is logged once


def _has_new_lookups(dev_reg: dr.DeviceRegistry) -> bool:
    """True when the registry has the lookups that replace the deprecated ``async_get_device`` (HA 2026.x).

    Their signatures are ``async_get_device_by_identifier(identifier, config_entry_id)`` (this entry only) and
    ``async_get_devices(*, identifiers=None, connections=None, config_entry_id=None)`` (all entries without
    ``config_entry_id``). An older Home Assistant has neither and gets the classic call; the reason is logged
    once at debug level.
    """
    global _fallback_logged  # noqa: PLW0603 - a log-once flag
    if hasattr(dev_reg, "async_get_device_by_identifier") and hasattr(dev_reg, "async_get_devices"):
        return True
    if not _fallback_logged:
        _fallback_logged = True
        _LOGGER.debug(
            "the device registry has no async_get_device_by_identifier / async_get_devices (older Home Assistant): "
            "using the classic async_get_device"
        )
    return False


def _device_by_identifiers(
    dev_reg: dr.DeviceRegistry, identifiers: set[tuple[str, str]], config_entry_id: str
) -> dr.DeviceEntry | None:
    """The device OF THIS CONFIG ENTRY with one of the identifiers, on every Home Assistant version."""
    if not _has_new_lookups(dev_reg):
        return dev_reg.async_get_device(identifiers=identifiers)
    for identifier in identifiers:
        if (found := dev_reg.async_get_device_by_identifier(identifier, config_entry_id)) is not None:
            return found
    return None


def _other_device_by_connections(
    dev_reg: dr.DeviceRegistry, connections: set[tuple[str, str]], own_id: str | None
) -> dr.DeviceEntry | None:
    """A device with one of the connections that is not ``own_id``: the router's device with the same MAC.

    It belongs to ANOTHER config entry (FRITZ!Box Tools), which the per-entry lookups do not see, so this is
    the global ``async_get_devices(connections=...)``. The classic call returns one device (possibly the
    own one): the caller compares the ids anyway.
    """
    if not _has_new_lookups(dev_reg):
        return dev_reg.async_get_device(connections=connections)
    return next((d for d in dev_reg.async_get_devices(connections=connections) if d.id != own_id), None)


def async_remove_legacy_firmware_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the "<camera> Firmware" sub-device of earlier versions once it holds no entity any more.

    The firmware infos now sit on the camera device (no ``via_device``). Run after the platforms were
    set up, so the entities have moved already (removing a device removes the entities left on it).
    """
    uid = entry.data.get(CONF_UID) or entry.entry_id
    dev_reg = dr.async_get(hass)
    legacy = _device_by_identifiers(dev_reg, {(DOMAIN, f"{uid}_firmware")}, entry.entry_id)
    if legacy is not None and not er.async_entries_for_device(er.async_get(hass), legacy.id):
        dev_reg.async_remove_device(legacy.id)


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
        own = _device_by_identifiers(dev_reg, identifiers, entry.entry_id)
        other = _other_device_by_connections(dev_reg, connections, own.id if own else None)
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
        hw_version=entry.data.get(CONF_HW_VERSION),
        serial_number=entry.data.get(CONF_UID),
        configuration_url=None,  # the camera has no web interface; clears the link of 0.19.2 - 0.21.0
    )
