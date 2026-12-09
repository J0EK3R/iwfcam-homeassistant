"""Client tests of the SD card and night-vision schedule operations against the fake camera."""

from __future__ import annotations

import time

import pytest

from custom_components.iwfcam.protocol import (
    IrChange,
    IWFCamClient,
    SdFormatNotVerified,
    SdListError,
    SdMutation,
    SdNoCardError,
    SdValueError,
    SettingNotAcknowledged,
)
from custom_components.iwfcam.protocol import client as client_mod
from custom_components.iwfcam.protocol.sdcard import SdNotAllowedError

from .fakecam import FakeCam, FakeCamConfig

# Raw commands that must be refused: every class 0x0f sub except the reads 0 and 2, and 0x13 / 2.
REFUSED_RAW = [(0x0F, sub) for sub in (1, 3, 4, 5, 6, 7, 8, 9)] + [(0x13, 2)]


async def _start(**cfg) -> FakeCam:
    fake = FakeCam(FakeCamConfig(sd_enabled=True, **cfg))
    await fake.start()
    return fake


@pytest.fixture
async def make_cam():
    """Factory of started fake cameras; all are stopped at the end of the test."""
    cams: list[FakeCam] = []

    async def make(**cfg) -> FakeCam:
        fake = await _start(**cfg)
        cams.append(fake)
        return fake

    yield make
    for fake in cams:
        await fake.stop()


def _client(fake: FakeCam, **kw) -> IWFCamClient:
    return IWFCamClient("127.0.0.1", "secret", search_port=fake.search_port, broadcast="127.0.0.1", **kw)


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short waits so the negative tests do not take seconds."""
    monkeypatch.setattr(client_mod, "ACK_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "RESEND_AFTER", 0.3)
    monkeypatch.setattr(client_mod, "SD_READ_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "SD_VERIFY_WAIT", 0.4)
    monkeypatch.setattr(client_mod, "SD_SETTLE", 0.05)
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)


def _count(fake: FakeCam, cls: int, sub: int) -> int:
    return sum(1 for c, s, _ in fake.sd_commands if (c, s) == (cls, sub))


# ------------------------------------------------------------------ status poll


async def test_status_poll_includes_the_card(make_cam) -> None:
    fake = await make_cam(push_period=0.1, sd_recording=True, ir_mode=2, ir_words=(0x001FFFFF, 0, 0xFFFFE000))
    status = await _client(fake).async_read_status(wait=2)
    assert (status.sd_total_mib, status.sd_free_mib, status.sd_recording) == (30434, 29315, True)
    assert (status.rec_mode, status.rec_clip_minutes, status.rec_audio, status.rec_loop) == (2, 3, True, True)
    assert (status.ir_mode, status.ir_words) == (2, (0x001FFFFF, 0, 0xFFFFE000))


async def test_status_poll_not_delayed_by_a_camera_without_sd_support() -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))  # never answers class 0x0f
    await fake.start()
    try:
        started = time.monotonic()
        status = await _client(fake).async_read_status(wait=3)
        assert time.monotonic() - started < 2.0  # the SD read is not awaited
        assert status.percent == 100 and status.sd_total_mib is None
        assert (0x0F, 0) in fake.status_requests
    finally:
        await fake.stop()


async def test_no_card_is_known_as_zero(make_cam) -> None:
    fake = await make_cam(push_period=0.1, no_card=True)
    status = await _client(fake).async_read_status(wait=2)
    assert (status.sd_total_mib, status.sd_free_mib) == (0, 0)


# ------------------------------------------------------------------------ list


async def test_list_multi_fragment_is_acked_and_deduped(make_cam) -> None:
    fake = await make_cam(sd_fragment=300, sd_dup=True)
    files = await _client(fake).async_list_sd_files()
    assert [f.name for f in files][:2] == ["2026-12-09_08-20-13.avi", "2026-12-09_08-23-14.avi"] and len(files) == 6
    assert files[0].size == 45311 and files[0].duration_s == 180
    assert fake.acked_ids & fake.list_ids  # the client acknowledged the list frames


async def test_list_survives_a_lost_fragment(make_cam) -> None:
    fake = await make_cam(sd_drop_first=True)
    assert len(await _client(fake).async_list_sd_files()) == 6
    assert fake.acked_ids & fake.list_ids


async def test_list_of_a_card_without_recordings_is_empty(make_cam) -> None:
    fake = await make_cam(no_card=True)
    assert await _client(fake).async_list_sd_files(wait=0.8) == []


async def test_list_without_answer_fails_cleanly() -> None:
    fake = FakeCam(FakeCamConfig())  # no SD support: silent
    await fake.start()
    try:
        client = _client(fake)
        with pytest.raises(SdListError):
            await client.async_list_sd_files(wait=0.6)
        assert not client.connected  # the session was released
    finally:
        await fake.stop()


# ---------------------------------------------------------------- record settings


async def test_set_sd_config_is_read_modify_write(make_cam) -> None:
    fake = await make_cam()
    change = SdMutation(voice=False, clip_minutes=10)
    observed = await _client(fake).async_set_sd_config(change)
    assert change.matches(observed)
    assert (fake.sd_voice, fake.sd_clip, fake.sd_loop, fake.sd_mode) == (False, 10, True, 2)
    assert fake.sd_schedule == (0xFFFFFFFF,) * 21  # the record time-slot schedule was echoed unchanged
    assert _count(fake, 0x0F, 1) == 1 and not fake.forbidden


async def test_set_sd_config_reports_a_camera_that_reverts(make_cam) -> None:
    fake = await make_cam(sd_revert=True)
    change = SdMutation(loop=False)
    observed = await _client(fake).async_set_sd_config(change)
    assert not change.matches(observed) and observed.loop is True  # acknowledged, not applied


async def test_set_sd_config_unacknowledged_is_resent_once(make_cam) -> None:
    fake = await make_cam(sd_no_ack=True)
    # The camera answers reads but not the write: the explicit read-back shows no change.
    observed = await _client(fake).async_set_sd_config(SdMutation(loop=False))
    assert observed.loop is True and _count(fake, 0x0F, 1) == 2


async def test_set_sd_config_validates_before_connecting(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    with pytest.raises(SdValueError):
        await client.async_set_sd_config(SdMutation(clip_minutes=31))
    assert fake.logins == 0 and fake.sd_commands == []


async def test_set_sd_config_silent_camera() -> None:
    fake = FakeCam(FakeCamConfig())  # no SD support
    await fake.start()
    try:
        with pytest.raises(SettingNotAcknowledged):
            await _client(fake).async_set_sd_config(SdMutation(loop=False))
        assert _count(fake, 0x0F, 1) == 0  # nothing was written without a read to modify
    finally:
        await fake.stop()


# ----------------------------------------------------------------------- format


async def test_format_needs_confirmation_before_any_session(make_cam) -> None:
    fake = await make_cam()
    with pytest.raises(SdNotAllowedError):
        await _client(fake).async_format_sd()
    assert fake.logins == 0 and fake.format_count == 0


async def test_format_refused_without_card(make_cam) -> None:
    fake = await make_cam(no_card=True)
    with pytest.raises(SdNoCardError):
        await _client(fake).async_format_sd(confirm_erase=True)
    assert fake.format_count == 0


async def test_format_sends_twice_and_verifies(make_cam) -> None:
    fake = await make_cam(sd_format_delay=0.3)
    before, after = await _client(fake).async_format_sd(confirm_erase=True, poll_timeout=4, poll_interval=0.1)
    assert before.free_mib == 29315 and after.free_mib == after.total_mib == 30434
    assert fake.format_count == 2 and fake.sd_files == []


async def test_format_not_verified(make_cam) -> None:
    fake = await make_cam(sd_format_delay=60)
    with pytest.raises(SdFormatNotVerified):
        await _client(fake).async_format_sd(confirm_erase=True, poll_timeout=0.6, poll_interval=0.1)
    assert fake.format_count == 2


# -------------------------------------------------------------------- IR schedule


async def test_set_ir_schedule_roundtrip(make_cam) -> None:
    fake = await make_cam(ir_mode=2, ir_words=(0x001FFFFF, 0, 0xFFFFE000))
    client = _client(fake)
    change = IrChange(on_min=22 * 60, off_min=6 * 60 + 30)
    observed = await client.async_set_ir_schedule(change)
    assert change.matches(observed) and observed.text == "22:00-06:30"
    assert fake.ir_mode == 2 and fake.ir_words == observed.words
    off = await client.async_set_ir_schedule(IrChange(mode=0))  # mode only: the window stays
    assert off.mode == 0 and off.words == observed.words
    assert (await client.async_read_ir_schedule()).text == "off"
    back = await client.async_set_ir_schedule(IrChange(mode=2))
    assert back.mode == 2 and back.text == "22:00-06:30"


async def test_set_ir_schedule_revert_and_invalid(make_cam) -> None:
    fake = await make_cam(sd_revert=True, ir_mode=2, ir_words=(0x001FFFFF, 0, 0xFFFFE000))
    client = _client(fake)
    change = IrChange(on_min=60, off_min=120)
    assert not change.matches(await client.async_set_ir_schedule(change))
    writes = _count(fake, 0x13, 2)
    with pytest.raises(SdValueError):
        await client.async_set_ir_schedule(IrChange(on_min=61, off_min=120))
    assert _count(fake, 0x13, 2) == writes  # the invalid window never reached the camera


async def test_set_ir_schedule_not_acknowledged(make_cam) -> None:
    fake = await make_cam(sd_no_ack=True)
    with pytest.raises(SettingNotAcknowledged):
        await _client(fake).async_set_ir_schedule(IrChange(on_min=60, off_min=120))
    assert _count(fake, 0x13, 2) == 2


# ------------------------------------------------------------------- raw command


@pytest.mark.parametrize("cls_sub", REFUSED_RAW)
async def test_raw_command_refuses_guarded(make_cam, cls_sub: tuple[int, int]) -> None:
    fake = await make_cam()
    with pytest.raises(ValueError, match="guarded"):
        await _client(fake).async_send_raw(*cls_sub, bytes(4), wait=0.1)
    assert fake.logins == 0 and fake.sd_commands == []


async def test_raw_command_still_reads(make_cam) -> None:
    fake = await make_cam()
    client = _client(fake)
    try:
        records = await client.async_send_raw(0x0F, 0, b"", wait=0.3)
        assert any(r.payload and len(r.payload) == 120 for r in records)
    finally:
        await client.async_close()


async def test_lost_list_on_a_card_with_data_is_an_error_not_zero(make_cam) -> None:
    fake = await make_cam(sd_list_no_data=True)  # 1119 MiB used, but only the empty acknowledgement comes
    with pytest.raises(SdListError):
        await _client(fake).async_list_sd_files(wait=0.8)


async def test_empty_card_without_list_is_an_empty_list(make_cam) -> None:
    fake = await make_cam(sd_list_no_data=True, sd_free=30434)  # nothing used: the empty list is genuine
    assert await _client(fake).async_list_sd_files(wait=0.8) == []


def _files(n: int) -> list[tuple[str, int, int, int]]:
    return [
        (f"2026-12-09_08-{i:02d}-{i:02d}.avi", 1796804414 + 181 * i, 1796804414 + 181 * i + 180, 1000 + i)
        for i in range(n)
    ]


@pytest.mark.parametrize(
    "cfg",
    [
        {"sd_pack_entries": 9},
        {"sd_pack_entries": 9, "sd_pack_raw": True},
        {"sd_pack_entries": 9, "sd_fragment": 300, "sd_dup": True},
        {"sd_pack_entries": 9, "sd_drop_first": True},
        {"sd_fragment": 400},
    ],
    ids=["packs", "bare packs", "small fragments dup", "lost fragment", "one datagram"],
)
async def test_list_of_many_entries_is_complete(make_cam, cfg: dict) -> None:
    fake = await make_cam(sd_files=_files(21), **cfg)
    files = await _client(fake).async_list_sd_files(wait=5)
    assert len(files) == 21 and files[0].name == _files(21)[0][0] and files[-1].name == _files(21)[-1][0]


async def test_partial_list_is_an_error_not_a_short_list(make_cam) -> None:
    fake = await make_cam(sd_files=_files(21), sd_pack_entries=9, sd_only_first_pack=True)
    with pytest.raises(SdListError, match="only 9 of 21"):
        await _client(fake).async_list_sd_files(wait=1.2)
