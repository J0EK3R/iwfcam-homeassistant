"""Fan-out of the camera's live media to several consumers.

The camera session delivers every JPEG frame and every audio block once. A
:class:`MediaSubscription` is one consumer's private, bounded buffer: the
session only appends to it (never waits), and when the consumer is slow the
oldest items are dropped, so a stalled RTSP client can neither block the
session nor other viewers. Video and audio have separate buffers, so a burst
of frames cannot push out audio and vice versa.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

VIDEO_BUFFER = 4  # frames kept per subscription
AUDIO_BUFFER = 32  # audio blocks kept per subscription (about 4 seconds)


@dataclass(slots=True, frozen=True)
class VideoItem:
    """One complete JPEG frame."""

    timestamp_ms: int  # camera uptime in ms
    jpeg: bytes
    width: int
    height: int


@dataclass(slots=True, frozen=True)
class AudioItem:
    """One IMA-ADPCM audio block (516 bytes, not decoded)."""

    timestamp_ms: int
    data: bytes


class MediaSubscription:
    """Bounded buffers of live media for one consumer."""

    def __init__(self, wants_audio: bool, on_close: Callable[[MediaSubscription], None]) -> None:
        self.wants_audio = wants_audio
        self.dropped = 0  # items discarded because the consumer was too slow
        self._video: deque[VideoItem] = deque(maxlen=VIDEO_BUFFER)
        self._audio: deque[AudioItem] = deque(maxlen=AUDIO_BUFFER)
        self._event = asyncio.Event()
        self._error: Exception | None = None
        self._on_close = on_close

    def publish(self, item: VideoItem | AudioItem) -> None:
        """Called by the session for every new item; never blocks."""
        if isinstance(item, AudioItem):
            if not self.wants_audio:
                return
            buffer = self._audio
        else:
            buffer = self._video
        if len(buffer) == buffer.maxlen:
            self.dropped += 1  # the deque discards its oldest entry
        buffer.append(item)
        self._event.set()

    def fail(self, error: Exception) -> None:
        """The session ended: wake the consumer, which gets the error after the buffered items."""
        self._error = error
        self._event.set()

    async def get(self) -> VideoItem | AudioItem:
        """Next item (audio first, it is the more time critical one).

        Raises the session's error once the buffers are drained.
        """
        while True:
            if self._audio:
                return self._audio.popleft()
            if self._video:
                return self._video.popleft()
            if self._error is not None:
                raise self._error
            self._event.clear()
            await self._event.wait()

    def close(self) -> None:
        """Leave: the client stops delivering and may release the session."""
        self._on_close(self)

    async def __aenter__(self) -> MediaSubscription:
        return self

    async def __aexit__(self, *exc) -> None:
        self.close()
