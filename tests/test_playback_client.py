"""Client tests of the playback session against the fake camera (no ffmpeg involved)."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.iwfcam.protocol import IWFCamClient, PlaybackBusyError, PlaybackNoDataError
from custom_components.iwfcam.protocol.sdcard import SdNotAllowedError

from .fakecam import FAKE_JPEG, SAMPLE_FILES, FakeCam, FakeCamConfig

NAME = SAMPLE_FILES[0][0]


@pytest.fixture
async def make_cam():
    """Factory of started fake cameras with playback; all are stopped at the end of the test."""
    cams: list[FakeCam] = []

    async def make(**cfg) -> FakeCam:
        cfg.setdefault("sd_play_frames", 6)
        fake = FakeCam(FakeCamConfig(sd_enabled=True, **cfg))
        await fake.start()
        cams.append(fake)
        return fake

    yield make
    for fake in cams:
        await fake.stop()


def _client(fake: FakeCam) -> IWFCamClient:
    return IWFCamClient("127.0.0.1", "secret", search_port=fake.search_port, broadcast="127.0.0.1")


async def _stop_seen(fake: FakeCam, count: int = 2) -> None:
    """Wait until the camera received ``count`` stop ops (they are sent 100 ms apart)."""
    for _ in range(100):
        if fake.play_stops >= count:
            return
        await asyncio.sleep(0.02)


async def test_pictures_arrive_and_the_playback_is_stopped_twice(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    async with client.async_play_sd_file(NAME, end_after=0.4) as playing:
        pictures = [jpeg async for jpeg in playing.frames()]
        assert client.playback_active and client.transfer_active
    assert pictures == [FAKE_JPEG] * 6  # the trailer of the live format is cut off
    await _stop_seen(fake)
    assert fake.play_stops == 2 and [r[0] for r in fake.play_requests] == [3, 5, 5]
    assert fake.play_requests[0][2] == NAME and fake.forbidden == []
    assert not client.playback_active and not client.transfer_active
    await client.async_close()


async def test_every_picture_is_acknowledged(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    async with client.async_play_sd_file(NAME, end_after=0.4) as playing:
        [jpeg async for jpeg in playing.frames()]
    await asyncio.sleep(0.2)
    assert len(fake.acked_ids) >= 6
    await client.async_close()


async def test_a_camera_without_playback_gives_no_data_after_one_resend(make_cam) -> None:
    fake = await make_cam(sd_play_frames=0)  # silent for op 3
    client = _client(fake)
    with pytest.raises(PlaybackNoDataError):
        async with client.async_play_sd_file(NAME, first_frame_wait=0.2):
            pass
    assert not client.playback_active and not client.transfer_active
    await client.async_close()


async def test_the_stop_is_sent_when_the_consumer_fails(make_cam) -> None:
    fake = await make_cam(sd_play_endless=True)
    client = _client(fake)
    with pytest.raises(RuntimeError):
        async with client.async_play_sd_file(NAME) as playing:
            async for _jpeg in playing.frames():
                raise RuntimeError("player went away")
    await _stop_seen(fake)
    assert fake.play_stops == 2 and not client.playback_active
    await client.async_close()


async def test_the_stop_is_sent_when_the_consumer_is_cancelled(make_cam) -> None:
    fake = await make_cam(sd_play_endless=True)
    client = _client(fake)

    async def consume() -> None:
        async with client.async_play_sd_file(NAME) as playing:
            async for _jpeg in playing.frames():
                pass

    task = asyncio.ensure_future(consume())
    for _ in range(100):
        if fake.play_frames_sent > 3:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _stop_seen(fake)
    assert fake.play_stops == 2 and not client.playback_active and not client.transfer_active
    await client.async_close()


async def test_max_seconds_ends_an_endless_playback(make_cam) -> None:
    fake = await make_cam(sd_play_endless=True)
    client = _client(fake)
    async with client.async_play_sd_file(NAME, max_seconds=0.3) as playing:
        count = len([j async for j in playing.frames()])
    assert count >= 1
    await _stop_seen(fake)
    assert fake.play_stops == 2
    await client.async_close()


async def test_playback_and_list_exclude_each_other(make_cam) -> None:
    fake = await make_cam(sd_play_endless=True)
    client = _client(fake)
    async with client.async_play_sd_file(NAME):
        with pytest.raises(PlaybackBusyError):
            async with client.async_play_sd_file(NAME):
                pass
        with pytest.raises(PlaybackBusyError):
            await client.async_list_sd_files()
        assert client.transfer_active  # the format guard sees a running transfer
    await client.async_close()


async def test_before_start_can_refuse_and_nothing_is_sent(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)

    def refuse() -> None:
        raise RuntimeError("format running")

    with pytest.raises(RuntimeError):
        async with client.async_play_sd_file(NAME, before_start=refuse):
            pass
    assert fake.play_requests == [] and not client.transfer_active


async def test_a_live_stream_is_switched_off_first(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    await client.async_get_frame()  # starts the live stream on the shared session
    assert client._session is not None and client._session.live_mask
    async with client.async_play_sd_file(NAME, end_after=0.3) as playing:
        assert client._session.live_mask == 0
        [j async for j in playing.frames()]
    await client.async_close()


async def test_an_invalid_name_is_refused_before_a_session_opens(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    with pytest.raises(SdNotAllowedError):
        async with client.async_play_sd_file("../x.avi"):
            pass
    assert not client.connected and fake.logins == 0


async def test_the_session_is_released_after_the_playback(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    async with client.async_play_sd_file(NAME, end_after=0.3) as playing:
        [j async for j in playing.frames()]
    await _stop_seen(fake)
    assert not client.connected  # the session this call opened is closed again
