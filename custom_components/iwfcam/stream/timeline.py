"""Monotonic presentation timeline for one RTSP client.

The camera stamps video frames and audio blocks with its uptime in
milliseconds. A new camera session may restart that clock, and a camera
timestamp is only an approximation of the real audio position. The timeline
maps both onto one strictly forward moving clock in microseconds (port of
``internal/bridge/converter.go`` of the Go bridge):

* output time = base + (camera ms - epoch); a new session starts a new epoch
  just after the last output time, so the timeline stays monotonic,
* the 32-bit camera counter may wrap (signed difference),
* video steps forward by at least one millisecond,
* audio follows its own sample clock and is re-synced to the camera clock
  only when the two drift apart by more than 250 ms.
"""

from __future__ import annotations

from ..protocol.audio import AUDIO_SAMPLE_RATE

RECONNECT_GAP_US = 100_000  # gap inserted after a new camera session
AUDIO_RESYNC_US = 250_000  # re-sync audio to the camera clock beyond this drift
MIN_VIDEO_STEP_US = 1_000  # smallest forward step of the video time stamp


def _ms_diff(now: int, epoch: int) -> int:
    """Signed difference of two 32-bit millisecond counters (handles the wrap)."""
    return ((now - epoch + 0x8000_0000) & 0xFFFF_FFFF) - 0x8000_0000


class StreamTimeline:
    """Maps camera time stamps (ms) to a monotonic timeline (microseconds)."""

    def __init__(self) -> None:
        self._base = 0
        self._epoch = 0
        self._have_epoch = False
        self._last_video: int | None = None
        self._last_out: int | None = None  # highest time handed out (audio or video)
        self._audio_next = 0  # expected time of the next audio block
        self._have_audio = False

    def new_session(self) -> None:
        """Call before the first frame of a new camera session."""
        self._have_epoch = False
        self._have_audio = False
        self._base = self._last_out + RECONNECT_GAP_US if self._last_out is not None else 0

    def _pts(self, camera_ms: int) -> int:
        """Camera time stamp to timeline microseconds (before the monotonic fix-ups)."""
        if not self._have_epoch:
            self._epoch, self._have_epoch = camera_ms, True
        # Frames slightly older than the epoch (audio before the first video) clamp to zero.
        return self._base + max(_ms_diff(camera_ms, self._epoch), 0) * 1000

    def video(self, camera_ms: int) -> int:
        """Time of a video frame; strictly increasing."""
        pts = self._pts(camera_ms)
        if self._last_video is not None and pts <= self._last_video:
            pts = self._last_video + MIN_VIDEO_STEP_US
        self._last_video = pts
        self._last_out = pts if self._last_out is None else max(self._last_out, pts)
        return pts

    def audio(self, camera_ms: int, samples: int) -> tuple[int, bool]:
        """Time of an audio block of ``samples`` samples and whether it is a re-sync.

        The first block and blocks that drifted away from the camera clock
        (lost packets) restart at the camera time; all others continue the
        sample clock seamlessly.
        """
        camera_pts = self._pts(camera_ms)
        pts = self._audio_next
        resync = not self._have_audio or abs(pts - camera_pts) > AUDIO_RESYNC_US
        if resync:
            pts = camera_pts
            self._have_audio = True
        self._audio_next = pts + samples * 1_000_000 // AUDIO_SAMPLE_RATE
        self._last_out = pts if self._last_out is None else max(self._last_out, pts)
        return pts, resync
