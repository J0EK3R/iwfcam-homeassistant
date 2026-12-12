"""HTTP views that serve recordings: the downloaded file and the live-converted playback.

``/api/iwfcam/playback/<entry id>/<name>`` (:class:`IWFCamPlaybackView`) streams a recording the camera
plays as a fragmented MP4 in one chunked response (see :mod:`.playback`); the headers are only sent once
ffmpeg delivered the first bytes, so a failure is a real HTTP status. ``Range`` is ignored. It needs
Home Assistant authentication or a signed path, like the recording view below.

The recording view:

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

from .const import DOMAIN, PLAYBACK_STREAM_MIME, RECORDING_MIME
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


class IWFCamPlaybackView(HomeAssistantView):
    """Streams one recording, played by the camera and converted on the fly."""

    url = "/api/iwfcam/playback/{entry_id}/{name}"
    name = "api:iwfcam:playback"

    async def get(self, request: web.Request, entry_id: str, name: str) -> web.StreamResponse:
        """Stream the recording; 404 for an unknown camera or recording, 503 (reason = error key) otherwise."""
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        avi_name = name[: -len(".mp4")] + ".avi" if name.endswith(".mp4") else name  # the URL may look like a video
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
            or not valid_recording_name(avi_name)
        ):
            raise web.HTTPNotFound
        manager = entry.runtime_data.playback
        stream = chunks = None
        try:
            # Start first and send no header before the first bytes exist: a failure then has a real status.
            stream = await manager.async_start(avi_name)
            chunks = stream.chunks()
            first = await anext(chunks, b"")
            response = web.StreamResponse(
                headers={"Content-Type": PLAYBACK_STREAM_MIME, "Cache-Control": "no-store", "Accept-Ranges": "none"}
            )
            await response.prepare(request)  # a Range header is ignored: the whole stream, from the start
            await response.write(first)
            async for data in chunks:
                await response.write(data)
            await response.write_eof()
            return response
        except HomeAssistantError as err:
            if err.translation_key == "sd_recording_unknown":
                raise web.HTTPNotFound from err
            raise web.HTTPServiceUnavailable(reason=err.translation_key or "unavailable", text=str(err)) from err
        finally:
            if chunks is not None:
                await chunks.aclose()
            if stream is not None:  # the player left, the recording ended or something failed: always stop
                await manager.async_stop_if_current(stream)
