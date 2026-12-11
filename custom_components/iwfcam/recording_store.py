"""Downloaded recordings: the quota limited cache and the store that fills it.

:class:`RecordingCache` keeps the AVI files below ``<config>/iwfcam_recordings/<entry id>/``. Its
file operations are blocking and must run in an executor. The total size is limited by the quota
(option ``recording_cache_mb``): before a download the least recently used files are deleted until
the new one fits, and a recording that is larger than the quota is refused. Names are validated
(``YYYY-MM-DD_HH-MM-SS.avi`` style, no path parts) and every path is checked to stay inside the
camera's folder.

:class:`IWFCamRecordingStore` downloads a recording into the cache on demand (read-only towards the
card): one transfer at a time, concurrent requests for the same file share one download, a format
in progress refuses it, a failed download never leaves a final file. Errors are translated
``HomeAssistantError`` keys.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, PLAYBACK_MIME, RECORDING_MIME, RECORDINGS_DIR
from .protocol import (
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    SdDownloadNoData,
    SdDownloadStalled,
    SdDownloadTooLarge,
)
from .protocol.client import DOWNLOAD_MAX_BYTES
from .protocol.sdcard import riff_total, valid_recording_name, verify_avi

if TYPE_CHECKING:  # only for the annotation: coordinator.py imports this module
    from .recordings import IWFCamRecordingsCoordinator

_LOGGER = logging.getLogger(__name__)

_FIRST_RESERVE = 16 * 1024  # reserved before the first chunk; the AVI header then announces the real length
_FLUSH_BYTES = 256 * 1024  # downloaded data is written to disk in blocks of about this size


TRANSCODE_TIMEOUT = 900.0  # seconds after which a transcode is stopped


def find_ffmpeg(hass: HomeAssistant) -> str | None:
    """The ffmpeg binary: the one configured for Home Assistant's ffmpeg integration, else ``ffmpeg``.

    Returns None when it is not installed on the host (blocking: run in an executor).
    """
    binary = "ffmpeg"
    try:
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        binary = get_ffmpeg_manager(hass).binary
    except (ImportError, ValueError):  # the integration or its library is not there: try the default name
        pass
    return shutil.which(binary)


def transcode_args(binary: str, avi: Path, out: Path) -> list[str]:
    """The ffmpeg command line: Motion-JPEG AVI -> H.264 / MP4 that a browser can play.

    Video is made even-sized and yuv420p (what players accept), the first audio track is mapped when there is
    one (``?``), otherwise the MP4 has no audio. ``+faststart`` lets the player seek and start early.
    """
    return [
        binary, "-nostdin", "-y", "-v", "error",
        "-i", str(avi),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-movflags", "+faststart",
        "-f", "mp4", str(out),
    ]  # fmt: skip


def avi_is_complete(path: Path) -> bool:
    """True when the cached AVI is whole: its size is the RIFF size in its header plus 8.

    Downloads of 0.21.0 / 0.21.1 stopped early and left short files. A file whose header does not
    announce a plausible length (0 or huge, see :func:`riff_total`) cannot be judged and counts as
    complete as long as it starts like an AVI; an empty or foreign file never does.
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
        size = path.stat().st_size
    except OSError:
        return False
    if not verify_avi(head):
        return False
    total = riff_total(head, DOWNLOAD_MAX_BYTES)
    return total == 0 or size == total


class CacheFullError(Exception):
    """The recording is larger than the whole cache quota."""


class RecordingCache:
    """The cache folder of all cameras with a size quota (blocking, use an executor)."""

    def __init__(self, root: Path, quota_bytes: int) -> None:
        self.root = root
        self.quota = quota_bytes

    def path(self, entry_id: str, name: str) -> Path:
        """The final path of a recording; ``ValueError`` for a name or id that could leave the folder."""
        if not valid_recording_name(name) or not entry_id.isalnum():
            raise ValueError("invalid recording name")
        folder = (self.root / entry_id).resolve()
        path = (folder / name).resolve()
        if path.parent != folder or Path(name).name != name:
            raise ValueError("invalid recording name")
        return path

    def mp4_path(self, entry_id: str, name: str) -> Path:
        """The path of the transcoded MP4 of a recording (same validation as :meth:`path`)."""
        return self.path(entry_id, name).with_suffix(".mp4")

    def lookup_mp4(self, entry_id: str, name: str) -> Path | None:
        """The cached MP4 of a recording when it exists and is not empty; marks it as just used."""
        path = self.mp4_path(entry_id, name)
        try:
            if path.stat().st_size == 0:
                return None
            if self.path(entry_id, name).exists() and self.lookup(entry_id, name) is None:
                return None  # the AVI was incomplete and is gone now: so is the MP4 made from it
            os.utime(path)  # least recently used bookkeeping
        except FileNotFoundError:
            return None
        return path

    def lookup(self, entry_id: str, name: str) -> Path | None:
        """The cached AVI when it exists and is complete; marks it as just used.

        An incomplete file (a leftover of the short downloads of 0.21.0 / 0.21.1) is deleted together
        with the MP4 made from it, so that the recording is fetched again instead of delivered.
        """
        path = self.path(entry_id, name)
        if not path.exists():
            return None
        if not avi_is_complete(path):
            path.unlink(missing_ok=True)
            self.mp4_path(entry_id, name).unlink(missing_ok=True)
            return None
        os.utime(path)  # least recently used bookkeeping
        return path

    def remove_broken(self, entry_id: str) -> None:
        """Delete the incomplete AVIs of one camera (and their MP4s) and every empty partial download."""
        folder = self.root / entry_id
        if not entry_id.isalnum() or not folder.is_dir():
            return
        for avi in folder.glob("*.avi"):
            if not avi_is_complete(avi):
                avi.unlink(missing_ok=True)
                avi.with_suffix(".mp4").unlink(missing_ok=True)

    def _files(self) -> list[Path]:
        return [p for p in self.root.glob("*/*") if p.is_file()] if self.root.exists() else []

    def used(self) -> int:
        """Bytes used by all cached files and partial downloads."""
        return sum(p.stat().st_size for p in self._files())

    def make_room(
        self, needed: int, reserved: Mapping[Path, int] = MappingProxyType({}), protect: Path | None = None
    ) -> None:
        """Delete least recently used files until ``needed`` more bytes fit into the quota.

        ``reserved`` maps the partial files of running downloads (of any camera) to the size they
        will reach: they count with that full size (not with what is written so far) and are never
        deleted. Other partial files (leftovers of failed attempts) go first. Raises
        :class:`CacheFullError` when ``needed`` plus the reservations exceed the whole quota. ``protect`` is the
        partial file the ``needed`` bytes are for (when its reservation grows): it is neither counted nor deleted.
        """
        held = sum(reserved.values())
        if needed + held > self.quota:
            raise CacheFullError
        everything = [p for p in self._files() if p not in reserved and p != protect]
        used = held + sum(p.stat().st_size for p in everything)
        deletable = sorted(
            everything,
            key=lambda p: (p.suffix != ".part", p.stat().st_mtime),  # .part first, then oldest
        )
        for path in deletable:
            if used + needed <= self.quota:
                break
            used -= path.stat().st_size
            path.unlink(missing_ok=True)

    def remove_stale_parts(self, entry_id: str, reserved: Mapping[Path, int] = MappingProxyType({})) -> None:
        """Delete leftover partial downloads of one camera (not those of running downloads)."""
        if entry_id.isalnum():
            for part in (self.root / entry_id).glob("*.part"):
                if part not in reserved:
                    part.unlink(missing_ok=True)

    def remove_entry(self, entry_id: str) -> None:
        """Delete everything of one camera (the camera was removed from Home Assistant)."""
        if entry_id.isalnum():
            shutil.rmtree(self.root / entry_id, ignore_errors=True)


class _SharedState:
    """What all cameras' stores share: the running downloads' reservations and one lock.

    The cache folder is common to all cameras, so the quota check and the protection of running
    downloads must be too (the check and the reservation happen under ``lock``).
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reserved: dict[Path, int] = {}  # partial file of a running download -> size it will reach
        self.downloading: set[tuple[str, str]] = set()  # (camera entry id, name) of the one running download


def _shared(hass: HomeAssistant) -> _SharedState:
    """The shared state of this Home Assistant instance."""
    return hass.data.setdefault(f"{DOMAIN}_recording_cache", _SharedState())


class IWFCamRecordingStore:
    """Downloads recordings of one camera into the cache on demand."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client: IWFCamClient,
        recordings: IWFCamRecordingsCoordinator,
        quota_mb: int,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.client = client
        self.recordings = recordings
        self.cache = RecordingCache(Path(hass.config.path(RECORDINGS_DIR)), quota_mb * 1024 * 1024)
        self._shared = _shared(hass)
        self._tasks: dict[str, asyncio.Task[Path]] = {}  # running downloads by name
        self._transcodes: dict[str, asyncio.Task[Path | None]] = {}  # running transcodes by name
        self._transcode_lock = asyncio.Lock()
        self._transcode_failed: set[str] = set()  # recordings ffmpeg could not transcode (this run)
        self._ffmpeg_missing_logged = False

    async def async_cleanup(self) -> None:
        """Remove incomplete AVIs and partial downloads left behind by a crash or an earlier version (at setup)."""
        await self.hass.async_add_executor_job(self.cache.remove_broken, self.entry_id)
        await self.hass.async_add_executor_job(
            self.cache.remove_stale_parts, self.entry_id, dict(self._shared.reserved)
        )

    def size_of(self, name: str) -> int:
        """Size in bytes from the recordings list; ``HomeAssistantError`` for an unknown name."""
        data = self.recordings.data
        for f in data.files if data else ():
            if f.name == name:
                return f.size_bytes
        raise _error("sd_recording_unknown")

    async def async_get(self, name: str) -> Path:
        """The recording in the cache, downloading it first when needed (shared by concurrent calls).

        A name or cache path that is not safe (for example a link placed in the cache folder) is
        reported like an unknown recording; nothing outside the camera's folder is ever returned.
        """
        if not valid_recording_name(name):
            raise _error("sd_recording_unknown")
        self.size_of(name)  # an unknown recording is an error before anything is fetched
        try:
            cached = await self.hass.async_add_executor_job(self.cache.lookup, self.entry_id, name)
        except ValueError as err:
            raise _error("sd_recording_unknown") from err
        if cached is not None:
            return cached
        task = self._tasks.get(name)  # exactly one download per recording: later callers join it
        if task is None:
            task = self._start_download(name)
        return await asyncio.shield(task)

    def _start_download(self, name: str) -> asyncio.Task[Path]:
        """Start the download of ``name``; at most ONE download runs at a time (all cameras).

        The camera answers one request at a time anyway, so further downloads would only queue up
        behind the running one (each click on another recording used to add a 15 minute wait). They
        are refused at once with ``sd_download_busy`` and can be tried again when it is done.
        """
        key = (self.entry_id, name)
        if self._shared.downloading - {key}:
            raise _error("sd_download_busy")
        self._shared.downloading.add(key)
        task = self._tasks[name] = self.hass.async_create_task(self._download(name))

        def done(_task: asyncio.Task[Path]) -> None:
            self._tasks.pop(name, None)
            self._shared.downloading.discard(key)

        task.add_done_callback(done)
        return task

    async def async_get_playable(self, name: str) -> tuple[Path, str]:
        """The recording as something a player can show: ``(path, mime type)``.

        The recordings are Motion-JPEG in AVI, which browsers and most players cannot play. The AVI is
        transcoded once to H.264 / MP4 with ffmpeg (the binary of Home Assistant's ffmpeg integration) and
        the MP4 is kept in the cache (it counts against the quota); later calls reuse it. Without ffmpeg,
        or when the transcode fails, the AVI itself is returned (and the reason is logged): no crash.
        """
        if not valid_recording_name(name):
            raise _error("sd_recording_unknown")
        self.size_of(name)  # an unknown recording is an error before anything is fetched
        try:
            mp4 = await self.hass.async_add_executor_job(self.cache.lookup_mp4, self.entry_id, name)
        except ValueError as err:
            raise _error("sd_recording_unknown") from err
        if mp4 is not None:
            return mp4, PLAYBACK_MIME
        avi = await self.async_get(name)
        if name in self._transcode_failed:
            return avi, RECORDING_MIME
        task = self._transcodes.get(name)
        if task is None:
            task = self._transcodes[name] = self.hass.async_create_task(self._transcode(name, avi))
            task.add_done_callback(lambda _t, n=name: self._transcodes.pop(n, None))
        mp4 = await asyncio.shield(task)
        return (mp4, PLAYBACK_MIME) if mp4 is not None else (avi, RECORDING_MIME)

    async def _ffmpeg_binary(self) -> str | None:
        """Path of the ffmpeg binary (the one configured for Home Assistant's ffmpeg integration), or None."""
        return await self.hass.async_add_executor_job(find_ffmpeg, self.hass)

    async def _transcode(self, name: str, avi: Path) -> Path | None:
        """Transcode ``avi`` to the cached MP4; None (and a log line) when that is not possible."""
        binary = await self._ffmpeg_binary()
        if binary is None:
            if not self._ffmpeg_missing_logged:
                self._ffmpeg_missing_logged = True
                _LOGGER.warning(
                    "Playback needs ffmpeg; AVI/MJPEG is not playable in a browser. ffmpeg was not found, "
                    "so the recordings are delivered as AVI"
                )
            return None
        mp4 = self.cache.mp4_path(self.entry_id, name)
        part = mp4.with_name(mp4.name + ".part")
        size = avi.stat().st_size if avi.exists() else self.size_of(name)
        try:
            await self.hass.async_add_executor_job(self._reserve, part, size)  # the MP4 is of the AVI's order of size
        except CacheFullError:
            _LOGGER.warning("The recording cache is too small to hold the transcoded recording; delivering the AVI")
            return None
        try:
            async with self._transcode_lock:  # one transcode at a time: it is CPU heavy
                code, error = await self._run_ffmpeg(transcode_args(binary, avi, part))
            if code == 0 and await self.hass.async_add_executor_job(self._commit_mp4, part, mp4):
                return mp4
            _LOGGER.warning("ffmpeg could not transcode the recording (exit %s): %s", code, error or "no output")
        except OSError as err:  # for example the binary vanished
            _LOGGER.warning("ffmpeg could not be run: %s", err)
        finally:
            self._shared.reserved.pop(part, None)
            await self.hass.async_add_executor_job(partial(part.unlink, missing_ok=True))
        self._transcode_failed.add(name)  # do not try again on every play: deliver the AVI
        return None

    async def _run_ffmpeg(self, args: list[str]) -> tuple[int, str]:
        """Run ffmpeg; returns its exit code and the end of its error output."""
        process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), TRANSCODE_TIMEOUT)
        except TimeoutError:
            process.kill()
            await process.wait()
            return -1, "timeout"
        return process.returncode or 0, stderr.decode(errors="replace")[-500:].strip()

    @staticmethod
    def _commit_mp4(part: Path, mp4: Path) -> bool:
        """Move the finished MP4 into place; False when ffmpeg left nothing usable."""
        if not part.exists() or part.stat().st_size == 0:
            return False
        os.replace(part, mp4)
        return True

    def cancel(self) -> None:
        """Stop running downloads and transcodes (the entry is unloaded)."""
        for task in [*self._tasks.values(), *self._transcodes.values()]:
            task.cancel()

    def _refuse_during_format(self) -> None:
        """Raise ``sd_busy`` while a format runs (also called inside the client's transfer lock)."""
        if self.recordings.format_guard.lock.locked():
            raise _error("sd_busy")

    async def _download(self, name: str) -> Path:
        """Download into ``<name>.part``, verify the size received and the AVI header, rename atomically.

        A small first amount is reserved in the cache; the real length comes from the AVI header (the list gives
        only an approximate size) and grows the reservation.
        """
        self._refuse_during_format()
        try:
            final = self.cache.path(self.entry_id, name)
        except ValueError as err:
            raise _error("sd_recording_unknown") from err
        part = final.with_name(name + ".part")
        handle = None
        ok = False
        try:
            try:
                await self.hass.async_add_executor_job(self._reserve, part, _FIRST_RESERVE)
            except CacheFullError as err:
                raise _error("sd_cache_full") from err
            buffer = bytearray()  # the file is created with the first data, so a download that gets none leaves nothing

            async def flush() -> None:
                nonlocal handle
                if buffer:
                    if handle is None:
                        handle = await self.hass.async_add_executor_job(part.open, "wb")
                    data = bytes(buffer)
                    buffer.clear()
                    await self.hass.async_add_executor_job(handle.write, data)

            async def write(data: bytes) -> None:
                buffer.extend(data)
                if len(buffer) >= _FLUSH_BYTES:
                    await flush()

            async def on_total(total: int) -> None:
                """The AVI header announced the real length: reserve that much (or refuse when it does not fit)."""
                try:
                    await self.hass.async_add_executor_job(self._reserve, part, total)
                except CacheFullError as err:
                    raise _error("sd_cache_full") from err

            written = await self.client.async_download_sd_file(
                name, write, before_start=self._refuse_during_format, on_total=on_total
            )
            await flush()
            if handle is None:  # nothing was received (the client raises before, this is only a guard)
                raise SdDownloadNoData("the recording is empty")
            await self.hass.async_add_executor_job(handle.close)
            await self.hass.async_add_executor_job(self._commit, part, final, written)
            ok = True
        except SdDownloadNoData as err:
            raise _error("sd_download_no_data") from err
        except SdDownloadStalled as err:
            raise _error("sd_download_incomplete") from err
        except SdDownloadTooLarge as err:
            raise _error("sd_download_too_large") from err
        except ValueError as err:  # size or AVI header check failed
            raise _error("sd_download_invalid") from err
        except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="setting_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        finally:
            # Whatever happened: the reservation ends, and a failed download leaves no file.
            self._shared.reserved.pop(part, None)
            if not ok:
                await self.hass.async_add_executor_job(self._discard, handle, part)
        _LOGGER.debug("recording cached")
        return final

    def _reserve(self, part: Path, size: int) -> None:
        """Make room and reserve ``size`` bytes for ``part`` in one step, under the shared lock.

        The reservation counts against the quota of every other camera's download as well, so
        several downloads at once can never exceed the quota together.
        """
        with self._shared.lock:
            part.parent.mkdir(parents=True, exist_ok=True)
            others = {p: n for p, n in self._shared.reserved.items() if p != part}  # a growing reservation
            self.cache.make_room(size, others, protect=part)
            self._shared.reserved[part] = size

    @staticmethod
    def _commit(part: Path, final: Path, size: int) -> None:
        """Check the temporary file and move it into place (``ValueError`` when it is not the recording)."""
        with part.open("rb") as fh:
            head = fh.read(12)
        if part.stat().st_size != size or not verify_avi(head):
            raise ValueError("the downloaded file is not the recording")
        os.replace(part, final)

    @staticmethod
    def _discard(handle, part: Path) -> None:
        try:
            if handle is not None:
                handle.close()
        finally:
            part.unlink(missing_ok=True)


def _error(key: str) -> HomeAssistantError:
    """A translated error of this integration."""
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
