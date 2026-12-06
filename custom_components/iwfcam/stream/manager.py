"""Lifecycle of the RTSP servers and the camera path tokens.

There is one shared loopback :class:`~.rtsp.RtspServer` per Home Assistant
instance (built-in stream source). It is started by the first config entry that
offers it and stopped when the last one unloads (reference counted in
``hass.data``).

A camera with the "stream for an external go2rtc" option additionally owns a
second server on a fixed port with its own access policy. Both servers hand out
subscriptions of the same camera client, so all consumers share one session.
"""

from __future__ import annotations

import logging
import re
import secrets

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import network
from yarl import URL

from ..const import (
    CONF_EXTERNAL_ENABLED,
    CONF_EXTERNAL_LISTEN,
    CONF_EXTERNAL_PASSWORD,
    CONF_EXTERNAL_PORT,
    CONF_EXTERNAL_SECRET_PATH,
    CONF_EXTERNAL_TOKEN,
    DEFAULT_EXTERNAL_ENABLED,
    DEFAULT_EXTERNAL_LISTEN,
    DEFAULT_EXTERNAL_PORT,
    DEFAULT_EXTERNAL_SECRET_PATH,
    DOMAIN,
)
from .access import new_password, new_path_token, policy_from_options, stream_path
from .rtsp import MediaSource, RtspServer

_LOGGER = logging.getLogger(__name__)

_KEY = f"{DOMAIN}_rtsp_server"
_TOKEN_BYTES = 16  # 128 bit
EXTERNAL_MAX_CLIENTS = 8  # clients per external listener (4 per camera path)


def new_token() -> str:
    """A fresh random path token (32 hex characters)."""
    return secrets.token_hex(_TOKEN_BYTES)


def redact_url(url: str) -> str:
    """Hide the login and the secret path token of a stream URL (use it for every log line)."""
    return re.sub(r"(rtsp://)(?:[^/\s]*@)?([^/@\s]+/)[^/?#\s]+", r"\1\2<token>", url)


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


# ------------------------------------------------------- external listener


def external_issue_id(entry_id: str) -> str:
    """Id of the "external stream could not start" repair issue of one camera."""
    return f"external_bind_failed_{entry_id}"


def ensure_external_secrets(hass: HomeAssistant, entry) -> None:
    """Generate the password (and the path token) of an enabled external stream that has none yet.

    Runs before the options are snapshotted, so the change does not reload the entry.
    """
    options = dict(entry.options)
    if not options.get(CONF_EXTERNAL_ENABLED, DEFAULT_EXTERNAL_ENABLED):
        return
    missing = {}
    if not options.get(CONF_EXTERNAL_PASSWORD):
        missing[CONF_EXTERNAL_PASSWORD] = new_password()
    if options.get(CONF_EXTERNAL_SECRET_PATH, DEFAULT_EXTERNAL_SECRET_PATH) and not options.get(CONF_EXTERNAL_TOKEN):
        missing[CONF_EXTERNAL_TOKEN] = new_path_token()
    if missing:
        hass.config_entries.async_update_entry(entry, options={**options, **missing})


async def async_start_external(hass: HomeAssistant, entry, client: MediaSource) -> RtspServer | None:
    """Open the external listener of a camera; None when it is off or cannot bind.

    A bind failure (port in use, address not on this host) does not fail the
    entry: the built-in stream keeps working and a repair issue explains it.
    """
    options = entry.options
    if not options.get(CONF_EXTERNAL_ENABLED, DEFAULT_EXTERNAL_ENABLED):
        return None
    listen = options.get(CONF_EXTERNAL_LISTEN, DEFAULT_EXTERNAL_LISTEN)
    port = int(options.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT))
    server = RtspServer(listen, port, policy_from_options(options), max_clients=EXTERNAL_MAX_CLIENTS)
    try:
        await server.async_start()
    except OSError as err:
        _LOGGER.error("external stream cannot listen on %s:%d (%s)", listen, port, type(err).__name__)
        ir.async_create_issue(
            hass,
            DOMAIN,
            external_issue_id(entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="external_bind_failed",
            translation_placeholders={"name": entry.title, "address": listen, "port": str(port),
                                      "error": type(err).__name__},
        )
        return None
    server.register(stream_path(options), client)
    ir.async_delete_issue(hass, DOMAIN, external_issue_id(entry.entry_id))
    return server


async def async_stop_external(hass: HomeAssistant, entry, server: RtspServer | None) -> None:
    """Close the external listener and clear its repair issue."""
    if server is not None:
        await server.async_stop()
    ir.async_delete_issue(hass, DOMAIN, external_issue_id(entry.entry_id))


def source_host(hass: HomeAssistant, listen: str) -> str:
    """Address a client should connect to: the listen address, or for a wildcard Home Assistant's own host."""
    if listen not in ("0.0.0.0", "::"):
        return listen
    try:
        return URL(network.get_url(hass, allow_external=False, allow_cloud=False)).host or "<HA-ADDRESS>"
    except network.NoURLAvailableError:
        return "<HA-ADDRESS>"
