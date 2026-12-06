"""Camera entity: MJPEG picture straight from the camera, plus the stream source.

Home Assistant asks for single pictures (snapshots, dashboard cards) or for an
MJPEG stream (camera dialog). Both end up in :meth:`async_camera_image`, which
opens a camera session and starts the live stream on demand. Without viewers
the session is closed after the idle timeout (option, default 30 s).

The camera only delivers MJPEG (and ADPCM audio). For WebRTC with sound the
entity reports a ``stream_source``:

1. the user configured "stream source" option (for example the H.264 stream of
   the go2rtc bridge) always wins,
2. otherwise, when Home Assistant's go2rtc is loaded and the "built-in stream"
   option is on, the loopback RTSP source of this integration, transcoded to
   H.264/Opus by go2rtc's ffmpeg (``ffmpeg:rtsp://127.0.0.1:<port>/<token>``),
3. otherwise none (pictures and the MJPEG stream only).
"""

from __future__ import annotations

import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_BUILTIN_STREAM, CONF_STREAM_SOURCE, CONF_STREAM_TOKEN, DEFAULT_BUILTIN_STREAM, FRAME_INTERVAL
from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .entity import IWFCamEntity
from .protocol import AuthError, CameraNotFoundError, LoginError
from .stream.manager import redact_url

_LOGGER = logging.getLogger(__name__)

# go2rtc ffmpeg source options: H.264 video and Opus audio for browsers (WebRTC).
_TRANSCODE = "#video=h264#audio=opus"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the camera entity."""
    async_add_entities([IWFCamCamera(entry.runtime_data.coordinator)])


class IWFCamCamera(IWFCamEntity, Camera):
    """The camera picture."""

    _attr_name = None  # the entity is named after the device
    _attr_frame_interval = FRAME_INTERVAL

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        IWFCamEntity.__init__(self, coordinator, "camera")
        Camera.__init__(self)
        self._auth_failed = False

    @property
    def is_streaming(self) -> bool:
        """True while the camera delivers the live stream to Home Assistant."""
        return self.client.streaming

    @property
    def is_on(self) -> bool:
        """The camera cannot be switched off over the LAN."""
        return True

    def _user_stream_source(self) -> str | None:
        """The stream source configured in the options (overrides the built-in one)."""
        return self.coordinator.config_entry.options.get(CONF_STREAM_SOURCE) or None

    def _builtin_stream_source(self) -> str | None:
        """go2rtc source of the built-in RTSP server, None when it cannot be used.

        Needs the option on, the running server and the go2rtc component:
        without go2rtc Home Assistant would hand the ``ffmpeg:`` URL to its HLS
        stream component, which cannot open it.
        """
        entry = self.coordinator.config_entry
        server = entry.runtime_data.stream_server
        if server is None or not server.running or not entry.options.get(CONF_BUILTIN_STREAM, DEFAULT_BUILTIN_STREAM):
            return None
        if "go2rtc" not in self.hass.config.components:
            return None
        # go2rtc cannot play MJPEG in a browser: let its ffmpeg transcode to H.264 + Opus.
        return f"ffmpeg:{server.url_for(entry.data[CONF_STREAM_TOKEN])}{_TRANSCODE}"

    @property
    def supported_features(self) -> CameraEntityFeature:
        """STREAM whenever a stream source is available (re-evaluated when go2rtc loads)."""
        if self._user_stream_source() or self._builtin_stream_source():
            return CameraEntityFeature.STREAM
        return CameraEntityFeature(0)

    async def stream_source(self) -> str | None:
        """Source for HA's stream component / go2rtc: user option, else the built-in one."""
        source = self._user_stream_source() or self._builtin_stream_source()
        if source:
            _LOGGER.debug("stream source of %s: %s", self._host, redact_url(source))
        return source

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Return a current JPEG (the camera sends 640x480; no scaling here)."""
        try:
            jpeg = await self.client.async_get_frame()
        except AuthError:
            # The password was changed in the app: ask the user for the new one.
            if not self._auth_failed:
                self._auth_failed = True
                _LOGGER.warning("camera %s rejected the password", self._host)
                self.coordinator.config_entry.async_start_reauth(self.hass)
            return None
        except (CameraNotFoundError, LoginError, ConnectionError, TimeoutError, OSError) as err:
            _LOGGER.debug("no picture from %s: %s", self._host, err)
            return None
        self._auth_failed = False
        return jpeg

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Resolution of the last frame, useful to check the stream."""
        attrs: dict[str, object] = {}
        if self.client.frame_size:
            attrs["width"], attrs["height"] = self.client.frame_size
        return attrs
