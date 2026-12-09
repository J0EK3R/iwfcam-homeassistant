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
from pathlib import Path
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

    def make_room(self, needed: int, keep: frozenset[Path] = frozenset()) -> None:
        """Delete least recently used files until ``needed`` more bytes fit into the quota.

        Partial downloads of earlier (failed) attempts go first; the files in ``keep`` (running
        downloads) count as used but are never deleted. Raises :class:`CacheFullError` when
        ``needed`` exceeds the whole quota.
        """
        if needed > self.quota:
            raise CacheFullError
        everything = self._files()
        used = sum(p.stat().st_size for p in everything)
        deletable = sorted(
            (p for p in everything if p not in keep),
            key=lambda p: (p.suffix != ".part", p.stat().st_mtime),  # .part first, then oldest
        )
        for path in deletable:
            if used + needed <= self.quota:
                break
            used -= path.stat().st_size
            path.unlink(missing_ok=True)

    def remove_entry(self, entry_id: str) -> None:
        """Delete everything of one camera (the camera was removed from Home Assistant)."""
        if entry_id.isalnum():
            shutil.rmtree(self.root / entry_id, ignore_errors=True)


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
        self._tasks: dict[str, asyncio.Task[Path]] = {}  # running downloads by name
        self._active: set[Path] = set()  # partial files of running downloads (never evicted)

    def size_of(self, name: str) -> int:
        """Size in bytes from the recordings list; ``HomeAssistantError`` for an unknown name."""
        data = self.recordings.data
        for f in data.files if data else ():
            if f.name == name:
                return f.size
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_recording_unknown")

    async def async_get(self, name: str) -> Path:
        """The recording in the cache, downloading it first when needed (shared by concurrent calls)."""
        if not valid_recording_name(name):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_recording_unknown")
        size = self.size_of(name)
        cached = await self.hass.async_add_executor_job(self.cache.lookup, self.entry_id, name, size)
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

    async def _download(self, name: str, size: int) -> Path:
        """Download into ``<name>.part``, verify size and AVI header, rename atomically."""
        if self.recordings.format_guard.lock.locked():
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_busy")
        final = self.cache.path(self.entry_id, name)
        part = final.with_name(name + ".part")
        self._active.add(part)
        try:
            await self.hass.async_add_executor_job(self._prepare, part, size)
        except CacheFullError as err:
            self._active.discard(part)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_cache_full") from err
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

        ok = False
        try:
            await self.client.async_download_sd_file(name, size, write)
            await flush()
            await self.hass.async_add_executor_job(handle.close)
            await self.hass.async_add_executor_job(self._commit, part, final, size)
            ok = True
        except SdDownloadNoData as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_download_no_data") from err
        except SdDownloadStalled as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_download_incomplete") from err
        except ValueError as err:  # size or AVI header check failed
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_download_invalid") from err
        except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="setting_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        finally:
            self._active.discard(part)
            if not ok:  # a failed download never leaves a file
                await self.hass.async_add_executor_job(self._discard, handle, part)
        _LOGGER.debug("recording cached (%d bytes)", size)
        return final

    def _prepare(self, part: Path, size: int) -> None:
        part.parent.mkdir(parents=True, exist_ok=True)
        self.cache.make_room(size, frozenset(self._active))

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
            handle.close()
        finally:
            part.unlink(missing_ok=True)
