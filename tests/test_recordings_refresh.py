"""The recordings list refreshes when the media browser is opened (debounced) and its interval is an option."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.iwfcam.const import CONF_RECORDINGS_INTERVAL
from custom_components.iwfcam.media_source import async_get_media_source
from custom_components.iwfcam.protocol import client as client_mod

from .test_media_source import _camera, _item, clean_cache  # noqa: F401  (the cache cleanup fixture)


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)


def _count_list_requests(fake) -> int:
    return sum(1 for cls, sub, _p in fake.sd_commands if (cls, sub) == (0x0F, 2))


async def _settle(hass: HomeAssistant) -> None:
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()


async def test_opening_the_browser_refreshes_a_stale_list_once(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        await _settle(hass)
        recordings = entry.runtime_data.recordings
        source = await async_get_media_source(hass)
        before = _count_list_requests(fake)
        recordings._last_attempt -= 60  # the last read is a minute old
        await source.async_browse_media(_item(hass, ""))
        await source.async_browse_media(_item(hass, entry.entry_id))  # a second open at once: debounced
        await _settle(hass)
        assert _count_list_requests(fake) == before + 1


async def test_a_recent_list_is_not_read_again(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        await _settle(hass)
        source = await async_get_media_source(hass)
        before = _count_list_requests(fake)
        await source.async_browse_media(_item(hass, ""))
        await _settle(hass)
        assert _count_list_requests(fake) == before  # the list is younger than 30 s


async def test_browsing_survives_a_failing_refresh(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _camera(hass) as (_fake, entry):
        await _settle(hass)
        recordings = entry.runtime_data.recordings

        async def broken() -> None:
            raise RuntimeError("camera exploded")

        monkeypatch.setattr(recordings, "async_refresh", broken)
        recordings._last_attempt -= 60
        source = await async_get_media_source(hass)
        root = await source.async_browse_media(_item(hass, ""))  # no exception
        assert root.children
        await _settle(hass)


async def test_the_interval_is_an_option(hass: HomeAssistant) -> None:
    async with _camera(hass, options={CONF_RECORDINGS_INTERVAL: 5}) as (_fake, entry):
        assert entry.runtime_data.recordings.update_interval == timedelta(minutes=5)
    async with _camera(hass) as (_fake, entry):
        assert entry.runtime_data.recordings.update_interval == timedelta(minutes=15)


async def test_the_interval_option_is_in_the_form_and_saved(hass: HomeAssistant) -> None:
    from .test_external_options import _configure, _form
    from .test_integration import _entry

    entry = _entry()
    entry.add_to_hass(hass)
    result, step = await _configure(hass, entry, _form(recordings_interval=7))
    assert CONF_RECORDINGS_INTERVAL in {str(key) for key in result["data_schema"].schema}
    if step["step_id"] == "go2rtc_line":
        await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert entry.options[CONF_RECORDINGS_INTERVAL] == 7
