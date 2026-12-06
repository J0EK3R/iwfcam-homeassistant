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

from .const import CONF_STREAM_TOKEN
from .coordinator import IWFCamConfigEntry

TO_REDACT = {CONF_PASSWORD, CONF_STREAM_TOKEN}  # the token is the secret path of the RTSP source


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: IWFCamConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    client = entry.runtime_data.client
    coordinator = entry.runtime_data.coordinator
    server = entry.runtime_data.stream_server
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "builtin_stream": {
            "enabled": server is not None,
            "port": server.port if server else None,  # loopback only; the token is never shown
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
        # Parsed status values; numbers only, no network names.
        "status": asdict(client.status),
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
