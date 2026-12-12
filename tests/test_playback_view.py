"""Tests of the playback HTTP view and of the media source order stream -> cache -> download."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.media_source import Unresolvable
from homeassistant.core import HomeAssistant

from custom_components.iwfcam.const import CONF_PLAYBACK_MODE, PLAYBACK_MODE_DOWNLOAD, RECORDINGS_DIR
from custom_components.iwfcam.media_source import async_get_media_source
from custom_components.iwfcam.protocol import client as client_mod

from .fakecam import SAMPLE_FILES
from .playback_fakes import FfmpegMock
from .test_media_source import DAY, _camera, _item, clean_cache  # noqa: F401  (the cache cleanup fixture)

NAME, _START, _END, SIZE = SAMPLE_FILES[0]


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "PLAY_FIRST_FRAME_WAIT", 0.2)
    monkeypatch.setattr(client_mod, "CHUNK_WAIT", 0.1)
    monkeypatch.setattr(client_mod, "SD_READ_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)


async def _wait_stops(fake, count: int) -> None:
    for _ in range(150):
        if fake.play_stops >= count:
            return
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------------------------- the view


async def test_the_view_streams_mp4_chunked(hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=4) as (fake, entry):
        client = await hass_client()
        response = await client.get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert response.status == 200 and response.headers["Content-Type"] == "video/mp4"
        assert response.headers["Accept-Ranges"] == "none" and "Content-Length" not in response.headers
        assert (await response.read()).startswith(b"MP4-FRAGMENT")
        await _wait_stops(fake, 2)
        assert fake.play_stops == 2 and entry.runtime_data.playback.current is None


async def test_the_url_may_end_in_mp4_and_a_range_header_is_ignored(
    hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_frames=3) as (_fake, entry):
        client = await hass_client()
        url = f"/api/iwfcam/playback/{entry.entry_id}/{NAME.replace('.avi', '.mp4')}"
        response = await client.get(url, headers={"Range": "bytes=100-"})
        assert response.status == 200 and "Content-Range" not in response.headers
        assert await response.read()


async def test_the_view_needs_authentication_and_a_known_recording(
    hass: HomeAssistant, hass_client, aiohttp_client, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_frames=2) as (fake, entry):
        client = await hass_client()
        base = f"/api/iwfcam/playback/{entry.entry_id}"
        assert (await client.get(f"{base}/2000-01-01_00-00-00.avi")).status == 404
        assert (await client.get(f"/api/iwfcam/playback/nope/{NAME}")).status == 404
        assert (await client.get(f"{base}/..%2Fx.avi")).status in (400, 404)
        anonymous = await aiohttp_client(hass.http.app)
        assert (await anonymous.get(f"{base}/{NAME}")).status == 401
        assert fake.play_requests == []


async def test_a_signed_path_is_accepted(hass: HomeAssistant, aiohttp_client, ffmpeg_proc: FfmpegMock) -> None:
    from homeassistant.components.http.auth import async_sign_path

    async with _camera(hass, sd_play_frames=2) as (_fake, entry):
        signed = async_sign_path(hass, f"/api/iwfcam/playback/{entry.entry_id}/{NAME}", timedelta(seconds=60))
        anonymous = await aiohttp_client(hass.http.app)
        response = await anonymous.get(signed)
        assert response.status == 200 and await response.read()


async def test_a_camera_without_playback_is_a_real_503(
    hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_frames=0) as (_fake, entry):
        client = await hass_client()
        response = await client.get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert response.status == 503 and response.reason == "sd_playback_unavailable"
        assert "playback stream" in await response.text()  # the translated message is the body


async def test_missing_ffmpeg_is_503(hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock) -> None:
    ffmpeg_proc.available = False
    async with _camera(hass, sd_play_frames=2) as (_fake, entry):
        response = await (await hass_client()).get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert response.status == 503 and response.reason == "sd_playback_ffmpeg_missing"


async def test_ffmpeg_failing_at_start_is_503_before_any_header(
    hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock
) -> None:
    ffmpeg_proc.dies_at_start = True
    async with _camera(hass, sd_play_frames=3, sd_play_endless=True) as (fake, entry):
        response = await (await hass_client()).get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert response.status == 503 and response.reason == "sd_playback_failed"
        await _wait_stops(fake, 2)
        assert fake.play_stops == 2


async def test_a_disconnecting_player_stops_ffmpeg_and_the_camera(
    hass: HomeAssistant, hass_client, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        client = await hass_client()
        response = await client.get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert response.status == 200
        await response.content.readany()
        response.close()  # the player goes away
        await _wait_stops(fake, 2)
        assert ffmpeg_proc.procs[0].killed and fake.play_stops == 2
        assert entry.runtime_data.playback.current is None
        # The next play works at once.
        again = await client.get(f"/api/iwfcam/playback/{entry.entry_id}/{NAME}")
        assert again.status == 200
        await again.content.readany()
        again.close()
        await _wait_stops(fake, 4)


# ------------------------------------------------------------------------------- the media source


async def test_resolve_returns_the_stream_url_and_starts_nothing(
    hass: HomeAssistant, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_frames=3) as (fake, entry):
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.url == f"/api/iwfcam/playback/{entry.entry_id}/{NAME}" and play.mime_type == "video/mp4"
        assert fake.download_requests == [] and fake.play_requests == [] and ffmpeg_proc.procs == []
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        assert not folder.exists() or list(folder.glob("*")) == []  # nothing was downloaded


async def test_a_cached_mp4_plays_from_the_cache(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=3) as (fake, entry):
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        folder.mkdir(parents=True)
        (folder / NAME.replace(".avi", ".mp4")).write_bytes(b"cached mp4")
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.url == f"/api/iwfcam/recording/{entry.entry_id}/{NAME.replace('.avi', '.mp4')}"
        assert fake.play_requests == []


async def test_download_mode_uses_the_download_path(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, options={CONF_PLAYBACK_MODE: PLAYBACK_MODE_DOWNLOAD}, sd_play_frames=3) as (
        fake,
        entry,
    ):
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.url.startswith(f"/api/iwfcam/recording/{entry.entry_id}/")  # downloaded, not streamed
        assert fake.download_requests and fake.play_requests == []


async def test_a_camera_that_cannot_stream_falls_back_to_the_download(
    hass: HomeAssistant, ffmpeg_proc: FfmpegMock
) -> None:
    async with _camera(hass, sd_play_frames=3) as (fake, entry):
        entry.runtime_data.playback.playback_supported = False
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.url.startswith(f"/api/iwfcam/recording/{entry.entry_id}/") and fake.download_requests


async def test_without_ffmpeg_the_download_path_is_used(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    ffmpeg_proc.available = False
    async with _camera(hass, sd_play_frames=3) as (fake, entry):
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.url.startswith(f"/api/iwfcam/recording/{entry.entry_id}/") and fake.download_requests


async def test_an_unknown_recording_is_unresolvable(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=3) as (_fake, entry):
        source = await async_get_media_source(hass)
        with pytest.raises(Unresolvable):
            await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/2000-01-01_00-00-00.avi"))


async def test_the_playback_mode_option_is_saved(hass: HomeAssistant) -> None:
    from .test_external_options import _configure, _form
    from .test_integration import _entry

    entry = _entry()
    entry.add_to_hass(hass)
    result, step = await _configure(hass, entry, _form(playback_mode=PLAYBACK_MODE_DOWNLOAD))
    assert CONF_PLAYBACK_MODE in {str(key) for key in result["data_schema"].schema}  # the form offers it
    if step["step_id"] == "go2rtc_line":
        step = await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert entry.options[CONF_PLAYBACK_MODE] == PLAYBACK_MODE_DOWNLOAD
