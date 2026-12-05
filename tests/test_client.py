"""End-to-end tests of IWFCamClient against the in-process fake camera."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.iwfcam.protocol import (
    AuthError,
    CameraNotFoundError,
    IWFCamClient,
)
from custom_components.iwfcam.protocol import client as client_mod

from .fakecam import FAKE_JPEG, FakeCam, FakeCamConfig


@pytest.fixture
async def cam():
    fake = FakeCam()
    await fake.start()
    yield fake
    await fake.stop()


def _client(fake: FakeCam, password: str | None = "secret", **kw) -> IWFCamClient:
    # Broadcast goes to loopback as well, so the tests never leave the host.
    return IWFCamClient(
        "127.0.0.1", password, search_port=fake.search_port, broadcast="127.0.0.1", **kw
    )


async def test_search(cam: FakeCam) -> None:
    client = _client(cam)
    info = await client.async_search(timeout=2)
    assert info.uid == "BH1-FAKE-0001"
    assert info.port == cam.session_port


async def test_search_not_found() -> None:
    client = IWFCamClient("127.0.0.1", None, search_port=9, broadcast="127.0.0.1")
    with pytest.raises(CameraNotFoundError):
        await client.async_search(timeout=0.6)


async def test_get_frame_and_close(cam: FakeCam) -> None:
    client = _client(cam)
    jpeg = await client.async_get_frame(timeout=3)
    assert jpeg == FAKE_JPEG
    assert client.connected and client.streaming
    assert cam.time_syncs == 1
    assert cam.live_masks == [1]
    await asyncio.sleep(0.2)
    assert cam.ack_items > 0  # completed frames are acknowledged
    await client.async_close()
    await asyncio.sleep(0.1)
    assert not client.connected
    assert cam.live_masks[-1] == 0  # stream switched off on close
    assert cam.logouts == 2  # logout sent twice, like the app does
    assert client.stats.video_frames > 0


async def test_hashed_password_first(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_get_frame(timeout=3)
    assert cam.passwords[0].startswith(b"\t")  # hashed form is tried first
    assert client.accepted_password == "secret"
    await client.async_close()


async def test_plain_fallback() -> None:
    fake = FakeCam(FakeCamConfig(accept_hashed=False))
    await fake.start()
    try:
        client = _client(fake)
        await client.async_get_frame(timeout=3)
        assert fake.logins == 2  # hashed rejected, plain accepted
        await client.async_close()
    finally:
        await fake.stop()


async def test_default_password_candidates() -> None:
    fake = FakeCam(FakeCamConfig(password=""))
    await fake.start()
    try:
        client = _client(fake, password=None)
        await client.async_get_frame(timeout=3)
        # 8888 hashed, 8888 plain, then the empty password (hashed) succeeds.
        assert fake.logins == 3
        assert client.accepted_password == ""
        await client.async_close()
    finally:
        await fake.stop()


async def test_wrong_password(cam: FakeCam) -> None:
    client = _client(cam, password="wrong")
    with pytest.raises(AuthError):
        await client.async_get_frame(timeout=3)
    assert not client.connected


async def test_raw_command(cam: FakeCam) -> None:
    cam.cfg.replies[(0x30, 4)] = b"\x01\x00\x00\x00"
    client = _client(cam)
    records = await client.async_send_raw(0x30, 4, b"\xaa", wait=0.3)
    assert cam.raw_commands == [(0x30, 4, b"\xaa")]
    assert len(records) == 1 and records[0].payload == b"\x01\x00\x00\x00"
    # tx and rx are both in the diagnostics log.
    assert [e.direction for e in client.control_log] == ["tx", "rx"]
    await client.async_close()


async def test_idle_timeout(cam: FakeCam, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "TICK", 0.05)
    client = _client(cam, idle_timeout=0.3)
    await client.async_get_frame(timeout=3)
    await asyncio.sleep(0.8)
    assert not client.connected
    assert cam.live_masks[-1] == 0
