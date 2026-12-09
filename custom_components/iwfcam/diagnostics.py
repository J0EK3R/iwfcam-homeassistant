"""Diagnostics download.

Besides the usual state it contains the log of the last control records
(type 1 and 2) the camera sent and the raw commands we sent. This is the raw
material for decoding the app's commands: switch something in the app while a
session is open and compare the records.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import (
    CONF_EXTERNAL_ALLOWED,
    CONF_EXTERNAL_AUTH,
    CONF_EXTERNAL_ENABLED,
    CONF_EXTERNAL_LISTEN,
    CONF_EXTERNAL_PASSWORD,
    CONF_EXTERNAL_PORT,
    CONF_EXTERNAL_TOKEN,
    CONF_STREAM_TOKEN,
)
from .coordinator import IWFCamConfigEntry
from .stream.access import external_defaults

# The tokens are secret RTSP paths, the external password is the login of the external stream.
TO_REDACT = {CONF_PASSWORD, CONF_STREAM_TOKEN, CONF_EXTERNAL_PASSWORD, CONF_EXTERNAL_TOKEN}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: IWFCamConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    client = entry.runtime_data.client
    coordinator = entry.runtime_data.coordinator
    server = entry.runtime_data.stream_server
    external = entry.runtime_data.external_server
    settings = {**external_defaults(), **entry.options}  # stored options over the defaults
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "builtin_stream": {
            "enabled": server is not None,
            "port": server.port if server else None,  # loopback only; the token is never shown
        },
        # Settings and state of the external go2rtc stream; the login and the path are never shown.
        "external_stream": {
            "enabled": bool(settings[CONF_EXTERNAL_ENABLED]),
            "bound": external is not None,
            "listen": settings[CONF_EXTERNAL_LISTEN],
            "port": settings[CONF_EXTERNAL_PORT],
            "auth": settings[CONF_EXTERNAL_AUTH],
            "allowed": settings[CONF_EXTERNAL_ALLOWED],
            "clients": external.client_count if external else 0,
        },
        "camera": asdict(coordinator.data) if coordinator.data else None,
        "last_update_success": coordinator.last_update_success,
        "session": {
            "connected": client.connected,
            "streaming": client.streaming,
            "session_id": client.session_id,
            "frame_size": client.frame_size,
            # Payload of the stream parameter record (class 0 / sub 8..0xb).
            "stream_params_hex": client.stream_params.hex(" ") if client.stream_params else None,
        },
        # Parsed status values; numbers only, no network names (includes the SD card capacity,
        # record settings and the night-vision schedule words).
        "status": asdict(client.status),
        # Only counts of the recordings, never their names.
        "recordings": {
            "count": len(entry.runtime_data.recordings.data.files) if entry.runtime_data.recordings.data else None,
            "last_update_success": entry.runtime_data.recordings.last_update_success,
        },
        "stats": asdict(client.stats),
        "control_log": [
            {
                "time": datetime.fromtimestamp(e.time, UTC).isoformat(),
                "direction": e.direction,
                "type": e.record.type,
                "class": f"0x{e.record.cls:x}",
                "sub": f"0x{e.record.sub:x}",
                "length": e.length,  # real length, the Wi-Fi payload itself is not kept
                "payload_hex": e.record.payload.hex(" "),
                "payload_text": "".join(
                    chr(b) if 32 <= b < 127 else "." for b in e.record.payload
                ),
            }
            for e in client.control_log
        ],
    }
