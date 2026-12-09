"""End-to-end tests of IWFCamClient against the in-process fake camera."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.iwfcam.protocol import (
    AuthError,
    CameraNotFoundError,
    IWFCamClient,
    SessionsFullError,
    resolve_host,
)
from custom_components.iwfcam.protocol import client as client_mod
from custom_components.iwfcam.protocol.control import build_control
from custom_components.iwfcam.protocol.status import CameraStatus

from .fakecam import FAKE_JPEG, FakeCam, FakeCamConfig, stream_params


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


# ----------------------------------------------------------------- status poll


@pytest.fixture
async def status_cam():
    """Fake camera that pushes status records like the real one (fast period)."""
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    yield fake
    await fake.stop()


async def test_status_poll_opens_and_closes_session(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    status = await client.async_read_status(wait=2)
    assert (status.percent, status.charging, status.millivolt) == (100, True, 4712)
    assert status.sleep_enabled is False
    assert status.wifi_signal == 95
    assert (status.hardware, status.firmware) == ("1.2.0.0", "1.5.12.0")
    await asyncio.sleep(0.1)
    assert not client.connected  # the poll closed its own session
    assert status_cam.logouts == 2  # logout is sent twice, like the app does
    assert status_cam.live_masks[-1] == 0


async def test_status_poll_sends_reads_only(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    await client.async_read_status(wait=2)
    await client.async_read_status(wait=2)  # second poll: versions are known already
    await asyncio.sleep(0.1)
    assert set(status_cam.status_requests) <= {(0x0F, 0), (0x22, 0), (0xE, 2), (0x1A, 0), (0x13, 1)}
    assert status_cam.status_requests.count((0x1A, 0)) == 1  # device info only until known
    assert status_cam.raw_commands == []  # nothing else, in particular never 0x22 / 5
    assert (0x22, 5) not in status_cam.status_requests


async def test_status_poll_reuses_open_session(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    await client.async_get_frame(timeout=3)  # a viewer holds the session and the stream
    logins = status_cam.logins
    status = await client.async_read_status(wait=2)
    assert status.percent == 100
    assert status_cam.logins == logins  # same session
    assert client.connected and client.streaming  # not closed, stream untouched
    await client.async_close()


async def test_status_poll_keeps_session_somebody_else_needs(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    poll = asyncio.create_task(client.async_read_status(wait=2))
    while not client.connected:  # the poll opened the session ...
        await asyncio.sleep(0.01)
    await client.async_get_frame(timeout=3)  # ... and a viewer takes it before the poll ends
    await poll
    assert client.connected and client.streaming
    await client.async_close()


async def test_status_poll_sessions_full() -> None:
    fake = FakeCam(FakeCamConfig(sessions_full=True))
    await fake.start()
    try:
        client = _client(fake)
        with pytest.raises(SessionsFullError):
            await client.async_read_status(wait=0.5)
    finally:
        await fake.stop()


async def test_status_push_updates_listener_and_is_not_logged(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    changes: list[int | None] = []
    client.add_status_listener(lambda: changes.append(client.status.percent))
    await client.async_sync_time()  # login; the fake starts pushing
    await asyncio.sleep(0.3)
    assert 100 in changes  # first the versions arrive (percent still None), then the battery
    status_cam.cfg.percent = 70
    await asyncio.sleep(0.4)
    assert client.status.percent == 70 and changes[-1] == 70
    classes = {(e.record.cls, e.record.sub) for e in client.control_log}
    assert (0xD, 9) not in classes  # the 2 s battery push would flood the log
    wifi = [e for e in client.control_log if (e.record.cls, e.record.sub) == (0xE, 2)]
    assert wifi and wifi[0].record.payload == b"" and wifi[0].length == 228  # size only, no names
    assert b"TestNet" not in b"".join(e.record.raw for e in client.control_log)
    await client.async_close()


async def test_raw_command_blocks_sleep_request(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    with pytest.raises(ValueError):
        await client.async_send_raw(0x22, 5)
    assert status_cam.logins == 0  # refused before any session was opened
    assert status_cam.raw_commands == []


# ------------------------------------------------------------ host resolution


async def test_resolve_host() -> None:
    assert await resolve_host("127.0.0.1") == "127.0.0.1"  # literal passes through
    assert await resolve_host("localhost") == "127.0.0.1"
    with pytest.raises(OSError):
        await resolve_host("no-such-camera.invalid")


async def test_search_with_host_name(cam: FakeCam) -> None:
    client = IWFCamClient(
        "localhost", "secret", search_port=cam.search_port, broadcast="127.0.0.1"
    )
    info = await client.async_search(timeout=2)
    assert info.uid == "BH1-FAKE-0001" and client.address == "127.0.0.1"


async def test_unresolvable_host_is_camera_not_found() -> None:
    client = IWFCamClient("no-such-camera.invalid", None)
    with pytest.raises(CameraNotFoundError):
        await client.async_search(timeout=1)


async def test_log_private_keeps_full_records(status_cam: FakeCam) -> None:
    """Local diagnostic tools can keep battery pushes and the Wi-Fi payload in the log."""
    client = _client(status_cam, log_private=True)
    await client.async_sync_time()
    await asyncio.sleep(0.3)
    classes = {(e.record.cls, e.record.sub) for e in client.control_log}
    assert (0xD, 9) in classes
    assert any(b"TestNet" in e.record.payload for e in client.control_log)
    await client.async_close()


# ------------------------------------------------------------- settings writes


@pytest.fixture
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorter ack / confirm waits so the negative tests do not take seconds."""
    monkeypatch.setattr(client_mod, "ACK_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "RESEND_AFTER", 0.3)
    monkeypatch.setattr(client_mod, "CONFIRM_WAIT", 0.4)
    monkeypatch.setattr(client_mod, "CONFIRM_READ_WAIT", 0.4)


async def test_night_vision_on_off_via_push(cam: FakeCam) -> None:
    client = _client(cam)
    ok = await client.async_send_setting(0x13, 3, confirm=lambda s: s.night_vision is True)
    assert ok and client.status.night_vision is True and cam.ir
    assert cam.received == [(0x13, 3, b"")]  # exactly one command
    ok = await client.async_send_setting(0x13, 4, confirm=lambda s: s.night_vision is False)
    assert ok and client.status.night_vision is False and not cam.ir
    assert cam.received[-1] == (0x13, 4, b"")


async def test_status_led_polarity(cam: FakeCam) -> None:
    client = _client(cam)
    off = bytes.fromhex("ff000100ff00000000000000")
    on = bytes.fromhex("ff000000ff00000000000000")
    assert await client.async_send_setting(0x13, 5, off, confirm=lambda s: s.status_led is False)
    assert cam.led_off and client.status.status_led is False
    assert await client.async_send_setting(0x13, 5, on, confirm=lambda s: s.status_led is True)
    assert not cam.led_off and client.status.status_led is True
    assert cam.received == [(0x13, 5, off), (0x13, 5, on)]


async def test_brightness_contrast_values_reach_camera(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_send_setting(6, 80, assume=CameraStatus(brightness=80))
    await client.async_send_setting(7, 20, assume=CameraStatus(contrast=20))
    assert (cam.brightness, cam.contrast) == (80, 20)
    assert (client.status.brightness, client.status.contrast) == (80, 20)  # optimistic after the ack
    assert cam.received == [(6, 80, b""), (7, 20, b"")]


async def test_flip_and_mirror_send_once_each(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_send_setting(8, 1)
    await client.async_send_setting(8, 2)
    assert (cam.flip_count, cam.mirror_count) == (1, 1)
    assert cam.received == [(8, 1, b""), (8, 2, b"")]


async def test_toggle_without_ack_is_never_resent(cam: FakeCam, fast_timing: None) -> None:
    cam.cfg.no_ack = True
    client = _client(cam)
    with pytest.raises(client_mod.SettingNotAcknowledged):
        await client.async_send_setting(8, 1)
    await asyncio.sleep(0.2)
    assert cam.flip_count == 1  # exactly one command: a resend would undo the flip


async def test_idempotent_without_ack_is_resent_once(cam: FakeCam, fast_timing: None) -> None:
    cam.cfg.no_ack = True
    client = _client(cam)
    with pytest.raises(client_mod.SettingNotAcknowledged):
        await client.async_send_setting(6, 40)
    await asyncio.sleep(0.2)
    assert cam.received == [(6, 40, b""), (6, 40, b"")]


async def test_ack_arrives_late_but_in_time(cam: FakeCam, fast_timing: None) -> None:
    cam.cfg.ack_delay = 0.4  # after the resend point, before the end of the ack wait
    client = _client(cam)
    await client.async_send_setting(6, 40)
    assert cam.received == [(6, 40, b""), (6, 40, b"")]  # resent once, then acknowledged
    await asyncio.sleep(0.5)  # let the second, delayed ack of the camera drain


async def test_no_push_falls_back_to_a_read(cam: FakeCam, fast_timing: None) -> None:
    cam.cfg.no_push = True
    client = _client(cam)
    ok = await client.async_send_setting(0x13, 3, confirm=lambda s: s.night_vision is True)
    assert ok  # the fallback read of 0x13 / 1 delivered the new state
    assert (0x13, 1) in cam.status_requests


async def test_confirm_false_when_state_does_not_change(cam: FakeCam, fast_timing: None) -> None:
    cam.cfg.no_push = True
    client = _client(cam)
    ok = await client.async_send_setting(0x13, 3, confirm=lambda s: s.night_vision is False)
    assert not ok


async def test_write_closes_session_it_opened(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_send_setting(6, 50)
    await asyncio.sleep(0.1)
    assert not client.connected and cam.logouts == 2 and cam.logins == 1


async def test_write_keeps_session_while_streaming(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_get_frame(timeout=3)
    logins = cam.logins
    await client.async_send_setting(6, 50)
    assert client.connected and client.streaming and cam.logins == logins  # same session, stream untouched
    await client.async_close()


async def test_write_during_status_poll_shares_one_session(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    poll = asyncio.create_task(client.async_read_status(wait=2))
    while not client.connected:
        await asyncio.sleep(0.01)
    await client.async_send_setting(6, 60)
    await poll
    assert status_cam.logins == 1  # one session, one login
    assert status_cam.brightness == 60
    await client.async_close()


async def test_poll_reads_settings_and_stream_params(status_cam: FakeCam) -> None:
    status_cam.ir = True
    status_cam.led_off = True
    status_cam.brightness, status_cam.contrast = 33, 66
    client = _client(status_cam)
    status = await client.async_read_status(wait=2)
    assert (status.night_vision, status.status_led) == (True, False)
    assert (status.brightness, status.contrast) == (33, 66)
    assert status_cam.live_masks[0] == 0  # the mask-0 live request asked for the parameters


async def test_poll_while_streaming_sends_no_mask_zero(status_cam: FakeCam) -> None:
    client = _client(status_cam)
    await client.async_get_frame(timeout=3)
    masks = list(status_cam.live_masks)
    await client.async_read_status(wait=2)
    assert status_cam.live_masks == masks  # a mask-0 request would have stopped the stream
    assert client.streaming
    await client.async_close()


async def test_stream_params_all_subs_are_stored(cam: FakeCam) -> None:
    client = _client(cam)
    session = await client._async_session()  # a session without a stream
    for sub in (8, 9, 0xA, 0xB):
        client.stream_params = None
        session._on_control(2, build_control(1, 0, sub, stream_params(10 + sub, 20)))
        assert client.stream_params is not None and client.status.brightness == 10 + sub
    await client.async_close()


async def test_forbidden_setting_never_reaches_the_camera(cam: FakeCam) -> None:
    client = _client(cam)
    for cls, sub in [(0x22, 5), (6, 101), (0x40, 1)]:
        with pytest.raises(ValueError):
            await client.async_send_setting(cls, sub)
    assert cam.logins == 0  # refused before any session was opened
    assert cam.forbidden == [] and cam.received == []


async def test_writes_are_logged_as_tx(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_send_setting(6, 10)
    tx = [e for e in client.control_log if e.direction == "tx"]
    assert [(e.record.cls, e.record.sub) for e in tx] == [(6, 10)]


async def test_ota_trigger_with_wrong_opcode_is_acked_but_not_recorded(cam: FakeCam, monkeypatch) -> None:
    """A 0x1a/3 payload without the start opcode 0x01 (e.g. the old offset-0 layout) records no URL."""
    # The old, wrong layout: the URL at offset 0 and no opcode byte.
    old_layout = lambda url: url.encode("ascii").ljust(0xCC, b"\x00")  # noqa: E731
    monkeypatch.setattr(client_mod, "build_ota_trigger_payload", old_layout)
    client = _client(cam)
    try:
        await client.async_trigger_ota("http://192.0.2.1:8000/firmware.bin")  # acked, else it raises
    finally:
        await client.async_close()
    assert cam.ota_urls == []  # the fake camera ignored the malformed request
