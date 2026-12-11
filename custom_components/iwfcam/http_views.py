"""HTTP view that serves a downloaded recording (with Range support).

``/api/iwfcam/recording/<entry id>/<name>`` needs Home Assistant authentication (a signed path is
accepted, which is how the media source hands it to players). The file is downloaded into the cache
first when it is not there yet. It is served unchanged as ``video/x-msvideo``; aiohttp's file
response answers ``Range`` requests. No conversion is done: whether a browser or player can show
Motion-JPEG in AVI depends on that player.
"""

from __future__ import annotations

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, RECORDING_MIME
from .protocol.sdcard import valid_recording_name


class IWFCamRecordingView(HomeAssistantView):
    """Serves one cached recording."""

    url = "/api/iwfcam/recording/{entry_id}/{name}"
    name = "api:iwfcam:recording"

    async def get(self, request: web.Request, entry_id: str, name: str) -> web.StreamResponse:
        """Return the recording; 404 for an unknown camera or name, 503 when it cannot be fetched."""
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        playable = name.endswith(".mp4")  # the transcoded recording, or the AVI as a fallback without ffmpeg
        avi_name = name[: -len(".mp4")] + ".avi" if playable else name
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
            or not valid_recording_name(avi_name)
        ):
            raise web.HTTPNotFound
        store = entry.runtime_data.recording_store
        try:
            if playable:
                path, mime = await store.async_get_playable(avi_name)
            else:
                path, mime = await store.async_get(avi_name), RECORDING_MIME
        except HomeAssistantError as err:
            if err.translation_key == "sd_recording_unknown":
                raise web.HTTPNotFound from err
            raise web.HTTPServiceUnavailable(reason=err.translation_key or "unavailable") from err
        return web.FileResponse(path, headers={"Content-Type": mime})
