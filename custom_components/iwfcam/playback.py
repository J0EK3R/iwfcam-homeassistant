"""Instant playback of a recording: the camera plays it, ffmpeg turns the pictures into a browser stream.

The camera streams the recording as Motion-JPEG (see :mod:`.protocol.playback`). The pictures are written
to the stdin of ffmpeg (the binary of Home Assistant's ffmpeg integration), which makes H.264 in a
FRAGMENTED MP4 on stdout; the HTTP view (:class:`.http_views.IWFCamPlaybackView`) sends that as one chunked
``video/mp4`` response. Nothing is stored on disk.

One :class:`IWFCamPlaybackManager` per camera allows exactly ONE playback at a time and the newest request
wins (a browser often opens the URL twice). There is ONE stop path: the task that owns the playback is
cancelled, and its ``finally`` kills ffmpeg and leaves the playback context of the client, which sends the
stop op to the camera. That path runs when the player disconnects, when another playback takes over, when the
entry is unloaded and when Home Assistant stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .protocol import (
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    PlaybackBusyError,
    PlaybackNoDataError,
    SessionsFullError,
)
from .protocol.sdcard import SdNotAllowedError, valid_recording_name
from .recording_store import find_ffmpeg

if TYPE_CHECKING:
    from .recordings import IWFCamRecordingsCoordinator

_LOGGER = logging.getLogger(__name__)

FIRST_OUTPUT_TIMEOUT = 10.0  # seconds from the first picture to the first byte of the MP4
KILL_TIMEOUT = 3.0  # seconds ffmpeg gets to end after it was killed
CHUNK_BYTES = 64 * 1024  # size of one read of the MP4 output
EXTRA_SECONDS = 15.0  # a playback may run this much longer than the recording
FALLBACK_SECONDS = 35 * 60.0  # the cap when the duration of the recording is not known


def playback_ffmpeg_args(binary: str) -> list[str]:
    """The ffmpeg command line: JPEG pictures on stdin -> fragmented H.264 / MP4 on stdout.

    The pictures get wall-clock time stamps (they arrive in real time, whatever the camera's real frame
    rate), ``fps=15`` makes the output constant-rate, the size is made even and the pixel format yuv420p
    (what browsers accept); ``zerolatency`` and the fragmented MP4 let the player start at once. No audio.
    """
    return [
        binary, "-nostdin", "-v", "error",
        "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
        "-use_wallclock_as_timestamps", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-i", "pipe:0",
        "-an",
        "-vf", "fps=15,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "15", "-bf", "0",
        "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1",
    ]  # fmt: skip


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    """A translated error of this integration."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders or None
    )


class PlaybackStream:
    """One running playback: the owning task, the ffmpeg process and its MP4 output."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.process: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task[None] | None = None
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()  # the camera delivers
        self.stderr_tail = b""  # the end of ffmpeg's error output, for the message of a failure

    async def chunks(self) -> AsyncIterator[bytes]:
        """The MP4 bytes as they come. The first one is awaited at most :data:`FIRST_OUTPUT_TIMEOUT` seconds.

        Raises a translated ``HomeAssistantError`` when ffmpeg delivers nothing in time or ends without output;
        a normal end (the recording is over, or the playback was stopped) just ends the iteration.
        """
        process = self.process
        assert process is not None and process.stdout is not None
        first = True
        while True:
            try:
                data = await asyncio.wait_for(process.stdout.read(CHUNK_BYTES), FIRST_OUTPUT_TIMEOUT if first else None)
            except TimeoutError as err:
                raise _error("sd_playback_failed", error=f"no video within {FIRST_OUTPUT_TIMEOUT:.0f} s") from err
            if not data:
                if first:
                    reason = self.stderr_tail.decode(errors="replace") or "ffmpeg ended"
                    raise _error("sd_playback_failed", error=reason)
                return
            first = False
            yield data


class IWFCamPlaybackManager:
    """Plays recordings of one camera: one at a time, the newest request wins."""

    def __init__(self, hass: HomeAssistant, client: IWFCamClient, recordings: IWFCamRecordingsCoordinator) -> None:
        self.hass = hass
        self.client = client
        self.recordings = recordings
        self.current: PlaybackStream | None = None
        self.playback_supported: bool | None = None  # None = not tried yet; False after "no playback stream"
        self._start_lock = asyncio.Lock()  # starts (and takeovers) are one after the other

    async def async_ffmpeg_binary(self) -> str | None:
        """Path of ffmpeg, or None when it is not installed."""
        return await self.hass.async_add_executor_job(find_ffmpeg, self.hass)

    async def async_start(self, name: str) -> PlaybackStream:
        """Start playing ``name`` (a running playback of this camera is stopped first).

        Returns when the camera delivers pictures and ffmpeg runs; every failure is a translated
        ``HomeAssistantError`` (unknown recording, format or download running, no ffmpeg, camera
        without playback stream, session slots full).
        """
        if not valid_recording_name(name):
            raise _error("sd_recording_unknown")
        duration = self._duration(name)  # unknown recording -> error before anything is stopped
        binary = await self.async_ffmpeg_binary()
        if binary is None:
            raise _error("sd_playback_ffmpeg_missing")
        async with self._start_lock:
            await self.async_stop()  # newest wins
            stream = PlaybackStream(name)
            self.current = stream
            stream.task = self.hass.async_create_task(self._run(stream, binary, duration))
            try:
                await asyncio.shield(stream.ready)
            except BaseException:
                await self.async_stop_if_current(stream)
                raise
            return stream

    def _duration(self, name: str) -> float:
        """The cap of a playback of ``name``: its duration plus a margin (``HomeAssistantError`` if unknown)."""
        data = self.recordings.data
        for f in data.files if data else ():
            if f.name == name:
                return f.duration_s + EXTRA_SECONDS if f.duration_s > 0 else FALLBACK_SECONDS
        raise _error("sd_recording_unknown")

    def _refuse_during_format(self) -> None:
        """Raise ``sd_busy`` while a format runs (called inside the client's transfer lock)."""
        if self.recordings.format_guard.lock.locked():
            raise _error("sd_busy")

    async def async_stop(self) -> None:
        """Stop the running playback, if any (idempotent): ffmpeg is killed and the camera told to stop."""
        stream = self.current
        if stream is not None:
            await self.async_stop_if_current(stream)

    async def async_stop_if_current(self, stream: PlaybackStream) -> None:
        """Stop ``stream`` when it is still the current one (a view that ends calls this: always safe)."""
        if self.current is stream:
            self.current = None
        task = stream.task
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task  # its finally clauses kill ffmpeg and stop the camera

    async def _run(self, stream: PlaybackStream, binary: str, max_seconds: float) -> None:
        """Own the playback: the camera session, ffmpeg and the picture pump. The stop path is its ``finally``."""
        process: asyncio.subprocess.Process | None = None
        stderr_task: asyncio.Task[None] | None = None
        try:
            async with self.client.async_play_sd_file(
                stream.name, before_start=self._refuse_during_format, max_seconds=max_seconds
            ) as playing:
                process = stream.process = await asyncio.create_subprocess_exec(
                    *playback_ffmpeg_args(binary),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stderr_task = asyncio.create_task(self._collect_stderr(stream, process))
                self.playback_supported = True
                if not stream.ready.done():
                    stream.ready.set_result(None)
                assert process.stdin is not None
                async for jpeg in playing.frames():
                    process.stdin.write(jpeg)
                    await process.stdin.drain()
                process.stdin.close()  # the recording is over: ffmpeg flushes and ends
                await process.wait()
        except asyncio.CancelledError:
            raise
        except PlaybackNoDataError as err:
            self.playback_supported = False
            self._fail(stream, _error("sd_playback_unavailable"), err)
        except PlaybackBusyError as err:
            self._fail(stream, _error("sd_download_busy"), err)
        except SessionsFullError as err:
            self._fail(stream, _error("sd_sessions_full"), err)
        except HomeAssistantError as err:  # for example sd_busy from before_start
            self._fail(stream, err, err)
        except (SdNotAllowedError, CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            self._fail(stream, _error("setting_failed", error=str(err) or type(err).__name__), err)
        except Exception as err:  # noqa: BLE001 - whatever happens, the waiting request must get an answer
            _LOGGER.exception("playback of %s failed unexpectedly", stream.name)
            self._fail(stream, _error("sd_playback_failed", error=type(err).__name__), err)
        finally:
            if self.current is stream:
                self.current = None
            self._fail(stream, _error("sd_playback_failed", error="stopped"), None)  # no-op once answered
            await self._kill(process)
            if stderr_task is not None:
                stderr_task.cancel()

    @staticmethod
    def _fail(stream: PlaybackStream, error: HomeAssistantError, cause: Exception | None) -> None:
        """Report a failure to whoever waits for the start; later failures are only logged."""
        _LOGGER.debug("playback of %s failed: %s", stream.name, cause)
        if not stream.ready.done():
            stream.ready.set_exception(error)

    @staticmethod
    async def _collect_stderr(stream: PlaybackStream, process: asyncio.subprocess.Process) -> None:
        """Keep the end of ffmpeg's error output (500 bytes) for the message of a failure."""
        assert process.stderr is not None
        while data := await process.stderr.read(4096):
            stream.stderr_tail = (stream.stderr_tail + data)[-500:]

    @staticmethod
    async def _kill(process: asyncio.subprocess.Process | None) -> None:
        """End ffmpeg for good: kill it and wait a little (also when the task was cancelled)."""
        if process is None or process.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
            await asyncio.wait_for(process.wait(), KILL_TIMEOUT)
