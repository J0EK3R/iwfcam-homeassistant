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
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, RECORDINGS_DIR
from .protocol import (
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    SdDownloadNoData,
    SdDownloadStalled,
)
from .protocol.sdcard import valid_recording_name, verify_avi

if TYPE_CHECKING:  # only for the annotation: coordinator.py imports this module
    from .recordings import IWFCamRecordingsCoordinator

_LOGGER = logging.getLogger(__name__)

_FLUSH_BYTES = 256 * 1024  # downloaded data is written to disk in blocks of about this size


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

    def lookup(self, entry_id: str, name: str, size: int) -> Path | None:
        """The cached file when it is complete (right size); marks it as just used."""
        path = self.path(entry_id, name)
        try:
            if path.stat().st_size != size:
                return None
            os.utime(path)  # least recently used bookkeeping
        except FileNotFoundError:
            return None
        return path

    def _files(self) -> list[Path]:
        return [p for p in self.root.glob("*/*") if p.is_file()] if self.root.exists() else []

    def used(self) -> int:
        """Bytes used by all cached files and partial downloads."""
        return sum(p.stat().st_size for p in self._files())

    def make_room(self, needed: int, reserved: Mapping[Path, int] = MappingProxyType({})) -> None:
        """Delete least recently used files until ``needed`` more bytes fit into the quota.

        ``reserved`` maps the partial files of running downloads (of any camera) to the size they
        will reach: they count with that full size (not with what is written so far) and are never
        deleted. Other partial files (leftovers of failed attempts) go first. Raises
        :class:`CacheFullError` when ``needed`` plus the reservations exceed the whole quota.
        """
        held = sum(reserved.values())
        if needed + held > self.quota:
            raise CacheFullError
        everything = [p for p in self._files() if p not in reserved]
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

    async def async_cleanup(self) -> None:
        """Remove partial downloads left behind by a crash or an earlier failure (once, at setup)."""
        await self.hass.async_add_executor_job(
            self.cache.remove_stale_parts, self.entry_id, dict(self._shared.reserved)
        )

    def size_of(self, name: str) -> int:
        """Size in bytes from the recordings list; ``HomeAssistantError`` for an unknown name."""
        data = self.recordings.data
        for f in data.files if data else ():
            if f.name == name:
                return f.size
        raise _error("sd_recording_unknown")

    async def async_get(self, name: str) -> Path:
        """The recording in the cache, downloading it first when needed (shared by concurrent calls).

        A name or cache path that is not safe (for example a link placed in the cache folder) is
        reported like an unknown recording; nothing outside the camera's folder is ever returned.
        """
        if not valid_recording_name(name):
            raise _error("sd_recording_unknown")
        size = self.size_of(name)
        try:
            cached = await self.hass.async_add_executor_job(self.cache.lookup, self.entry_id, name, size)
        except ValueError as err:
            raise _error("sd_recording_unknown") from err
        if cached is not None:
            return cached
        task = self._tasks.get(name)
        if task is None:
            task = self._tasks[name] = self.hass.async_create_task(self._download(name, size))
            task.add_done_callback(lambda _t, n=name: self._tasks.pop(n, None))
        return await asyncio.shield(task)

    def cancel(self) -> None:
        """Stop running downloads (the entry is unloaded)."""
        for task in list(self._tasks.values()):
            task.cancel()

    def _refuse_during_format(self) -> None:
        """Raise ``sd_busy`` while a format runs (also called inside the client's transfer lock)."""
        if self.recordings.format_guard.lock.locked():
            raise _error("sd_busy")

    async def _download(self, name: str, size: int) -> Path:
        """Download into ``<name>.part``, verify size and AVI header, rename atomically."""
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
                await self.hass.async_add_executor_job(self._reserve, part, size)
            except CacheFullError as err:
                raise _error("sd_cache_full") from err
            handle = await self.hass.async_add_executor_job(part.open, "wb")
            buffer = bytearray()

            async def flush() -> None:
                if buffer:
                    data = bytes(buffer)
                    buffer.clear()
                    await self.hass.async_add_executor_job(handle.write, data)

            async def write(data: bytes) -> None:
                buffer.extend(data)
                if len(buffer) >= _FLUSH_BYTES:
                    await flush()

            await self.client.async_download_sd_file(
                name, size, write, before_start=self._refuse_during_format
            )
            await flush()
            await self.hass.async_add_executor_job(handle.close)
            await self.hass.async_add_executor_job(self._commit, part, final, size)
            ok = True
        except SdDownloadNoData as err:
            raise _error("sd_download_no_data") from err
        except SdDownloadStalled as err:
            raise _error("sd_download_incomplete") from err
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
        _LOGGER.debug("recording cached (%d bytes)", size)
        return final

    def _reserve(self, part: Path, size: int) -> None:
        """Make room and reserve ``size`` bytes for ``part`` in one step, under the shared lock.

        The reservation counts against the quota of every other camera's download as well, so
        several downloads at once can never exceed the quota together.
        """
        with self._shared.lock:
            part.parent.mkdir(parents=True, exist_ok=True)
            self.cache.make_room(size, self._shared.reserved)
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
