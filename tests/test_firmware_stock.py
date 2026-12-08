"""Cached latest official image ("stock image"): poll caching, lowered-CurrVer query, button, cleanup.

Only the local fake camera and the mock vendor server are contacted; the images
are synthetic.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.iwfcam.protocol.firmware import BASELINE_VERSION, async_query_latest_official, parse_model

from .test_firmware import FW_PREFIX, Vendor, firmware_setup, make_image, vendor_server

SAVED = f"sensor.{FW_PREFIX}_saved_firmware_image"
BUTTON = f"button.{FW_PREFIX}_download_firmware"

# The latest official release as the mock serves it (1.5.14, same as Vendor's default offer).
LATEST = {
    "Id": 7,
    "UpkVerCode": 0x01050E00,
    "FileOriginName": "stock.bin",
    "UpkMemo": "",
    "ReleaseTime": "2026-01-01",
}
INSTALLED_UP_TO_DATE = b"1.5.14 A BH&C,"  # the camera already runs the latest version


def stock_files(tmp_path: Path) -> list[Path]:
    """Stock image files below the test's config directory."""
    return sorted((tmp_path / "iwfcam_firmware").glob("stock_*"))


async def test_poll_caches_the_stock_image_and_the_sensor_shows_it(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image()
    async with firmware_setup(hass, tmp_path, Vendor(image)) as (_, entry):
        path = tmp_path / "iwfcam_firmware" / f"stock_{entry.entry_id}.bin"
        assert path.read_bytes() == image
        assert path.stat().st_mode & 0o777 == 0o600
        state = hass.states.get(SAVED)
        assert state.state == "1.5.14"
        assert state.attributes["path"] == str(path)
        assert state.attributes["size"] == len(image)
        assert state.attributes["sha256"] == hashlib.sha256(image).hexdigest()
        # The restore image is a separate file that an auto-cache never writes.
        assert not (tmp_path / "iwfcam_firmware" / f"restore_{entry.entry_id}.bin").exists()


async def test_lowered_curr_ver_fetches_when_the_normal_query_is_204(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image()
    vendor = Vendor(image, latest=LATEST)
    async with firmware_setup(hass, tmp_path, vendor, model=INSTALLED_UP_TO_DATE):
        curr_vers = [q["CurrVer"] for q in vendor.queries]
        assert curr_vers == [str(0x01050E00), str(BASELINE_VERSION)]  # normal query (204), then the lowered one
        assert hass.states.get(SAVED).state == "1.5.14"
        assert vendor.downloads == 1


async def test_lowered_query_client_function() -> None:
    vendor = Vendor(make_image(), latest=LATEST)
    async with vendor_server(vendor), aiohttp.ClientSession() as session:
        found = await async_query_latest_official(session, parse_model("1.5.14 A BH&C"), vendor.url)
        assert found is not None
        offer, params = found
        assert offer.version == "1.5.14" and params.curr_ver == BASELINE_VERSION
        assert params.type_string == "bk30w_unk_BH"  # family still derived from the model string
        vendor.latest = None
        vendor.offer = None
        assert await async_query_latest_official(session, parse_model("1.5.14 A BH&C"), vendor.url) is None


async def test_cached_version_is_not_downloaded_again(hass: HomeAssistant, tmp_path: Path) -> None:
    vendor = Vendor(make_image(), offer=None)
    async with firmware_setup(hass, tmp_path, vendor, model=INSTALLED_UP_TO_DATE) as (_, entry):
        vendor.latest = LATEST
        assert vendor.downloads == 0  # offer was None at setup: nothing cached yet
        coordinator = entry.runtime_data.firmware
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert vendor.downloads == 1
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert vendor.downloads == 1  # same version: no second download


async def test_cache_survives_a_reload(hass: HomeAssistant, tmp_path: Path) -> None:
    vendor = Vendor(make_image())
    async with firmware_setup(hass, tmp_path, vendor) as (_, entry):
        assert vendor.downloads == 1
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        # The new coordinator reads the cache from disk instead of downloading again.
        assert vendor.downloads == 1
        assert hass.states.get(SAVED).state == "1.5.14"


async def test_button_forces_a_refresh(hass: HomeAssistant, tmp_path: Path) -> None:
    vendor = Vendor(make_image())
    async with firmware_setup(hass, tmp_path, vendor):
        assert vendor.downloads == 1
        await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
        assert vendor.downloads == 2  # downloaded again although this version is cached
        assert hass.states.get(SAVED).state == "1.5.14"


async def test_button_works_when_the_camera_is_up_to_date(hass: HomeAssistant, tmp_path: Path) -> None:
    vendor = Vendor(make_image(), offer=None)  # nothing offered at all at first
    async with firmware_setup(hass, tmp_path, vendor, model=INSTALLED_UP_TO_DATE):
        assert hass.states.get(SAVED).state == "unavailable"
        vendor.latest = LATEST
        await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
        assert hass.states.get(SAVED).state == "1.5.14"


async def test_vendor_unreachable_stores_nothing_and_keeps_the_poll(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image(), status=500)):
        assert stock_files(tmp_path) == []
        assert hass.states.get(SAVED).state == "unavailable"
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_version").state == "1.5.12"  # poll still works


async def test_button_reports_an_unreachable_vendor(hass: HomeAssistant, tmp_path: Path) -> None:
    from homeassistant.exceptions import HomeAssistantError

    async with firmware_setup(hass, tmp_path, Vendor(make_image(), status=500)):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
        assert stock_files(tmp_path) == []


async def test_bad_crc_download_stores_nothing(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image(bad_body_crc=True))):
        assert stock_files(tmp_path) == []
        assert hass.states.get(SAVED).state == "unavailable"
        assert hass.states.get(f"sensor.{FW_PREFIX}_latest_official_firmware_version").state == "1.5.14"  # poll fine


async def test_bad_refresh_keeps_the_previous_cache(hass: HomeAssistant, tmp_path: Path) -> None:
    from homeassistant.exceptions import HomeAssistantError

    good = make_image()
    vendor = Vendor(good)
    async with firmware_setup(hass, tmp_path, vendor) as (_, entry):
        vendor.image = make_image(bad_body_crc=True)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
        assert (tmp_path / "iwfcam_firmware" / f"stock_{entry.entry_id}.bin").read_bytes() == good
        assert hass.states.get(SAVED).state == "1.5.14"


async def test_removing_the_entry_deletes_the_stock_image(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())) as (_, entry):
        assert len(stock_files(tmp_path)) == 2  # image + version note
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert stock_files(tmp_path) == []


async def test_setup_does_not_wait_for_a_stalled_download(hass: HomeAssistant, tmp_path: Path) -> None:
    vendor = Vendor(make_image(), gate=asyncio.Event())  # the download hangs until the gate opens
    async with firmware_setup(hass, tmp_path, vendor, wait_background=False) as (_, entry):
        # Setup returned although the download is stalled; nothing is cached yet.
        assert entry.state.value == "loaded"
        assert hass.states.get(SAVED).state == "unavailable"
        assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_version").state == "1.5.12"
        vendor.gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(SAVED).state == "1.5.14"


async def test_disk_error_does_not_fail_the_poll_or_the_button(hass: HomeAssistant, tmp_path: Path) -> None:
    from homeassistant.exceptions import HomeAssistantError

    with patch("custom_components.iwfcam.firmware.write_stock_image", side_effect=OSError("disk full")):
        async with firmware_setup(hass, tmp_path, Vendor(make_image())):
            assert hass.states.get(SAVED).state == "unavailable"
            assert hass.states.get(f"sensor.{FW_PREFIX}_firmware_version").state == "1.5.12"
            with pytest.raises(HomeAssistantError):
                await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)


# ---------------------------------------------------------- "official" source = the cached image


async def flash_official(hass: HomeAssistant, fake, *, via_update_entity: bool = False) -> bytes | None:
    """Arm flashing, flash the ``official`` source and return what the fake camera downloaded."""
    from .test_firmware import ARM, FLASH, SOURCE, UPDATE, flash

    fake.ota_urls.clear()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": SOURCE, "option": "official"}, blocking=True
    )
    await hass.services.async_call("switch", "turn_on", {"entity_id": ARM}, blocking=True)
    if via_update_entity:
        call = hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
    else:
        call = hass.services.async_call("button", "press", {"entity_id": FLASH}, blocking=True)
    return await flash(hass, fake, call)


async def test_official_flashes_exactly_the_cached_stock_image(hass: HomeAssistant, tmp_path: Path) -> None:
    cached = make_image(b"cached stock" * 30)
    vendor = Vendor(cached)
    async with firmware_setup(hass, tmp_path, vendor) as (fake, entry):
        assert vendor.downloads == 1
        stock = tmp_path / "iwfcam_firmware" / f"stock_{entry.entry_id}.bin"
        assert stock.read_bytes() == cached
        vendor.image = make_image(b"something newer" * 30)  # the vendor now serves other bytes
        flashed = await flash_official(hass, fake)
        assert flashed == stock.read_bytes() == cached  # the saved image, not a fresh download
        assert vendor.downloads == 1  # already cached: no duplicate download


async def test_official_fetches_when_nothing_is_cached_even_at_204(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image()
    vendor = Vendor(image, offer=None)  # camera up to date and nothing offered at setup: nothing cached
    async with firmware_setup(hass, tmp_path, vendor, model=INSTALLED_UP_TO_DATE) as (fake, entry):
        assert vendor.downloads == 0 and stock_files(tmp_path) == []
        vendor.latest = LATEST  # normal query -> 204, the baseline query -> the latest image
        # (the update entity's Install is refused by Home Assistant core itself while versions are equal)
        flashed = await flash_official(hass, fake)
        assert flashed == image
        assert vendor.downloads == 1
        assert (tmp_path / "iwfcam_firmware" / f"stock_{entry.entry_id}.bin").read_bytes() == image
        assert hass.states.get(SAVED).state == "1.5.14"  # the sensor now reports the flashed image


async def test_official_with_unreachable_vendor_and_no_cache_sends_nothing(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    from homeassistant.exceptions import HomeAssistantError

    async with firmware_setup(hass, tmp_path, Vendor(make_image(), status=500)) as (fake, _):
        with pytest.raises(HomeAssistantError):
            await flash_official(hass, fake)
        assert fake.ota_urls == []  # nothing was sent to the camera
        assert stock_files(tmp_path) == []


async def test_official_uses_the_cache_while_the_vendor_is_down(hass: HomeAssistant, tmp_path: Path) -> None:
    image = make_image()
    vendor = Vendor(image)
    async with firmware_setup(hass, tmp_path, vendor) as (fake, _):
        vendor.status = 500
        assert await flash_official(hass, fake) == image


async def test_official_refuses_a_damaged_cache_it_cannot_replace(hass: HomeAssistant, tmp_path: Path) -> None:
    from homeassistant.exceptions import HomeAssistantError

    vendor = Vendor(make_image())
    async with firmware_setup(hass, tmp_path, vendor) as (fake, entry):
        stock = tmp_path / "iwfcam_firmware" / f"stock_{entry.entry_id}.bin"
        stock.write_bytes(b"corrupted")  # no longer matches the version note
        vendor.status = 500
        with pytest.raises(HomeAssistantError):
            await flash_official(hass, fake)
        assert fake.ota_urls == []
