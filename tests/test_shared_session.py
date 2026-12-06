"""One camera session per camera, shared by media viewers, snapshots, status polls and controls."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.iwfcam.protocol import IWFCamClient
from custom_components.iwfcam.protocol import client as client_mod
from custom_components.iwfcam.protocol.subscription import AudioItem, VideoItem

from .fakecam import FakeCam, FakeCamConfig, build_adpcm_block


@pytest.fixture
async def cam():
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    yield fake
    await fake.stop()


def _client(fake: FakeCam, **kw) -> IWFCamClient:
    return IWFCamClient("127.0.0.1", "secret", search_port=fake.search_port, broadcast="127.0.0.1", **kw)


async def _next(sub, kind, timeout: float = 3.0):
    """Next item of the given class from a subscription."""
    async with asyncio.timeout(timeout):
        while True:
            item = await sub.get()
            if isinstance(item, kind):
                return item


async def test_everybody_shares_one_login(cam: FakeCam) -> None:
    client = _client(cam)
    sub = await client.async_subscribe_media(audio=True)
    await _next(sub, VideoItem)
    await client.async_get_frame(timeout=3)  # snapshot
    await client.async_read_status()  # status poll
    await client.async_sync_time()  # a control command
    assert cam.logins == 1
    assert client.stats.sessions == 1
    sub.close()
    await client.async_close()


async def test_subscription_delivers_video_and_adpcm_audio(cam: FakeCam) -> None:
    client = _client(cam)
    async with await client.async_subscribe_media(audio=True) as sub:
        video = await _next(sub, VideoItem)
        audio = await _next(sub, AudioItem)
        assert video.jpeg.startswith(b"\xff\xd8") and (video.width, video.height) == (640, 480)
        assert len(audio.data) == len(build_adpcm_block()) == 516
    await client.async_close()


async def test_mask_is_raised_for_audio_and_never_lowered_by_snapshots(cam: FakeCam) -> None:
    client = _client(cam)
    video_only = await client.async_subscribe_media(audio=False)
    await _next(video_only, VideoItem)
    assert cam.live_masks == [1]
    with_audio = await client.async_subscribe_media(audio=True)  # first audio viewer joins
    await _next(with_audio, AudioItem)
    assert cam.live_masks == [1, 3]
    await client.async_get_frame(timeout=3)  # a snapshot must not cut the audio off
    assert cam.live_masks == [1, 3]
    # The video-only subscriber never sees audio.
    await asyncio.sleep(0.3)
    items = []
    while video_only._video or video_only._audio:
        items.append(await video_only.get())
    assert not any(isinstance(i, AudioItem) for i in items)
    video_only.close()
    with_audio.close()
    await client.async_close()


async def test_status_poll_keeps_the_stream_running(cam: FakeCam) -> None:
    client = _client(cam)
    sub = await client.async_subscribe_media(audio=True)
    await _next(sub, VideoItem)
    await client.async_read_status()
    assert 0 not in cam.live_masks  # the poll must not switch the stream off
    assert client.connected and client.streaming
    sub.close()
    await client.async_close()


async def test_session_closes_after_the_last_viewer_left(cam: FakeCam, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "TICK", 0.05)
    client = _client(cam, idle_timeout=0.4)
    first = await client.async_subscribe_media()
    second = await client.async_subscribe_media()
    await _next(first, VideoItem)
    await asyncio.sleep(0.8)  # longer than the idle timeout, but somebody watches
    assert client.connected
    first.close()
    await asyncio.sleep(0.8)
    assert client.connected  # one viewer is left
    second.close()
    await asyncio.sleep(1.0)
    assert not client.connected
    assert cam.live_masks[-1] == 0 and cam.logins == 1


async def test_subscriber_gets_an_error_when_the_session_ends(cam: FakeCam) -> None:
    client = _client(cam)
    sub = await client.async_subscribe_media()
    await _next(sub, VideoItem)
    await client.async_close()
    with pytest.raises(ConnectionError):
        async with asyncio.timeout(3):
            while True:
                await sub.get()  # buffered items first, then the error
    assert not client.has_subscribers


async def test_subscribing_again_opens_a_new_session(cam: FakeCam) -> None:
    client = _client(cam)
    sub = await client.async_subscribe_media()
    await _next(sub, VideoItem)
    await client.async_close()
    again = await client.async_subscribe_media()
    await _next(again, VideoItem)
    assert cam.logins == 2
    again.close()
    await client.async_close()


async def test_dropped_items_are_counted(cam: FakeCam) -> None:
    client = _client(cam)
    sub = await client.async_subscribe_media(audio=False)  # nobody reads it
    await asyncio.sleep(0.6)
    assert client.stats.media_dropped > 0
    assert len(sub._video) <= 4
    sub.close()
    await client.async_close()
