"""The iWFCam integration.

Talks to an iWFCam camera on the local network only (UDP "TEG" protocol, no
cloud). The protocol implementation lives in the ``protocol`` sub package and is
a port of https://github.com/J0EK3R/iwfcam-bridge.

The integration reads freely and writes only the allow-listed settings commands
(night vision, status LED, flip, mirror, brightness, contrast). The raw command
service stays available; the "request sleep" command (class 0x22 / sub 5), the credential
command class 0x12 (password change) and the commands that change the SD card or the
night-vision schedule (class 0x0f subs 1 / 3 / 4 / 6 / 8, class 0x13 / sub 2) are refused there.
The password is changed only through the options flow (a service call would expose it on the
event bus); the SD card and schedule writes have their own guarded entities and services.
"""

from __future__ import annotations

import logging
from datetime import time as dt_time

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CLASS,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_ENABLED,
    ATTR_OFF_TIME,
    ATTR_ON_TIME,
    ATTR_PAYLOAD,
    ATTR_SUB,
    ATTR_WAIT,
    CONF_BUILTIN_STREAM,
    CONF_FIRMWARE,
    CONF_IDLE_TIMEOUT,
    CONF_MAC,
    CONF_STREAM_TOKEN,
    CONF_UID,
    DEFAULT_BUILTIN_STREAM,
    DEFAULT_IDLE_TIMEOUT,
    DOMAIN,
    SERVICE_LIST_RECORDINGS,
    SERVICE_SEND_RAW_COMMAND,
    SERVICE_SET_IR_SCHEDULE,
)
from .coordinator import (
    DEVICE_INFO_TIMEOUT,
    IWFCamConfigEntry,
    IWFCamCoordinator,
    IWFCamData,
    IWFCamStatusCoordinator,
    async_query_device_info,
    async_register_device,
    sleep_issue_id,
)
from .entity import async_apply_ir_change
from .firmware import IWFCamFirmwareCoordinator, remove_restore_image
from .protocol import (
    IrChange,
    IWFCamClient,
    LoginError,
    is_blocked_command,
    is_credential_command,
    is_guarded_command,
    resolve_host,
)
from .protocol.firmware import CLASS_DEVICE, SUB_OTA_TRIGGER
from .recordings import IWFCamRecordingsCoordinator
from .stream.manager import (
    async_acquire_server,
    async_release_server,
    async_start_external,
    async_stop_external,
    ensure_external_secrets,
    new_token,
)
from .stream.rtsp import RtspServer

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Schema of the raw command service. Class and sub command are u32 values; the
# payload is given as hex (spaces and colons allowed, e.g. "01 00 00 00").
SEND_RAW_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_CLASS): vol.All(vol.Coerce(int), vol.Range(min=0, max=0xFFFFFFFF)),
        vol.Required(ATTR_SUB): vol.All(vol.Coerce(int), vol.Range(min=0, max=0xFFFFFFFF)),
        vol.Optional(ATTR_PAYLOAD, default=""): cv.string,
        vol.Optional(ATTR_WAIT, default=2.0): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=10)),
    }
)


# Schemas of the SD card and schedule services.
LIST_RECORDINGS_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})
SET_IR_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_ENABLED): cv.boolean,
        vol.Optional(ATTR_ON_TIME): cv.time,
        vol.Optional(ATTR_OFF_TIME): cv.time,
    }
)


def _loaded_entry(hass: HomeAssistant, entry_id: str) -> IWFCamConfigEntry:
    """The loaded config entry of this integration; ``ServiceValidationError`` otherwise."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="entry_not_loaded")
    return entry


def _quarter_hour(value: dt_time) -> int:
    """Minutes of the day of ``value`` rounded to the nearest 15 minutes (24:00 wraps to 00:00)."""
    minutes = value.hour * 60 + value.minute + (value.second >= 30)
    return (round(minutes / 15) * 15) % (24 * 60)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services (once, independent of config entries)."""

    async def async_list_recordings(call: ServiceCall) -> ServiceResponse:
        """Read the recordings list now and return ALL entries (the sensor shows only the newest 20)."""
        entry = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        recordings = entry.runtime_data.recordings
        await recordings.async_refresh()
        if not recordings.last_update_success or recordings.data is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_list_failed")
        data = recordings.data
        return {
            "count": len(data.files),
            "total_size_bytes": data.total_size,
            # Camera local wall clock, naive ISO strings (no time zone), newest first.
            "recordings": [
                {
                    "name": f.name,
                    "start": f.start_local,
                    "end": f.end_local,
                    "duration_s": f.duration_s,
                    "size_bytes": f.size,
                }
                for f in data.files
            ],
        }

    async def async_set_ir_schedule(call: ServiceCall) -> None:
        """Set (or clear) the night-vision schedule: read-modify-write with read-back."""
        entry = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        if call.data[ATTR_ENABLED]:
            if ATTR_ON_TIME not in call.data or ATTR_OFF_TIME not in call.data:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ir_times_missing")
            on_min, off_min = _quarter_hour(call.data[ATTR_ON_TIME]), _quarter_hour(call.data[ATTR_OFF_TIME])
            if on_min == off_min:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ir_times_equal")
            change = IrChange(on_min=on_min, off_min=off_min)
        else:
            change = IrChange(disable=True)
        await async_apply_ir_change(entry.runtime_data.client, change)

    async def async_send_raw(call: ServiceCall) -> ServiceResponse:
        """Send a control command and return what the camera answered."""
        entry = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        if is_credential_command(call.data[ATTR_CLASS], call.data[ATTR_SUB]):
            # Checked before the payload is decoded: service data is visible on the event bus.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="credential_command")
        try:
            payload = bytes.fromhex(
                call.data[ATTR_PAYLOAD].replace(" ", "").replace(":", "").replace("0x", "")
            )
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_payload"
            ) from err
        if (call.data[ATTR_CLASS], call.data[ATTR_SUB]) == (CLASS_DEVICE, SUB_OTA_TRIGGER):
            # The firmware flash goes through the update entities behind their confirmation switch.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="flash_command")
        if is_guarded_command(call.data[ATTR_CLASS], call.data[ATTR_SUB]):
            # SD card writes (format, record settings, delete ...) and the IR schedule write only go
            # through their dedicated guarded entities and services.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="guarded_command")
        if is_blocked_command(call.data[ATTR_CLASS], call.data[ATTR_SUB]):
            # Class 0x22 / sub 5 puts the camera to sleep; it then cannot be reached.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="blocked_command")
        client: IWFCamClient = entry.runtime_data.client
        try:
            records = await client.async_send_raw(
                call.data[ATTR_CLASS], call.data[ATTR_SUB], payload, call.data[ATTR_WAIT]
            )
        except (OSError, LoginError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"command failed: {err}") from err
        return {
            "records": [
                {
                    "type": rec.type,  # 1 = camera originated command, 2 = answer
                    "class": rec.cls,
                    "sub": rec.sub,
                    "payload_hex": rec.payload.hex(" "),
                    "payload_text": _printable(rec.payload),
                }
                for rec in records
            ]
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_RAW_COMMAND,
        async_send_raw,
        schema=SEND_RAW_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_RECORDINGS,
        async_list_recordings,
        schema=LIST_RECORDINGS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, SERVICE_SET_IR_SCHEDULE, async_set_ir_schedule, schema=SET_IR_SCHEDULE_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: IWFCamConfigEntry) -> bool:
    """Set up one camera from a config entry."""
    client = IWFCamClient(
        entry.data[CONF_HOST],
        entry.data.get(CONF_PASSWORD),  # None: try 8888 and the empty password
        uid=entry.data.get(CONF_UID),
        idle_timeout=float(entry.options.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT)),
    )
    # Learn the MAC before the device is created (no login needed), so the
    # camera joins the router's device (FRITZ!Box Tools) from the start.
    if not entry.data.get(CONF_MAC):
        try:
            # The device info service needs an address: resolve a host name first.
            details = await async_query_device_info(
                await resolve_host(entry.data[CONF_HOST]), timeout=DEVICE_INFO_TIMEOUT
            )
        except (TimeoutError, OSError):
            details = None  # offline: the coordinator retries and reloads later
        if details is not None:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_MAC: details.mac, CONF_FIRMWARE: details.firmware}
            )
    # Register the device first (with the MAC), so the link to the router's
    # device exists even while the camera is offline.
    async_register_device(hass, entry)
    coordinator = IWFCamCoordinator(hass, entry, client)
    # A camera that is offline at startup is no error: entities stay
    # unavailable until it answers again (ConfigEntryNotReady would retry
    # with growing delays and hide the entities).
    await coordinator.async_refresh()
    # Status values (battery, sleep mode, Wi-Fi, versions); a failed first poll
    # only makes these entities unavailable, it does not fail the setup.
    status_coordinator = IWFCamStatusCoordinator(hass, entry, client)
    await status_coordinator.async_refresh()
    # Recordings of the SD card: only read when the camera reported a card state (a camera without
    # SD support is never asked), so the setup is not held up by a list that cannot come.
    recordings = IWFCamRecordingsCoordinator(hass, entry, client)
    read_recordings = status_coordinator.data is not None and status_coordinator.data.sd_total_mib is not None
    # Installed vs latest official firmware; an unreachable update service is no error.
    firmware = IWFCamFirmwareCoordinator(hass, entry, client, coordinator)
    await firmware.async_refresh()
    ensure_external_secrets(hass, entry)  # before the options are snapshotted below
    entry.runtime_data = IWFCamData(
        client=client,
        coordinator=coordinator,
        status_coordinator=status_coordinator,
        firmware=firmware,
        recordings=recordings,
        options=dict(entry.options),
        stream_server=await _async_start_stream_source(hass, entry, client),
        external_server=await async_start_external(hass, entry, client),
    )
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # Setup failed: give the RTSP servers back, or they would run forever.
        await async_stop_external(hass, entry, entry.runtime_data.external_server)
        server = entry.runtime_data.stream_server
        if server is not None:
            server.unregister(entry.data[CONF_STREAM_TOKEN])
            await async_release_server(hass)
        raise
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    if read_recordings:
        # In the background: a camera that never delivers the list must not delay the setup.
        entry.async_create_task(hass, recordings.async_refresh(), "iwfcam first recordings read")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: IWFCamConfigEntry) -> bool:
    """Unload a config entry and free the camera session slot."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await async_stop_external(hass, entry, entry.runtime_data.external_server)
        server = entry.runtime_data.stream_server
        if server is not None:
            server.unregister(entry.data[CONF_STREAM_TOKEN])
            await async_release_server(hass)
        await entry.runtime_data.client.async_close()
        # The sleep mode repair issue belongs to the loaded entry.
        ir.async_delete_issue(hass, DOMAIN, sleep_issue_id(entry))
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: IWFCamConfigEntry) -> None:
    """Delete the saved restore image of a removed camera."""
    await hass.async_add_executor_job(remove_restore_image, hass, entry.entry_id)


async def _async_start_stream_source(
    hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient
) -> RtspServer | None:
    """Publish the camera on the shared loopback RTSP server (built-in stream source).

    Creates the camera's secret path token on first use. Returns None when the
    option is off. The server only opens the camera session when go2rtc starts
    to play the stream, so registering costs nothing.
    """
    if not entry.options.get(CONF_BUILTIN_STREAM, DEFAULT_BUILTIN_STREAM):
        return None
    if not entry.data.get(CONF_STREAM_TOKEN):
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_STREAM_TOKEN: new_token()})
    server = await async_acquire_server(hass)
    server.register(entry.data[CONF_STREAM_TOKEN], client)
    return server


async def _async_update_listener(hass: HomeAssistant, entry: IWFCamConfigEntry) -> None:
    """Reload the entry when its options changed.

    The listener also fires when the coordinator stores MAC and firmware in
    entry.data; that needs no reload, so only option changes count.
    """
    if dict(entry.options) != entry.runtime_data.options:
        await hass.config_entries.async_reload(entry.entry_id)


def _printable(data: bytes) -> str:
    """Bytes as text with non-printable characters shown as dots."""
    return "".join(chr(b) if 32 <= b < 127 else "." for b in data)
