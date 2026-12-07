"""Firmware management of one camera: latest official version, flashing and restoring.

:class:`IWFCamFirmwareCoordinator` polls the vendor update service (rarely, it is
a public server) and compares the answer with the version the camera reports.
It also performs the flash itself (:meth:`async_flash`), shared by the update
entity (latest official image) and the "flash selected source" button:

1. ``official`` - download the latest official image, verify it, keep a copy as
   the restore image, flash it;
2. ``restore``  - flash the restore image saved by an earlier official download;
3. ``file``     - flash the local image configured in the options.

Every image is verified with the camera's own download-time checks before it is
offered. Flashing serves the verified image over HTTP on the local network and
sends the camera the OTA trigger with that URL (the same path as the
``ota`` / ``fw`` commands of iwfcam-bridge).

WARNING: the OTA trigger is unvalidated on real hardware and can brick the
camera (recovery only over the hardware UART). Flashing is therefore armed
explicitly (a switch that falls back to off after every attempt) and always at
the user's own risk. Only the latest official firmware is available: the vendor
service has no list of older versions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web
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
    async_download,
    async_query_latest,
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
        self.source = SOURCE_OFFICIAL  # what the "flash selected source" button flashes
        self.armed = False  # flashing is refused until the user arms it explicitly
        self.flashing = False  # a flash is running
        self._lock = asyncio.Lock()

    # ----------------------------------------------------------- state

    def _model(self) -> str | None:
        """Model string of the camera: this run's device info, else the stored one."""
        if self._main.details is not None:
            return self._main.details.firmware
        return self.config_entry.data.get(CONF_FIRMWARE)

    def restore_path(self) -> Path:
        """Where the restore image of this camera is kept (never inside the repository)."""
        return Path(self.hass.config.path(FIRMWARE_DIR, f"restore_{self.config_entry.entry_id}.bin"))

    async def _async_update_data(self) -> FirmwareInfo:
        """Compare the installed version with the latest official one.

        A vendor server that cannot be reached is no error: the installed version
        stays visible and the latest version becomes unknown.
        """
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
        # No offer = nothing newer than the installed version: the camera is up to date.
        return FirmwareInfo(
            model=model,
            installed=installed,
            custom=custom,
            latest=offer.version if offer else installed,
            offer=offer,
        )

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
        """Download the latest official image, verify it and keep it as the restore image."""
        offer = self.data.offer if self.data else None
        model = self._model()
        if offer is None or not model:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_no_update")
        image = await async_download(async_get_clientsession(self.hass), parse_model(model), offer, UPDATE_URL)
        await self.hass.async_add_executor_job(_write_atomic, self.restore_path(), image)
        return image

    def _configured_file(self) -> Path:
        """The local image of the options; it must be set and inside HA's allowed paths."""
        configured = str(self.config_entry.options.get(CONF_FIRMWARE_FILE) or "").strip()
        if not configured:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_no_file")
        if not self.hass.config.is_allowed_path(configured):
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


def remove_restore_image(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the saved restore and uploaded custom images of a removed camera entry.

    Blocking, run in an executor.
    """
    with contextlib.suppress(OSError):
        Path(hass.config.path(FIRMWARE_DIR, f"restore_{entry_id}.bin")).unlink()
    with contextlib.suppress(OSError):
        custom_image_path(hass, entry_id).unlink()
