"""Firmware update / restore: pure helpers, vendor query client and the Home Assistant entities.

Nothing here contacts a real camera or the real vendor server: the camera is the
in-process ``FakeCam`` and the update service is a mock aiohttp server on
127.0.0.1. The "firmware" is a tiny synthetic image with valid RBL CRC fields.
"""

from __future__ import annotations

import asyncio
import binascii
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from homeassistant.components.file_upload import _DATA as FILE_UPLOAD_DATA
from homeassistant.components.file_upload import FileUploadData
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iwfcam.const import CONF_FIRMWARE_FILE, CONF_FIRMWARE_UPLOAD, CONF_UID, DOMAIN, FIRMWARE_DIR
from custom_components.iwfcam.firmware import is_allowed_firmware_path
from custom_components.iwfcam.protocol import IWFCamClient
from custom_components.iwfcam.protocol.firmware import (
    FirmwareError,
    UpdateParams,
    async_download,
    async_query_latest,
    build_ota_trigger_payload,
    format_version,
    installed_version,
    is_custom_model,
    parse_model,
    parse_version,
    verify_rbl,
)
from custom_components.iwfcam.protocol.info import async_query_device_info

from .fakecam import FakeCam, FakeCamConfig

UID = "BH1-FAKE-0001"
UPLOAD_ID = "0b6f2c3e-8c1d-4f57-9a55-2f1d0c7e9a11"  # the file selector only accepts UUIDs
UNKNOWN_UPLOAD_ID = "1c6f2c3e-8c1d-4f57-9a55-2f1d0c7e9a22"
PREFIX = "iwfcam_bh1_fake_0001"
# Since 0.21.0 the firmware infos live on the camera device itself (no sub-device, no via_device).
FW_PREFIX = PREFIX
CUSTOM = f"binary_sensor.{FW_PREFIX}_custom_firmware"


def make_image(body: bytes = b"synthetic firmware body" * 20, *, bad_body_crc: bool = False) -> bytes:
    """A synthetic RBL image: 96 byte header with valid CRC fields followed by ``body``."""
    header = bytearray(96)
    header[0:4] = b"RBL\x00"
    struct.pack_into("<I", header, 76, binascii.crc32(body) ^ (1 if bad_body_crc else 0))
    struct.pack_into("<I", header, 88, len(body))
    struct.pack_into("<I", header, 92, binascii.crc32(bytes(header[:92])))
    return bytes(header) + body


# ------------------------------------------------------------------ pure helpers


def test_version_packing() -> None:
    assert parse_version("1.5.12") == 0x01050C00 == 17107968
    assert parse_version("1.5.12.2") == 0x01050C02
    assert parse_version("1.5") == 0x01050000
    assert format_version(0x01050C00) == "1.5.12"
    assert format_version(0x01050C02) == "1.5.12.2"
    with pytest.raises(FirmwareError):
        parse_version("x.y")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("1.5.12 A BH&C", UpdateParams(99, "bk30w_unk_BH", 17107968)),
        ("1.5.12 B BH&C,", UpdateParams(99, "bk30w_unk_BH", 17107968)),  # custom token: same family
        ("1.5.12 A B9XY", UpdateParams(101, "ipc_bk30w_b9", 17107968)),
        ("1.5.12", UpdateParams(100, "ipc_bk30w_comm", 17107968)),
    ],
)
def test_parse_model(model: str, expected: UpdateParams) -> None:
    assert parse_model(model) == expected


def test_installed_version_ignores_the_tail() -> None:
    assert installed_version("1.5.12 B BH&C,") == "1.5.12"


@pytest.mark.parametrize(
    ("model", "custom"),
    [
        ("1.5.12 A BH&C", False),
        ("1.5.12 B BH&C", True),
        ("1.5.12 Z BH&C,", True),  # no letter is hardcoded as "ours": anything but A counts
        ("1.5.12", None),  # no middle token: unknown
        ("1.5.12 BH&C", None),
    ],
)
def test_custom_firmware_flag(model: str, custom: bool | None) -> None:
    assert is_custom_model(model) is custom


def test_verify_rbl() -> None:
    verify_rbl(make_image())
    with pytest.raises(FirmwareError, match="body CRC"):
        verify_rbl(make_image(bad_body_crc=True))
    with pytest.raises(FirmwareError, match="shorter"):
        verify_rbl(b"RBL")
    with pytest.raises(FirmwareError, match="length"):
        verify_rbl(make_image() + b"x")  # trailing byte: length field no longer matches


def test_ota_trigger_payload() -> None:
    payload = build_ota_trigger_payload("http://192.0.2.1:8000/firmware.bin")
    assert len(payload) == 0xCC
    assert payload[:4] == b"\x01\x00\x00\x00"  # start opcode + 3 reserved bytes
    assert payload[4:].startswith(b"http://192.0.2.1:8000/firmware.bin\x00")  # URL at offset 4
    assert payload[4:].rstrip(b"\x00") == b"http://192.0.2.1:8000/firmware.bin"
    assert build_ota_trigger_payload("h" * 151)[4:155] == b"h" * 151  # longest URL that fits
    with pytest.raises(FirmwareError, match="too long"):
        build_ota_trigger_payload("http://" + "a" * 200)


# ------------------------------------------------------------------ mock update service


@dataclass
class Vendor:
    """Mock vendor update service: answers the query and serves one image."""

    image: bytes
    offer: dict | None = field(
        default_factory=lambda: {
            "Id": 7,
            "UpkVerCode": 0x01050E00,
            "FileOriginName": "stock.bin",
            "UpkMemo": "Bug fixes",
            "ReleaseTime": "2026-01-01",
        }
    )
    latest: dict | None = None  # CurrVer-aware mode: offered only to a non-zero CurrVer below its UpkVerCode
    status: int = 200  # HTTP status of the query (500 = service down)
    downloads: int = 0  # number of image downloads served
    gate: asyncio.Event | None = None  # when set, a download waits until the event is set
    queries: list[dict] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    url: str = ""

    async def query(self, request: web.Request) -> web.Response:
        self.queries.append(dict(request.query))
        self.hosts.append(request.headers["Host"])
        if self.status != 200:
            return web.Response(status=self.status)
        if self.latest is not None:
            curr = int(request.query["CurrVer"])
            if curr == 0 or curr >= self.latest["UpkVerCode"]:
                return web.json_response({"statusCode": 204})
            return web.json_response({"statusCode": 200, "data": self.latest})
        if self.offer is None:
            return web.json_response({"statusCode": 204})
        return web.json_response({"statusCode": 200, "data": self.offer})

    async def download(self, request: web.Request) -> web.Response:
        self.downloads += 1
        if self.gate is not None:
            await self.gate.wait()
        return web.Response(body=self.image)


@asynccontextmanager
async def vendor_server(vendor: Vendor) -> AsyncIterator[Vendor]:
    """Run ``vendor`` on an ephemeral 127.0.0.1 port; ``vendor.url`` is its base URL."""
    app = web.Application()
    app.router.add_get("/upk/queryUpgrade", vendor.query)
    app.router.add_get("/upk/download", vendor.download)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    vendor.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    try:
        yield vendor
    finally:
        await runner.cleanup()


async def test_vendor_client_query_and_download() -> None:
    image = make_image()
    async with vendor_server(Vendor(image)) as vendor, aiohttp.ClientSession() as session:
        params = parse_model("1.5.12 A BH&C")
        offer = await async_query_latest(session, params, vendor.url)
        assert offer is not None and offer.version == "1.5.14" and offer.memo == "Bug fixes"
        # The model tag is cut at '&'; the Host header is the host without the port.
        assert vendor.queries[0] == {
            "UPKType": "99",
            "UPKTypeString": "bk30w_unk_BH",
            "CurrVer": "17107968",
            "lng": "en",
        }
        assert vendor.hosts == ["127.0.0.1"]
        assert await async_download(session, params, offer, vendor.url) == image

        vendor.offer = None  # 204: nothing newer
        assert await async_query_latest(session, params, vendor.url) is None
        vendor.status = 500
        with pytest.raises(FirmwareError):
            await async_query_latest(session, params, vendor.url)


async def test_vendor_client_rejects_a_corrupt_download() -> None:
    vendor = Vendor(make_image(bad_body_crc=True))
    async with vendor_server(vendor), aiohttp.ClientSession() as session:
        params = parse_model("1.5.12 A BH&C")
        offer = await async_query_latest(session, params, vendor.url)
        assert offer is not None
        with pytest.raises(FirmwareError, match="CRC"):
            await async_download(session, params, offer, vendor.url)


# ------------------------------------------------------------------ Home Assistant entities


@asynccontextmanager
async def firmware_setup(
    hass: HomeAssistant,
    tmp_path: Path,
    vendor: Vendor,
    *,
    model: bytes = b"1.5.12 A BH&C,",
    options: dict | None = None,
    wait_background: bool = True,
) -> AsyncIterator[tuple[FakeCam, MockConfigEntry]]:
    """Set up the integration against a FakeCam and the mock vendor; yields (camera, entry)."""
    fake = FakeCam(FakeCamConfig(model=model))
    await fake.start()
    hass.config.config_dir = str(tmp_path)  # restore images go below the test's temp dir
    hass.config.allowlist_external_dirs.add(str(tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"iWFCam {UID}",
        unique_id=UID,
        data={CONF_HOST: "127.0.0.1", CONF_PASSWORD: "secret", CONF_UID: UID},
        options=options or {},
    )
    entry.add_to_hass(hass)
    client_cls = partial(IWFCamClient, search_port=fake.search_port, broadcast="127.0.0.1")
    info_fn = partial(async_query_device_info, port=fake.info_port)
    async with vendor_server(vendor):
        try:
            with (
                patch("custom_components.iwfcam.IWFCamClient", client_cls),
                patch("custom_components.iwfcam.coordinator.async_query_device_info", info_fn),
                patch("custom_components.iwfcam.async_query_device_info", info_fn),
                patch("custom_components.iwfcam.firmware.UPDATE_URL", vendor.url),
                patch("custom_components.iwfcam.firmware.OTA_SERVE_SECONDS", 3.0),
                patch("custom_components.iwfcam.firmware.OTA_GRACE_SECONDS", 0.05),
            ):
                assert await hass.config_entries.async_setup(entry.entry_id)
                # The stock image is cached by a background task: wait for it unless the test wants it stalled.
                await hass.async_block_till_done(wait_background_tasks=wait_background)
                yield fake, entry
        finally:
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
            await fake.stop()


async def camera_fetch(fake: FakeCam, got: list[bytes]) -> None:
    """Play the camera's side of an OTA: wait for the trigger, then download the announced URL."""
    for _ in range(300):
        if fake.ota_urls:
            async with aiohttp.ClientSession() as session, session.get(fake.ota_urls[0]) as resp:
                got.append(await resp.read())
            return
        await asyncio.sleep(0.02)


async def open_step(hass: HomeAssistant, entry: MockConfigEntry, *steps: str) -> dict:
    """Open the options flow and walk through the menu entries ``steps`` (e.g. "firmware", "firmware_flash")."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for step in steps:
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
    return result


async def submit_flash(hass: HomeAssistant, entry: MockConfigEntry, source: str, confirm: bool = True) -> dict:
    """Fill in and submit the "Flash firmware" form of the options dialog."""
    form = await open_step(hass, entry, "firmware", "firmware_flash")
    assert form["step_id"] == "firmware_flash"
    return await hass.config_entries.options.async_configure(form["flow_id"], {"source": source, "confirm": confirm})


async def flash_source(hass: HomeAssistant, fake: FakeCam, entry: MockConfigEntry, source: str) -> bytes | None:
    """Confirm a flash of ``source`` in the options dialog while the fake camera fetches the image.

    Returns what the camera downloaded (None when it was never told to).
    """
    fake.ota_urls.clear()
    got: list[bytes] = []
    fetcher = asyncio.create_task(camera_fetch(fake, got))
    try:
        result = await submit_flash(hass, entry, source)
        assert result["type"] == "abort" and result["reason"] == "firmware_flash_started"
        await hass.async_block_till_done(wait_background_tasks=True)  # the flash runs in the background
    finally:
        fetcher.cancel()
        await asyncio.gather(fetcher, return_exceptions=True)
    return got[0] if got else None


async def test_firmware_infos_are_normal_entities(hass: HomeAssistant, tmp_path: Path) -> None:
    """Installed / latest / model / variant, the saved image and the custom firmware flag are visible
    entities (not diagnostic); the update entity and every flash entity are gone."""
    from homeassistant.helpers import entity_registry as er

    names = ("firmware_version", "latest_official_firmware_version", "firmware_model", "firmware_variant")
    async with firmware_setup(hass, tmp_path, Vendor(make_image())):
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_version").state == "1.5.12"
        assert hass.states.get(f"sensor.{FW_PREFIX}_latest_official_firmware_version").state == "1.5.14"
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_model").state == "1.5.12 A BH&C"
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_variant").state == "stock"
        ent_reg = er.async_get(hass)
        infos = [f"sensor.{FW_PREFIX}_{n}" for n in names] + [f"sensor.{FW_PREFIX}_saved_firmware_image", CUSTOM]
        for entity_id in infos:
            assert ent_reg.async_get(entity_id).entity_category is None, entity_id  # shown on the device page
        mine = [e for e in ent_reg.entities.values() if e.platform == DOMAIN]
        assert not [e for e in mine if e.domain == "update"]
        for key in ("firmware_source", "flash_firmware", "download_firmware", "firmware_flash_armed"):
            assert not [e for e in mine if e.unique_id.endswith(key)], key
        assert not hass.states.async_entity_ids("update")


async def test_up_to_date_and_service_down_show_in_the_sensors(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image(), offer=None)):
        assert hass.states.get(f"sensor.{FW_PREFIX}_latest_official_firmware_version").state == "1.5.12"
    async with firmware_setup(hass, tmp_path, Vendor(make_image(), status=500)):
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_version").state == "1.5.12"  # still known
        assert hass.states.get(f"sensor.{FW_PREFIX}_latest_official_firmware_version").state == "unavailable"


@pytest.mark.parametrize(("model", "expected"), [(b"1.5.12 A BH&C,", "off"), (b"1.5.12 B BH&C,", "on")])
async def test_custom_firmware_indicator(hass: HomeAssistant, tmp_path: Path, model: bytes, expected: str) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image()), model=model):
        assert hass.states.get(CUSTOM).state == expected
        assert hass.states.get(CUSTOM).attributes["model"] == model.decode().rstrip(",")


async def test_flash_needs_the_confirmation(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        result = await submit_flash(hass, entry, "official", confirm=False)
        assert result["type"] == "form" and result["errors"] == {"confirm": "firmware_confirm_required"}
        await hass.async_block_till_done(wait_background_tasks=True)
        assert fake.ota_urls == []  # nothing was sent to the camera
        assert not entry.runtime_data.firmware.flashing and not entry.runtime_data.firmware.armed
        # The confirmation is not remembered: the next attempt without it is refused again.
        again = await submit_flash(hass, entry, "official", confirm=False)
        assert again["errors"] == {"confirm": "firmware_confirm_required"}


async def test_flash_official_flashes_and_keeps_a_restore_image(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image()
    async with firmware_setup(hass, tmp_path, Vendor(image)) as (fake, entry):
        downloaded = await flash_source(hass, fake, entry, "official")
        assert downloaded == image  # the camera fetched exactly the verified official image
        assert len(fake.ota_urls) == 1 and fake.ota_urls[0].endswith("/firmware.bin")
        assert not entry.runtime_data.firmware.armed  # the confirmation is used up
        # The official download was saved as the restore image.
        assert entry.runtime_data.firmware.restore_path().read_bytes() == image
        # A second flash needs its own confirmation: the form is shown again, unconfirmed it does nothing.
        fake.ota_urls.clear()
        assert (await submit_flash(hass, entry, "official", confirm=False))["type"] == "form"
        assert fake.ota_urls == []


async def test_sources_route_correctly(hass: HomeAssistant, tmp_path: Path) -> None:
    official = make_image(b"official" * 30)
    restore = make_image(b"restore" * 30)
    own = make_image(b"own image" * 30)
    own_path = tmp_path / "custom.bin"
    own_path.write_bytes(own)
    options = {CONF_FIRMWARE_FILE: str(own_path)}
    async with firmware_setup(hass, tmp_path, Vendor(official), options=options) as (fake, entry):
        entry.runtime_data.firmware.restore_path().parent.mkdir(parents=True, exist_ok=True)
        entry.runtime_data.firmware.restore_path().write_bytes(restore)
        assert await flash_source(hass, fake, entry, "restore") == restore
        assert await flash_source(hass, fake, entry, "file") == own
        assert await flash_source(hass, fake, entry, "official") == official


async def test_missing_sources_are_form_errors_and_nothing_is_sent(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        no_restore = await submit_flash(hass, entry, "restore")  # no restore image yet
        assert no_restore["type"] == "form" and no_restore["errors"] == {"source": "firmware_no_restore"}
        no_file = await submit_flash(hass, entry, "file")  # no local image configured
        assert no_file["errors"] == {"source": "firmware_no_file"}
        assert fake.ota_urls == [] and not entry.runtime_data.firmware.armed


async def test_a_bad_image_is_refused_by_the_flash_and_nothing_is_sent(
    hass: HomeAssistant, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "bad.bin"
    bad.write_bytes(make_image(bad_body_crc=True))
    async with firmware_setup(hass, tmp_path, Vendor(make_image()), options={CONF_FIRMWARE_FILE: str(bad)}) as (
        fake,
        entry,
    ):
        result = await submit_flash(hass, entry, "file")  # the path is fine, the image is verified in the flash
        assert result["type"] == "abort" and result["reason"] == "firmware_flash_started"
        await hass.async_block_till_done(wait_background_tasks=True)
        assert "firmware flash of" in caplog.text and "failed" in caplog.text  # reported in the log
        assert fake.ota_urls == []
        assert not entry.runtime_data.firmware.armed and not entry.runtime_data.firmware.flashing


async def test_a_second_flash_while_one_runs_is_refused(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        got: list[bytes] = []
        fetcher = asyncio.create_task(camera_fetch(fake, got))
        first = await submit_flash(hass, entry, "official")
        assert first["reason"] == "firmware_flash_started"
        second = await submit_flash(hass, entry, "official")  # the first one is still serving the image
        assert second["type"] == "form" and second["errors"] == {"base": "firmware_busy"}
        await hass.async_block_till_done(wait_background_tasks=True)
        await fetcher
        assert len(fake.ota_urls) == 1


async def test_file_outside_allowed_paths_is_refused(hass: HomeAssistant, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.bin").write_bytes(make_image())
    options = {CONF_FIRMWARE_FILE: str(outside / "x.bin")}
    async with firmware_setup(hass, tmp_path, Vendor(make_image()), options=options) as (fake, entry):
        hass.config.allowlist_external_dirs.discard(str(tmp_path))  # the path is no longer allowed
        result = await submit_flash(hass, entry, "file")
        assert result["errors"] == {"source": "firmware_no_file"}
        assert fake.ota_urls == []


def _use_real_allowed_dirs(hass: HomeAssistant, tmp_path: Path) -> None:
    """Make HA's allow-list behave like production: the config directory itself is NOT allowed.

    ``firmware_setup`` adds the temp dir to ``allowlist_external_dirs`` for convenience; real HA only
    allows ``<config>/www``, ``/media`` and the user's ``allowlist_external_dirs``.
    """
    hass.config.allowlist_external_dirs.discard(str(tmp_path))
    assert not hass.config.is_allowed_path(str(tmp_path / FIRMWARE_DIR / "custom_x.bin"))


async def test_helper_follows_the_real_allowed_dirs_rule(hass: HomeAssistant, tmp_path: Path) -> None:
    """Own folder accepted although HA refuses it; traversal and foreign paths stay refused."""
    async with firmware_setup(hass, tmp_path, Vendor(make_image())):
        _use_real_allowed_dirs(hass, tmp_path)
        own = tmp_path / FIRMWARE_DIR / "custom_x.bin"
        assert is_allowed_firmware_path(hass, str(own))
        assert not is_allowed_firmware_path(hass, str(tmp_path / FIRMWARE_DIR / ".." / "secrets.yaml"))
        assert not is_allowed_firmware_path(hass, str(tmp_path / FIRMWARE_DIR / ".." / ".." / "etc" / "passwd"))
        assert not is_allowed_firmware_path(hass, str(tmp_path / (FIRMWARE_DIR + "_evil") / "x.bin"))
        assert not is_allowed_firmware_path(hass, "/nonexistent-dir/x.bin")
        assert not is_allowed_firmware_path(hass, "")
        shared = tmp_path / "shared"  # a user-allowed external dir, as in production
        shared.mkdir()
        hass.config.allowlist_external_dirs.add(str(shared))
        assert is_allowed_firmware_path(hass, str(shared / "x.bin"))  # normally allowed


async def test_symlink_out_of_own_folder_is_refused(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())):
        _use_real_allowed_dirs(hass, tmp_path)
        (tmp_path / FIRMWARE_DIR).mkdir(exist_ok=True)
        (tmp_path / "secret.bin").write_bytes(b"x")
        link = tmp_path / FIRMWARE_DIR / "link.bin"
        link.symlink_to(tmp_path / "secret.bin")
        assert not is_allowed_firmware_path(hass, str(link))


async def test_stored_path_saves_and_flashes_with_real_rule(hass: HomeAssistant, tmp_path: Path) -> None:
    """The integration's own stored path is accepted by the options flow and flashable (file source)."""
    image = make_image(b"own stored" * 30)
    stored = tmp_path / FIRMWARE_DIR / "custom_entry.bin"
    stored.parent.mkdir()
    stored.write_bytes(image)
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        _use_real_allowed_dirs(hass, tmp_path)
        result = await open_step(hass, entry, "firmware", "firmware_file")
        done = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_FIRMWARE_FILE: str(stored)})
        assert done["type"] == "create_entry"
        assert done["data"][CONF_FIRMWARE_FILE] == str(stored)
        await hass.async_block_till_done()
        assert await flash_source(hass, fake, entry, "file") == image


async def test_options_flow_firmware_path(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (_, entry):
        result = await open_step(hass, entry, "firmware", "firmware_file")
        assert result["step_id"] == "firmware_file"
        bad = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_FIRMWARE_FILE: "/nonexistent-dir/x.bin"}
        )
        assert bad["errors"] == {CONF_FIRMWARE_FILE: "firmware_path_not_allowed"}
        good = await hass.config_entries.options.async_configure(
            bad["flow_id"], {CONF_FIRMWARE_FILE: str(tmp_path / "own.bin")}
        )
        assert good["data"][CONF_FIRMWARE_FILE] == str(tmp_path / "own.bin")
        await hass.async_block_till_done()


def fake_upload(hass: HomeAssistant, tmp_path: Path, content: bytes, file_id: str = UPLOAD_ID) -> str:
    """Register an uploaded file the way the file_upload integration does and return its id.

    Mirrors Home Assistant's own file_upload data layout (temp dir / file id / name),
    without starting the HTTP view.
    """
    data = FileUploadData(tmp_path / "uploads", {file_id: "image.bin"})
    hass.data[FILE_UPLOAD_DATA] = data
    (data.temp_dir / file_id).mkdir(parents=True)
    data.file_path(file_id).write_bytes(content)
    return file_id


async def open_firmware_step(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    """Open the options flow on the step of the local firmware image."""
    return await open_step(hass, entry, "firmware", "firmware_file")


async def test_uploaded_image_is_stored_and_flashed(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image(b"uploaded body" * 30)
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        form = await open_firmware_step(hass, entry)
        file_id = fake_upload(hass, tmp_path, image)
        # Both fields given: the upload wins over the (disallowed) path.
        done = await hass.config_entries.options.async_configure(
            form["flow_id"], {CONF_FIRMWARE_UPLOAD: file_id, CONF_FIRMWARE_FILE: "/nonexistent-dir/x.bin"}
        )
        stored = tmp_path / "iwfcam_firmware" / f"custom_{entry.entry_id}.bin"
        assert done["data"][CONF_FIRMWARE_FILE] == str(stored)
        assert CONF_FIRMWARE_UPLOAD not in done["data"]
        assert stored.read_bytes() == image
        assert not (tmp_path / "uploads" / file_id).exists()  # the temp upload is gone
        await hass.async_block_till_done()
        assert await flash_source(hass, fake, entry, "file") == image


async def test_invalid_upload_is_rejected_and_not_stored(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (_, entry):
        form = await open_firmware_step(hass, entry)
        file_id = fake_upload(hass, tmp_path, make_image(bad_body_crc=True))
        bad = await hass.config_entries.options.async_configure(form["flow_id"], {CONF_FIRMWARE_UPLOAD: file_id})
        assert bad["type"] == "form"
        assert bad["errors"] == {CONF_FIRMWARE_UPLOAD: "firmware_upload_invalid"}
        assert not (tmp_path / "iwfcam_firmware" / f"custom_{entry.entry_id}.bin").exists()
        unknown = await hass.config_entries.options.async_configure(
            bad["flow_id"], {CONF_FIRMWARE_UPLOAD: UNKNOWN_UPLOAD_ID}
        )
        assert unknown["errors"] == {CONF_FIRMWARE_UPLOAD: "firmware_upload_missing"}


async def test_removing_the_entry_deletes_the_stored_images(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (_, entry):
        folder = tmp_path / "iwfcam_firmware"
        folder.mkdir(exist_ok=True)  # the stock image cache may have created it
        custom = folder / f"custom_{entry.entry_id}.bin"
        restore = folder / f"restore_{entry.entry_id}.bin"
        stock = folder / f"stock_{entry.entry_id}.bin"
        custom.write_bytes(make_image())
        restore.write_bytes(make_image())
        stock.write_bytes(make_image())
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert not custom.exists()
        assert not restore.exists()
        assert not stock.exists()


async def test_raw_command_service_refuses_the_flash_command(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "send_raw_command",
                {"config_entry_id": entry.entry_id, "command_class": 0x1A, "sub_command": 3, "payload": ""},
                blocking=True,
                return_response=True,
            )
        assert fake.ota_urls == []


async def test_firmware_entities_live_on_the_camera_device(hass: HomeAssistant, tmp_path: Path) -> None:
    """The firmware infos sit on the camera device; there is no "Firmware" sub-device and no via_device."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    sensors = [
        f"sensor.{FW_PREFIX}_{n}"
        for n in ("firmware_version", "latest_official_firmware_version", "firmware_model", "firmware_variant")
    ]
    async with firmware_setup(hass, tmp_path, Vendor(make_image())):
        dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
        camera = dev_reg.async_get_device(identifiers={(DOMAIN, UID)})
        assert camera is not None and dev_reg.async_get_device(identifiers={(DOMAIN, f"{UID}_firmware")}) is None
        assert all(d.via_device_id is None for d in dev_reg.devices.values() if d.name and d.name.startswith("iWFCam"))
        for entity_id in [CUSTOM, *sensors, f"sensor.{FW_PREFIX}_saved_firmware_image"]:
            assert ent_reg.async_get(entity_id).device_id == camera.id, entity_id


async def test_the_legacy_firmware_device_is_removed_once_empty(hass: HomeAssistant, tmp_path: Path) -> None:
    """A "<camera> Firmware" device left by earlier versions disappears; its entities moved to the camera."""
    from homeassistant.helpers import device_registry as dr

    fake = FakeCam(FakeCamConfig())
    await fake.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"iWFCam {UID}",
        unique_id=UID,
        data={CONF_HOST: "127.0.0.1", CONF_PASSWORD: "secret", CONF_UID: UID},
    )
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    legacy = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{UID}_firmware")}, name="iWFCam old Firmware"
    )
    try:
        async with vendor_server(Vendor(make_image())):
            with (
                patch(
                    "custom_components.iwfcam.IWFCamClient",
                    partial(IWFCamClient, search_port=fake.search_port, broadcast="127.0.0.1"),
                ),
                patch(
                    "custom_components.iwfcam.coordinator.async_query_device_info",
                    partial(async_query_device_info, port=fake.info_port),
                ),
                patch(
                    "custom_components.iwfcam.async_query_device_info",
                    partial(async_query_device_info, port=fake.info_port),
                ),
                patch("custom_components.iwfcam.firmware.UPDATE_URL", "http://127.0.0.1:1"),
            ):
                hass.config.config_dir = str(tmp_path)
                assert await hass.config_entries.async_setup(entry.entry_id)
                await hass.async_block_till_done()
                assert dev_reg.async_get(legacy.id) is None
                await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


# ---------------------------------------------------------- the result of a flash is shown to the user


async def test_a_camera_that_acknowledges_but_never_downloads_gets_a_clear_notification(
    hass: HomeAssistant, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        with (
            patch("custom_components.iwfcam.firmware.OTA_SERVE_SECONDS", 0.3),
            patch("custom_components.iwfcam.firmware.persistent_notification.async_create") as notify,
        ):
            result = await submit_flash(hass, entry, "official")  # the fake camera acknowledges, never fetches
            assert result["reason"] == "firmware_flash_started"
            await hass.async_block_till_done(wait_background_tasks=True)
        assert len(fake.ota_urls) == 1  # the command was sent and acknowledged
        notify.assert_called_once()
        message = notify.call_args.args[1]
        assert "SD-card" in message and "does not support firmware updates over the network" in message
        assert notify.call_args.kwargs["notification_id"].endswith(entry.entry_id)
        assert "failed" in caplog.text


async def test_another_flash_failure_names_its_own_cause(hass: HomeAssistant, tmp_path: Path) -> None:
    bad = tmp_path / "bad.bin"
    bad.write_bytes(make_image(bad_body_crc=True))
    async with firmware_setup(hass, tmp_path, Vendor(make_image()), options={CONF_FIRMWARE_FILE: str(bad)}) as (
        fake,
        entry,
    ):
        with patch("custom_components.iwfcam.firmware.persistent_notification.async_create") as notify:
            await submit_flash(hass, entry, "file")
            await hass.async_block_till_done(wait_background_tasks=True)
        notify.assert_called_once()
        message = notify.call_args.args[1]
        assert "does not support firmware updates over the network" not in message  # not the "no OTA" explanation
        assert message and fake.ota_urls == []


async def test_a_successful_flash_notifies_too(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (fake, entry):
        got: list[bytes] = []
        fetcher = asyncio.create_task(camera_fetch(fake, got))
        with patch("custom_components.iwfcam.firmware.persistent_notification.async_create") as notify:
            await submit_flash(hass, entry, "official")
            await hass.async_block_till_done(wait_background_tasks=True)
            await fetcher
        notify.assert_called_once()
        assert "restarts by itself" in notify.call_args.args[1]
