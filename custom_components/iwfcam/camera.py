"""Camera entity: MJPEG picture straight from the camera.

Home Assistant asks for single pictures (snapshots, dashboard cards) or for an
MJPEG stream (camera dialog). Both end up in :meth:`async_camera_image`, which
opens a camera session and starts the live stream on demand. Without viewers
the session is closed after the idle timeout (option, default 30 s).

The camera only delivers MJPEG. For WebRTC/HLS (and audio) configure the H.264
stream of the go2rtc bridge as "stream source" in the options, e.g.
``rtsp://127.0.0.1:8554/cam1_h264``.
"""

from __future__ import annotations

import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_STREAM_SOURCE, FRAME_INTERVAL
from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .entity import IWFCamEntity
from .protocol import AuthError, CameraNotFoundError, LoginError

_LOGGER = logging.getLogger(__name__)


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
        self._stream_source: str | None = coordinator.config_entry.options.get(CONF_STREAM_SOURCE) or None
        if self._stream_source:
            self._attr_supported_features = CameraEntityFeature.STREAM
        self._auth_failed = False

    @property
    def is_streaming(self) -> bool:
        """True while the camera delivers the live stream to Home Assistant."""
        return self.client.streaming

    @property
    def is_on(self) -> bool:
        """The camera cannot be switched off over the LAN."""
        return True

    async def stream_source(self) -> str | None:
        """RTSP URL for HA's stream component / WebRTC (optional)."""
        return self._stream_source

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
