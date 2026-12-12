"""Firmware management of one camera: latest official version, flashing and restoring.

:class:`IWFCamFirmwareCoordinator` polls the vendor update service (rarely, it is
a public server) and compares the answer with the version the camera reports.
It also performs the flash itself (:meth:`async_flash`), started from the options dialog
(:meth:`async_start_flash`) after the user confirmed the warning; there is no update entity and no
flash button any more:

1. ``official`` - download the latest official image, verify it, keep a copy as
   the restore image, flash it;
2. ``restore``  - flash the restore image saved by an earlier official download;
3. ``file``     - flash the local image configured in the options.

Every image is verified with the camera's own download-time checks before it is
offered. Flashing serves the verified image over HTTP on the local network and
sends the camera the OTA trigger with that URL (the same path as the
``ota`` / ``fw`` commands of iwfcam-bridge).

WARNING: the OTA trigger is unvalidated on real hardware and can brick the
camera (recovery only over the hardware UART). Flashing is therefore started only
after an explicit confirmation in the options dialog (every attempt needs its own) and is
always at the user's own risk. Only the latest official firmware is available: the vendor
service has no list of older versions.

Independently of flashing, the coordinator keeps the latest official image
cached on disk (the "stock image", ``stock_<entry_id>.bin``): once per new
version on the poll and on demand from the options dialog ("Download official firmware"). The
cached image is only stored and displayed; it is a separate file from the
restore image and no flash source reads it (point the ``file`` source at it).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web
from homeassistant.components import persistent_notification
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_FIRMWARE,
    CONF_FIRMWARE_FILE,
    DOMAIN,
    FIRMWARE_DIR,
    FIRMWARE_POLL_INTERVAL,
    OTA_GRACE_SECONDS,
    OTA_SERVE_SECONDS,
    POST_FLASH_REFRESH_DELAY,
    SOURCE_FILE,
    SOURCE_OFFICIAL,
    SOURCE_RESTORE,
    UPDATE_URL,
)
from .coordinator import IWFCamConfigEntry, IWFCamCoordinator
from .protocol import LoginError, SettingNotAcknowledged, resolve_host
from .protocol.client import IWFCamClient, local_ip_for
from .protocol.firmware import (
    FirmwareError,
    Offer,
    UpdateParams,
    async_download,
    async_query_latest,
    async_query_latest_official,
    installed_version,
    is_custom_model,
    parse_model,
    verify_rbl,
)

_LOGGER = logging.getLogger(__name__)

# Path the image is served under (the camera gets the full URL in the trigger).
_SERVE_PATH = "/firmware.bin"


@dataclass(frozen=True, slots=True)
class FirmwareInfo:
    """What is known about the installed and the latest official firmware (None = unknown)."""

    model: str | None = None  # model string reported by the camera, e.g. "1.5.12 A BH&C"
    installed: str | None = None  # dotted installed version
    custom: bool | None = None  # True when the middle token of the model string is not "A"
    latest: str | None = None  # dotted latest official version; equals ``installed`` when nothing newer exists
    offer: Offer | None = None  # the newer official upgrade, None when up to date or unknown


@dataclass(frozen=True, slots=True)
class StockImage:
    """The cached latest official image of one camera."""

    version: str  # dotted version the image was downloaded for, e.g. "1.5.12"
    path: Path  # where the image lives (``stock_<entry_id>.bin``)
    size: int  # image size in bytes
    sha256: str  # hex SHA-256 of the image


class IWFCamFirmwareCoordinator(DataUpdateCoordinator[FirmwareInfo]):
    """Knows installed vs latest official firmware and flashes images (see module docstring)."""

    config_entry: IWFCamConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient, main: IWFCamCoordinator
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title} firmware",
            update_interval=FIRMWARE_POLL_INTERVAL,
        )
        self.client = client
        self._main = main  # holds the device info (model string) of this run
        self.armed = False  # flashing is refused until the user arms it explicitly
        self.flashing = False  # a flash is running
        self._lock = asyncio.Lock()
        self._start_task: asyncio.Task | None = None  # the background flash started by start_flash
        self.stock: StockImage | None = None  # cached latest official image (None = nothing cached)
        self._stock_loaded = False  # the cache on disk has been read once
        self._stock_lock = asyncio.Lock()  # serialises poll and button downloads
        self._cache_task: asyncio.Task | None = None  # background auto-cache run of the last poll
        self._no_offer_logged = False  # the "service offers no image" note was logged once

    # ----------------------------------------------------------- state

    def _model(self) -> str | None:
        """Model string of the camera: this run's device info, else the stored one."""
        if self._main.details is not None:
            return self._main.details.firmware
        return self.config_entry.data.get(CONF_FIRMWARE)

    def restore_path(self) -> Path:
        """Where the restore image of this camera is kept (never inside the repository)."""
        return Path(self.hass.config.path(FIRMWARE_DIR, f"restore_{self.config_entry.entry_id}.bin"))

    def stock_path(self) -> Path:
        """Where the cached latest official image is kept (separate from the restore image)."""
        return stock_image_path(self.hass, self.config_entry.entry_id)

    async def _async_update_data(self) -> FirmwareInfo:
        """Compare the installed version with the latest official one.

        A vendor server that cannot be reached is no error: the installed version
        stays visible and the latest version becomes unknown.
        """
        if not self._stock_loaded:
            self.stock = await self.hass.async_add_executor_job(read_stock_image, self.hass, self.config_entry.entry_id)
            self._stock_loaded = True
        model = self._model()
        if not model:
            return FirmwareInfo()
        try:
            params = parse_model(model)
        except FirmwareError as err:
            _LOGGER.debug("model string not usable for an update query: %s", err)
            return FirmwareInfo(model=model, custom=is_custom_model(model))
        installed = installed_version(model)
        custom = is_custom_model(model)
        try:
            offer = await async_query_latest(async_get_clientsession(self.hass), params, UPDATE_URL)
        except FirmwareError as err:
            _LOGGER.debug("no answer from the update service: %s", err)
            return FirmwareInfo(model=model, installed=installed, custom=custom)
        # Keep the latest official image on disk, in the background: the poll (and the entry
        # setup that awaits the first poll) must not wait for a slow vendor download.
        self._schedule_auto_cache(params, (offer, params) if offer else None)  # no offer: 204 was just seen
        # No offer = nothing newer than the installed version: the camera is up to date.
        return FirmwareInfo(
            model=model,
            installed=installed,
            custom=custom,
            latest=offer.version if offer else installed,
            offer=offer,
        )

    # ----------------------------------------------------------- stock image cache

    def _schedule_auto_cache(self, params: UpdateParams, known: tuple[Offer, UpdateParams] | None) -> None:
        """Start the automatic caching as a background task unless the previous run is still going.

        The task belongs to the config entry, so unloading the entry cancels it.
        """
        if self._cache_task is not None and not self._cache_task.done():
            return
        self._cache_task = self.config_entry.async_create_background_task(
            self.hass, self._async_auto_cache(params, known), f"{DOMAIN} cache official firmware"
        )

    async def _async_auto_cache(self, params: UpdateParams, known: tuple[Offer, UpdateParams] | None) -> None:
        """Cache the latest official image after a poll; any failure is logged, the old cache stays."""
        try:
            await self._async_store_stock(params, known, force=False, skip_normal=True)
        except (FirmwareError, OSError) as err:
            _LOGGER.debug("latest official image not cached: %s", err)

    async def async_download_stock(self) -> None:
        """Fetch the latest official image now, even when this version is cached (the button).

        Raises ``HomeAssistantError`` when the camera model is unknown, the
        vendor cannot be reached or the image fails verification.
        """
        model = self._model()
        try:
            if not model:
                raise FirmwareError("the camera model is not known yet")
            await self._async_store_stock(parse_model(model), None, force=True)
        except (FirmwareError, OSError) as err:  # OSError: disk full, read-only folder
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err

    async def _async_store_stock(
        self, params: UpdateParams, known: tuple[Offer, UpdateParams] | None, *, force: bool, skip_normal: bool = False
    ) -> None:
        """Download, verify and store the latest official image unless this version is cached.

        ``known`` is an offer the poll already has (saves a query); otherwise the
        latest offer is looked up (``skip_normal``: the poll just saw 204), with a lowered CurrVer when the camera is up
        to date. Nothing is written when the download or verification fails, so
        a previous cache survives. ``FirmwareError`` for every failure.
        """
        async with self._stock_lock:
            await self._async_store_stock_locked(params, known, force=force, skip_normal=skip_normal)

    async def _async_store_stock_locked(
        self, params: UpdateParams, known: tuple[Offer, UpdateParams] | None, *, force: bool, skip_normal: bool = False
    ) -> bytes | None:
        """Body of :meth:`_async_store_stock`; the caller must hold ``_stock_lock``.

        Returns the verified image that was just stored, or ``None`` when this
        version was already cached and ``force`` is off (nothing was downloaded).
        """
        session = async_get_clientsession(self.hass)
        found = known or await async_query_latest_official(session, params, UPDATE_URL, skip_normal=skip_normal)
        if found is None:
            if not self._no_offer_logged:  # once, not on every poll
                self._no_offer_logged = True
                _LOGGER.info("the update service offers no image, not even for the baseline version")
            raise FirmwareError("the update service offers no image")
        self._no_offer_logged = False
        offer, query_params = found
        if not force and self.stock is not None and self.stock.version == offer.version:
            return None  # this version is already cached
        image = await async_download(session, query_params, offer, UPDATE_URL)  # verified inside
        self.stock = await self.hass.async_add_executor_job(
            write_stock_image, self.hass, self.config_entry.entry_id, image, offer.version
        )
        _LOGGER.debug("cached official firmware %s (%d bytes)", offer.version, len(image))
        self.async_update_listeners()
        return image

    # ----------------------------------------------------------- flashing

    async def async_flash(self, source: str) -> None:
        """Flash the image of ``source`` (official / restore / file) to the camera.

        Refused unless flashing is armed; the arming is cleared afterwards, whatever
        the outcome. Raises ``HomeAssistantError`` with a translated message.
        """
        if not self.armed:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_not_armed")
        if self._lock.locked():
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_busy")
        async with self._lock:
            self.flashing = True
            self.async_update_listeners()
            try:
                image = await self._async_load_image(source)
                await self._async_serve_and_trigger(image)
                self._schedule_refresh()
            finally:
                self.armed = False  # one confirmation per flash
                self.flashing = False
                self.async_update_listeners()

    def start_flash(self, source: str) -> None:
        """Confirm and start a flash in the background; progress and result go to the log.

        The caller (the options dialog) has the user's confirmation. Raises ``HomeAssistantError``
        (``firmware_busy``) when a flash is already running or about to start; every other failure
        (image missing, bad checksum, camera not fetching) is logged by the background task.
        """
        if self.flashing or self._lock.locked() or self._start_task is not None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_busy")
        self.armed = True  # the confirmation of this one attempt (async_flash clears it)
        self._start_task = self.config_entry.async_create_background_task(
            self.hass, self._async_run_flash(source), f"{DOMAIN} firmware flash"
        )

    async def _async_run_flash(self, source: str) -> None:
        """Run the flash of :meth:`start_flash`, logging what happens."""
        _LOGGER.warning("firmware flash started for %s (source: %s)", self.config_entry.title, source)
        try:
            await self.async_flash(source)
        except HomeAssistantError as err:
            _LOGGER.error("firmware flash of %s failed: %s", self.config_entry.title, err)
            self._notify(str(err))  # the same explanation, where the user sees it without digging in the log
        else:
            _LOGGER.warning(
                "firmware flash of %s: the camera fetched the image and restarts by itself",
                self.config_entry.title,
            )
            self._notify(str(HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_flash_done")))
        finally:
            self.armed = False
            self._start_task = None

    def _notify(self, message: str) -> None:
        """Show the result of a flash as a persistent notification (one per camera, replaced by the next)."""
        persistent_notification.async_create(
            self.hass,
            message,
            title=f"iWFCam {self.config_entry.title}: firmware flash",
            notification_id=f"{DOMAIN}_firmware_flash_{self.config_entry.entry_id}",
        )

    async def _async_load_image(self, source: str) -> bytes:
        """Return the verified image of ``source``; every failure is a ``HomeAssistantError``."""
        try:
            if source == SOURCE_OFFICIAL:
                return await self._async_official_image()
            if source == SOURCE_RESTORE:
                return await self._async_read_verified(self.restore_path(), "firmware_no_restore")
            if source == SOURCE_FILE:
                return await self._async_read_verified(self._configured_file(), "firmware_no_file")
        except FirmwareError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="firmware_failed",
            translation_placeholders={"error": f"unknown source {source}"},
        )

    async def _async_official_image(self) -> bytes:
        """Return the cached latest official image, fetching it first when nothing is cached.

        This is what the ``official`` source flashes: exactly the image the
        "Saved firmware image" sensor reports. It does not depend on a pending
        update offer, so it also works when the camera already runs the latest
        version. Runs under ``_stock_lock`` so it cannot race the background
        auto-cache or the download button; a concurrent download finishes first
        and its result is then simply read back. The image is verified
        (``verify_rbl``) before it is returned and also kept as the restore image.
        Raises ``FirmwareError`` when there is no cache and the image cannot be
        obtained (model unknown, vendor unreachable, failed verification).
        """
        async with self._stock_lock:
            image = await self.hass.async_add_executor_job(self._read_cached_stock)
            if image is None:
                model = self._model()
                if not model:
                    raise FirmwareError("the camera model is not known yet")
                image = await self._async_store_stock_locked(parse_model(model), None, force=True)
            verify_rbl(image)  # never flash anything unchecked, even a cached file
        await self.hass.async_add_executor_job(_write_atomic, self.restore_path(), image)
        return image

    def _read_cached_stock(self) -> bytes | None:
        """Bytes of the cached stock image, or ``None`` when absent or damaged (blocking, run in an executor).

        Also refreshes ``self.stock`` from disk so it always describes the bytes returned.
        """
        stock = read_stock_image(self.hass, self.config_entry.entry_id)
        if stock is None:
            return None
        try:
            image = stock.path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(image).hexdigest() != stock.sha256:  # changed between the check and the read
            return None
        self.stock = stock
        return image

    def _configured_file(self) -> Path:
        """The local image of the options; it must be set and inside HA's allowed paths."""
        configured = str(self.config_entry.options.get(CONF_FIRMWARE_FILE) or "").strip()
        if not configured:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_no_file")
        if not is_allowed_firmware_path(self.hass, configured):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_path_not_allowed",
                translation_placeholders={"path": configured},
            )
        return Path(configured)

    async def _async_read_verified(self, path: Path, missing_key: str) -> bytes:
        """Read an image file and run the camera's checks on it."""
        try:
            image = await self.hass.async_add_executor_job(path.read_bytes)
        except OSError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=missing_key) from err
        verify_rbl(image)
        return image

    async def _async_serve_and_trigger(self, image: bytes) -> None:
        """Serve ``image`` on the LAN, send the OTA trigger and wait until the camera fetched it."""
        host = await resolve_host(self.client.host)
        bind_ip = local_ip_for(host)
        if bind_ip is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_no_route")
        fetched = asyncio.Event()

        async def serve(_: web.Request) -> web.Response:
            """Answer the camera's GET with the image and note that it was fetched."""
            fetched.set()
            return web.Response(body=image, content_type="application/octet-stream")

        app = web.Application()
        app.router.add_get(_SERVE_PATH, serve)
        runner = web.AppRunner(app, shutdown_timeout=OTA_GRACE_SECONDS)
        await runner.setup()
        try:
            site = web.TCPSite(runner, bind_ip, 0)
            await site.start()
            port = runner.addresses[0][1]  # ephemeral port chosen by the OS
            url = f"http://{bind_ip}:{port}{_SERVE_PATH}"
            try:
                await self.client.async_trigger_ota(url)
            except (SettingNotAcknowledged, LoginError, OSError, TimeoutError, FirmwareError) as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="firmware_failed",
                    translation_placeholders={"error": str(err) or type(err).__name__},
                ) from err
            try:
                await asyncio.wait_for(fetched.wait(), OTA_SERVE_SECONDS)
            except TimeoutError as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_not_fetched") from err
            await asyncio.sleep(OTA_GRACE_SECONDS)  # let the transfer finish before the server stops
        finally:
            await runner.cleanup()

    def _schedule_refresh(self) -> None:
        """After the flash the camera reboots: re-read its model string and the versions later."""

        async def refresh(_) -> None:
            self._main.details = None  # makes the next poll query the device info again
            await self._main.async_request_refresh()
            await self.async_request_refresh()

        self.config_entry.async_on_unload(async_call_later(self.hass, POST_FLASH_REFRESH_DELAY, refresh))


def _write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a temporary file and a rename (mode 0600).

    A half written image never appears under the final name.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def is_allowed_firmware_path(hass: HomeAssistant, path: str | os.PathLike[str]) -> bool:
    """Whether a user-given firmware file path may be read.

    Home Assistant's own allow-list (``is_allowed_path``) does not include the
    integration's private ``iwfcam_firmware`` folder, so that folder is added
    here. Both sides are resolved with ``os.path.realpath`` (``..`` and symlinks)
    and compared with ``commonpath``, so traversal out of the folder is rejected.
    Firmware is deliberately NOT kept in ``/config/www`` (served over HTTP).
    """
    if hass.config.is_allowed_path(str(path)):
        return True
    try:
        base = os.path.realpath(hass.config.path(FIRMWARE_DIR))
        target = os.path.realpath(str(path))
        return os.path.commonpath([base, target]) == base
    except ValueError:  # empty path or mixed drives
        return False


def custom_image_path(hass: HomeAssistant, entry_id: str) -> Path:
    """Where the image uploaded for an entry is kept (below the config directory, never in the repository)."""
    return Path(hass.config.path(FIRMWARE_DIR, f"custom_{entry_id}.bin"))


def store_uploaded_image(hass: HomeAssistant, entry_id: str, file_id: str) -> Path:
    """Verify an image uploaded through the UI and keep it as the entry's custom image.

    Blocking: run in an executor. ``process_uploaded_file`` hands out a temporary
    file that is deleted when its context ends, so the bytes are read inside the
    context, verified with the camera's own checks and only then written
    atomically to :func:`custom_image_path`. Nothing is stored for an invalid image.

    Raises ``ValueError`` when the upload id is unknown or the file cannot be read
    and ``FirmwareError`` when the image fails verification.
    """
    try:
        with process_uploaded_file(hass, file_id) as temp:
            image = temp.read_bytes()
    except OSError as err:
        raise ValueError("uploaded file cannot be read") from err
    verify_rbl(image)  # raises FirmwareError before anything is written
    target = custom_image_path(hass, entry_id)
    _write_atomic(target, image)
    return target


def stock_image_path(hass: HomeAssistant, entry_id: str) -> Path:
    """Where the cached latest official image of an entry is kept."""
    return Path(hass.config.path(FIRMWARE_DIR, f"stock_{entry_id}.bin"))


def _stock_meta_path(hass: HomeAssistant, entry_id: str) -> Path:
    """The small JSON file next to the stock image that remembers which version it is."""
    return Path(hass.config.path(FIRMWARE_DIR, f"stock_{entry_id}.json"))


def write_stock_image(hass: HomeAssistant, entry_id: str, image: bytes, version: str) -> StockImage:
    """Store a verified stock image and its version note atomically (blocking, run in an executor).

    The image is written first and the note second: a crash in between leaves an
    image without a matching note, which :func:`read_stock_image` ignores.
    """
    path = stock_image_path(hass, entry_id)
    digest = hashlib.sha256(image).hexdigest()
    meta = {"version": version, "size": len(image), "sha256": digest}
    _write_atomic(path, image)
    _write_atomic(_stock_meta_path(hass, entry_id), json.dumps(meta).encode())
    return StockImage(version=version, path=path, size=len(image), sha256=digest)


def read_stock_image(hass: HomeAssistant, entry_id: str) -> StockImage | None:
    """Read back the cached stock image (blocking, run in an executor).

    ``None`` when there is no image, no readable version note, or the file does
    not match the note (size or SHA-256), e.g. after a manual edit.
    """
    path = stock_image_path(hass, entry_id)
    try:
        meta = json.loads(_stock_meta_path(hass, entry_id).read_text())
        image = path.read_bytes()
        version, size, digest = str(meta["version"]), int(meta["size"]), str(meta["sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if len(image) != size or hashlib.sha256(image).hexdigest() != digest:
        return None
    return StockImage(version=version, path=path, size=size, sha256=digest)


def remove_restore_image(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the saved restore, stock and uploaded custom images of a removed camera entry.

    Blocking, run in an executor.
    """
    for stock_file in (stock_image_path(hass, entry_id), _stock_meta_path(hass, entry_id)):
        with contextlib.suppress(OSError):
            stock_file.unlink()
    with contextlib.suppress(OSError):
        Path(hass.config.path(FIRMWARE_DIR, f"restore_{entry_id}.bin")).unlink()
    with contextlib.suppress(OSError):
        custom_image_path(hass, entry_id).unlink()
