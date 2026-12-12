"""Tests of the playback manager (ffmpeg and the playback session are mocked / faked, no real ffmpeg needed)."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.iwfcam import playback as playback_mod
from custom_components.iwfcam.playback import playback_ffmpeg_args
from custom_components.iwfcam.protocol import client as client_mod

from .fakecam import SAMPLE_FILES
from .playback_fakes import FfmpegMock
from .test_media_source import _camera, clean_cache  # noqa: F401  (the cache cleanup fixture)

NAME = SAMPLE_FILES[0][0]
OTHER = SAMPLE_FILES[1][0]


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "PLAY_FIRST_FRAME_WAIT", 0.2)
    monkeypatch.setattr(client_mod, "SD_READ_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)


async def _stops(fake, count: int) -> None:
    """Wait until the camera received ``count`` stop ops."""
    for _ in range(150):
        if fake.play_stops >= count:
            return
        await asyncio.sleep(0.02)


async def _error(coro) -> str:
    """The translation key of the ``HomeAssistantError`` the coroutine raises."""
    with pytest.raises(HomeAssistantError) as err:
        await coro
    return err.value.translation_key


async def test_a_playback_delivers_mp4_bytes_and_stops_cleanly(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=5) as (fake, entry):
        manager = entry.runtime_data.playback
        stream = await manager.async_start(NAME)
        assert manager.current is stream and manager.playback_supported is True
        data = [chunk async for chunk in stream.chunks()]  # the 5 pictures, then the recording is over
        assert data and set(data) == {b"MP4-FRAGMENT"}
        await manager.async_stop_if_current(stream)
        await _stops(fake, 2)
        proc = ffmpeg_proc.procs[0]
        assert len(proc.written) == 5 and proc.stdin_closed
        assert fake.play_stops == 2 and manager.current is None and not entry.runtime_data.client.transfer_active


async def test_ffmpeg_command_is_the_playback_command(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=2) as (_fake, entry):
        stream = await entry.runtime_data.playback.async_start(NAME)
        assert ffmpeg_proc.commands[0] == playback_ffmpeg_args("/usr/bin/ffmpeg-mock")
        await entry.runtime_data.playback.async_stop_if_current(stream)


def test_ffmpeg_arguments() -> None:
    args = playback_ffmpeg_args("ffmpeg")
    joined = " ".join(args)
    assert args[0] == "ffmpeg" and "-nostdin" in args and "pipe:0" in args and args[-1] == "pipe:1"
    assert "-use_wallclock_as_timestamps 1" in joined and "-f image2pipe -c:v mjpeg" in joined
    assert "fps=15" in joined and "format=yuv420p" in joined and "-c:v libx264" in joined
    assert "-preset ultrafast" in joined and "-tune zerolatency" in joined and "-an" in args
    assert "frag_keyframe+empty_moov+default_base_moof" in joined


async def test_missing_ffmpeg_is_a_translated_error(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    ffmpeg_proc.available = False
    async with _camera(hass, sd_play_frames=2) as (fake, entry):
        assert await _error(entry.runtime_data.playback.async_start(NAME)) == "sd_playback_ffmpeg_missing"
        assert fake.play_requests == []  # the camera was not even asked


async def test_a_camera_without_a_playback_stream_is_remembered(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=0) as (_fake, entry):
        manager = entry.runtime_data.playback
        assert await _error(manager.async_start(NAME)) == "sd_playback_unavailable"
        assert manager.playback_supported is False and manager.current is None
        assert ffmpeg_proc.procs == []  # ffmpeg is only started once pictures arrive


async def test_ffmpeg_that_ends_at_once_is_a_playback_failure(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    ffmpeg_proc.dies_at_start = True
    async with _camera(hass, sd_play_frames=5, sd_play_endless=True) as (fake, entry):
        manager = entry.runtime_data.playback
        stream = await manager.async_start(NAME)
        with pytest.raises(HomeAssistantError) as err:
            [c async for c in stream.chunks()]
        assert err.value.translation_key == "sd_playback_failed"
        assert "Invalid data" in err.value.translation_placeholders["error"]
        await manager.async_stop_if_current(stream)
        await _stops(fake, 2)
        assert fake.play_stops == 2


async def test_no_first_output_in_time_fails_and_stops(
    hass: HomeAssistant, ffmpeg_proc: FfmpegMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(playback_mod, "FIRST_OUTPUT_TIMEOUT", 0.3)
    ffmpeg_proc.silent = True
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        manager = entry.runtime_data.playback
        stream = await manager.async_start(NAME)
        with pytest.raises(HomeAssistantError) as err:
            [c async for c in stream.chunks()]
        assert err.value.translation_key == "sd_playback_failed"
        await manager.async_stop_if_current(stream)
        await _stops(fake, 2)
        assert ffmpeg_proc.procs[0].killed and fake.play_stops == 2


async def test_the_newest_request_takes_over(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        manager = entry.runtime_data.playback
        first = await manager.async_start(NAME)
        second = await manager.async_start(OTHER)
        assert manager.current is second and first is not second
        assert ffmpeg_proc.procs[0].killed and not ffmpeg_proc.procs[1].killed
        assert fake.play_stops >= 1  # the first playback was stopped on the camera before the second began
        assert [r[2] for r in fake.play_requests if r[0] == 3] == [NAME, OTHER]
        await manager.async_stop()
        await manager.async_stop()  # idempotent
        await _stops(fake, 4)
        assert ffmpeg_proc.procs[1].killed and manager.current is None and fake.play_stops == 4


async def test_two_requests_at_once_leave_one_playback(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (_fake, entry):
        manager = entry.runtime_data.playback
        streams = await asyncio.gather(manager.async_start(NAME), manager.async_start(NAME))
        assert manager.current in streams
        assert sum(not p.killed for p in ffmpeg_proc.procs) == 1  # exactly one ffmpeg is left running
        await manager.async_stop()


async def test_unload_stops_the_playback(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        manager = entry.runtime_data.playback
        await manager.async_start(NAME)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert ffmpeg_proc.procs[0].killed and fake.play_stops >= 1 and manager.current is None


async def test_home_assistant_stop_stops_the_playback(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        await entry.runtime_data.playback.async_start(NAME)
        hass.bus.async_fire("homeassistant_stop")
        await hass.async_block_till_done()
        await _stops(fake, 2)
        assert ffmpeg_proc.procs[0].killed and fake.play_stops == 2


async def test_the_duration_caps_a_playback(
    hass: HomeAssistant, ffmpeg_proc: FfmpegMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(playback_mod, "EXTRA_SECONDS", -179.6)  # the recording lasts 180 s: 0.4 s here
    async with _camera(hass, sd_play_endless=True, sd_play_frames=1) as (fake, entry):
        manager = entry.runtime_data.playback
        stream = await manager.async_start(NAME)
        data = [c async for c in stream.chunks()]  # ends by itself although the camera never stops
        assert data and ffmpeg_proc.procs[0].stdin_closed
        await _stops(fake, 2)
        assert fake.play_stops == 2 and manager.current is None


async def test_unknown_recordings_and_busy_camera_are_refused(hass: HomeAssistant, ffmpeg_proc: FfmpegMock) -> None:
    async with _camera(hass, sd_play_frames=2) as (fake, entry):
        manager = entry.runtime_data.playback
        assert await _error(manager.async_start("2000-01-01_00-00-00.avi")) == "sd_recording_unknown"
        assert await _error(manager.async_start("../x.avi")) == "sd_recording_unknown"
        async with entry.runtime_data.client._transfer_lock:  # a download is running
            assert await _error(manager.async_start(NAME)) == "sd_download_busy"
        async with entry.runtime_data.recordings.format_guard.lock:  # a format is running
            assert await _error(manager.async_start(NAME)) == "sd_busy"
        assert fake.play_requests == [] and ffmpeg_proc.procs == []
