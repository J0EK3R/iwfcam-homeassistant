"""Lifecycle of the shared RTSP server and the camera path tokens.

There is one :class:`~.rtsp.RtspServer` per Home Assistant instance. It is
started by the first config entry that offers the built-in stream source and
stopped when the last one unloads (reference counted in ``hass.data``).
"""

from __future__ import annotations

import re
import secrets

from homeassistant.core import HomeAssistant

from ..const import DOMAIN
from .rtsp import RtspServer

_KEY = f"{DOMAIN}_rtsp_server"
_TOKEN_BYTES = 16  # 128 bit


def new_token() -> str:
    """A fresh random path token (32 hex characters)."""
    return secrets.token_hex(_TOKEN_BYTES)


def redact_url(url: str) -> str:
    """Hide the secret path token of a stream URL (use it for every log line)."""
    return re.sub(r"(rtsp://[^/]+/)[^/?#\s]+", r"\1<token>", url)


async def async_acquire_server(hass: HomeAssistant) -> RtspServer:
    """Return the running server, starting it for the first user."""
    state = hass.data.setdefault(_KEY, {"server": RtspServer(), "users": 0})
    state["users"] += 1
    await state["server"].async_start()
    return state["server"]


async def async_release_server(hass: HomeAssistant) -> None:
    """Give the server back; the last user stops it."""
    state = hass.data.get(_KEY)
    if state is None:
        return
    state["users"] -= 1
    if state["users"] <= 0:
        await state["server"].async_stop()
        hass.data.pop(_KEY, None)
