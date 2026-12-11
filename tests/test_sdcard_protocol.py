"""Pure protocol tests of the SD card / night-vision schedule records (golden vectors shared with Go)."""

from __future__ import annotations

import struct

import pytest

from custom_components.iwfcam.protocol.control import ControlRecord, parse_control
from custom_components.iwfcam.protocol.packet import RECORD_CONTROL, ShortPacketError
from custom_components.iwfcam.protocol.sdcard import (
    CLASS_IR,
    CLASS_REBOOT,
    CLASS_SD,
    SUB_IR_SET,
    SUB_SD_FORMAT,
    SUB_SD_LIST,
    SUB_SD_READ,
    SUB_SD_WRITE,
    IrChange,
    IrSchedule,
    ReliableControlReassembler,
    SdMutation,
    SdNoCardError,
    SdNotAllowedError,
    SdValueError,
    build_guarded,
    current_ir_window,
    decode_ir_windows,
    encode_ir_window,
    encode_rec_window,
    ir_with_schedule,
    is_guarded_command,
    is_reliable_control,
    parse_control_datagram,
    parse_ir_schedule,
    parse_sd_config,
    parse_sd_files,
    rec_schedule_all_days,
    rec_window,
    reliable_ack_id,
    round_to_slot,
    with_changes,
)
from custom_components.iwfcam.protocol.status import CameraStatus, decode_status_record

from .fakecam import reliable_frame
from .sd_vectors import (
    CONFIG_CARD_RECORDING,
    CONFIG_NO_CARD,
    FILE_LIST_PAYLOAD,
    FORMAT_RECORD,
    IR_RECORD,
    LIST21_FRAME_0,
    LIST21_FRAME_1,
    LIST21_FRAME_2,
    LIST_FRAME_A,
    LIST_FRAME_B,
    LIST_FRAME_SINGLE,
    STREAM_FRAME_CHANNEL2,
)

ON, OFF = 19 * 60 + 15, 5 * 60 + 15  # the documented sample window 19:15 - 05:15


# ------------------------------------------------------------------ config record


def test_config_no_card() -> None:
    cfg = parse_sd_config(CONFIG_NO_CARD)
    assert (cfg.card_present, cfg.total_mib, cfg.free_mib, cfg.recording) == (False, 0, 0, False)
    assert (cfg.rec_mode, cfg.width, cfg.height, cfg.rec_long, cfg.voice, cfg.loop) == (2, 640, 480, 3, True, True)


def test_config_card_recording() -> None:
    cfg = parse_sd_config(CONFIG_CARD_RECORDING)
    assert (cfg.card_present, cfg.total_mib, cfg.free_mib, cfg.recording) == (True, 30434, 29315, True)


def test_config_short_and_long() -> None:
    with pytest.raises(ShortPacketError):
        parse_sd_config(CONFIG_CARD_RECORDING[:119])
    assert parse_sd_config(CONFIG_CARD_RECORDING + b"\x01\x02").total_mib == 30434


def test_negative_sentinel_is_no_card_and_blocks_writes() -> None:
    raw = bytearray(CONFIG_NO_CARD)
    raw[0x70:0x74] = (-2).to_bytes(4, "little", signed=True)
    cfg = parse_sd_config(bytes(raw))
    assert not cfg.card_present and cfg.total_mib == 0
    with pytest.raises(SdNoCardError):
        with_changes(cfg, SdMutation(voice=False))


def test_with_changes_touches_only_the_four_settings_offsets() -> None:
    cfg = parse_sd_config(CONFIG_CARD_RECORDING)
    out = with_changes(cfg, SdMutation(rec_mode=1, clip_minutes=10, voice=False, loop=False))
    assert len(out) == 120
    changed = [i for i in range(120) if out[i] != CONFIG_CARD_RECORDING[i]]
    assert changed == [0x08, 0x10, 0x14, 0x15]
    assert (out[0x08], out[0x10], out[0x14], out[0x15]) == (1, 10, 0, 0)


@pytest.mark.parametrize("change", [SdMutation(rec_mode=3), SdMutation(clip_minutes=0), SdMutation(clip_minutes=31)])
def test_mutation_validation(change: SdMutation) -> None:
    with pytest.raises(SdValueError):
        change.validate()


def test_mutation_matches_and_empty() -> None:
    cfg = parse_sd_config(CONFIG_CARD_RECORDING)
    assert SdMutation().empty
    assert SdMutation(rec_mode=2, clip_minutes=3).matches(cfg)
    assert not SdMutation(clip_minutes=4).matches(cfg)


# ------------------------------------------------------------------------- list


def test_file_list_sample() -> None:
    files, declared = parse_sd_files(FILE_LIST_PAYLOAD)
    assert declared == 6 and len(files) == 6
    first = files[0]
    assert (first.name, first.dbpath, first.start, first.end, first.size_kib) == (
        "2026-12-09_08-20-13.avi",
        "1:/recdata.db",
        1796804414,
        1796804594,
        45311,
    )
    assert (first.duration_s, first.start_local, first.end_local) == (180, "2026-12-09T08:20:14", "2026-12-09T08:23:14")
    assert files[1].start == 1796804595 and files[5].name == "2026-12-09_08-35-15.avi"


def test_file_list_count_rules() -> None:
    bad = bytes([9]) + FILE_LIST_PAYLOAD[1:]  # header says 9, the length says 6
    files, declared = parse_sd_files(bad)
    assert (len(files), declared) == (6, 9)
    garbage = FILE_LIST_PAYLOAD[:-8] + bytes([1, 2, 3]) + bytes(105)
    assert len(parse_sd_files(garbage)[0]) == 6  # the trailing non-printable entry is dropped
    assert parse_sd_files(FILE_LIST_PAYLOAD[:12]) == ([], 6)
    with pytest.raises(ShortPacketError):
        parse_sd_files(FILE_LIST_PAYLOAD[:11])
    big = bytearray(12 + 108 * 5100)
    for i in range(5100):
        big[12 + i * 108 : 12 + i * 108 + 5] = b"a.avi"
    assert len(parse_sd_files(bytes(big))[0]) == 5000


# ------------------------------------------------------------- reliable frames


def test_reliable_single_frame_golden() -> None:
    assert is_reliable_control(LIST_FRAME_SINGLE) and reliable_ack_id(LIST_FRAME_SINGLE) == 1
    reasm = ReliableControlReassembler(session=1)
    datagram = reasm.add(LIST_FRAME_SINGLE, 0.0)
    rec = parse_control_datagram(datagram)
    assert (rec.type, rec.cls, rec.sub, len(rec.payload)) == (2, CLASS_SD, SUB_SD_LIST, 668)
    assert len(parse_sd_files(rec.payload)[0]) == 6
    assert reasm.add(LIST_FRAME_SINGLE, 0.0) is not None  # a repetition of a complete one-fragment message


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a"), ("a", "a", "b", "b")])
def test_reliable_fragments_any_order(order: tuple[str, ...]) -> None:
    frames = {"a": LIST_FRAME_A, "b": LIST_FRAME_B}
    reasm = ReliableControlReassembler(session=1)
    out = [d for key in order if (d := reasm.add(frames[key], 0.0)) is not None]
    assert len(out) == 1 and len(parse_control_datagram(out[0]).payload) == 668


def test_reliable_lost_fragment_then_resend_with_new_id() -> None:
    reasm = ReliableControlReassembler(session=1)
    assert reasm.add(LIST_FRAME_A, 0.0) is None
    assert reasm.add(LIST_FRAME_SINGLE, 1.0) is not None  # a re-send arrives with another packet id
    assert reasm.add(reliable_frame(99, bytes(100), 0, 10), 100.0) is None  # the old partial collection expired
    assert len(reasm._pending) == 1  # only the new one


def test_reliable_rejects_malformed_and_is_bounded() -> None:
    reasm = ReliableControlReassembler(session=1)
    assert reasm.add(reliable_frame(1, bytes(0xD1A0 + 0x41), 0), 0.0) is None  # oversize announcement
    assert reasm.add(reliable_frame(2, bytes(0), 0), 0.0) is None  # an empty datagram
    assert reasm.add(reliable_frame(3, bytes(100), 0, session=2), 0.0) is None  # a frame of another session
    bad = bytearray(reliable_frame(4, bytes(100), 0))
    bad[0x20:0x24] = (99).to_bytes(4, "little")  # the lengths do not add up to the total
    assert reasm.add(bytes(bad), 0.0) is None and len(reasm._pending) == 0
    assert reasm.add(b"2TEG" + bytes(40), 0.0) is None  # not a reliable control frame
    for i in range(100):
        reasm.add(reliable_frame(1000 + i, bytes(1000), 0, 20), float(i) / 1000)
    assert len(reasm._pending) <= 16



# ---------------------------------------------------------------- IR schedule


def test_ir_sample_decode_and_encode() -> None:
    schedule = parse_ir_schedule(IR_RECORD)
    assert (schedule.mode, schedule.words) == (2, (0x001FFFFF, 0, 0xFFFFE000))
    assert [(w.on_min, w.off_min) for w in schedule.windows] == [(ON, OFF)]
    assert schedule.text == "19:15-05:15" and schedule.enabled
    assert encode_ir_window(ON, OFF) == (0x001FFFFF, 0, 0xFFFFE000)


def test_ir_round_trip_over_the_whole_grid() -> None:
    for on in range(0, 1440, 15):
        for off in range(0, 1440, 15):
            if on == off:
                continue
            windows = decode_ir_windows(encode_ir_window(on, off))
            assert [(w.on_min, w.off_min) for w in windows] == [(on, off)]


def test_ir_special_masks() -> None:
    assert [w.text for w in decode_ir_windows(encode_ir_window(8 * 60, 17 * 60))] == ["08:00-17:00"]
    assert [w.text for w in decode_ir_windows((0xFFFFFFFF,) * 3)] == ["00:00-00:00"]
    assert decode_ir_windows((0, 0, 0)) == []
    assert len(decode_ir_windows((0x0000000F, 0x000000F0, 0))) == 2
    assert IrSchedule(0, (1, 0, 0)).text == "off"


@pytest.mark.parametrize("window", [(7, 60), (60, 7), (-15, 60), (1440, 60), (60, 60)])
def test_ir_encode_rejects(window: tuple[int, int]) -> None:
    with pytest.raises(SdValueError):
        encode_ir_window(*window)


def test_ir_with_schedule_touches_only_mode_and_words() -> None:
    current = parse_ir_schedule(IR_RECORD)
    out = ir_with_schedule(current, 2, encode_ir_window(22 * 60, 6 * 60))
    assert len(out) == 40
    assert [i for i in range(40) if out[i] != IR_RECORD[i] and not 0x14 <= i < 0x24] == []
    assert parse_ir_schedule(out).words == encode_ir_window(22 * 60, 6 * 60)
    assert ir_with_schedule(current, 0, (0, 0, 0))[0x14:0x24] == bytes(16)
    with pytest.raises(ShortPacketError):
        ir_with_schedule(parse_ir_schedule(IR_RECORD[:0x24]), 2, (1, 2, 3))


def test_ir_change_target_and_matches() -> None:
    change = IrChange(on_min=ON, off_min=OFF)
    current = parse_ir_schedule(IR_RECORD)  # mode 2 and the sample mask
    assert change.target(current) == (2, (0x001FFFFF, 0, 0xFFFFE000)) and change.matches(current)
    assert IrChange(mode=0).target(current) == (0, current.words)  # mode only: the mask stays
    assert IrChange(on_min=60, off_min=120).target(current)[0] == 2  # window only: the mode stays
    assert not IrChange(mode=0).matches(current)
    for bad in (IrChange(on_min=61, off_min=120), IrChange(mode=1), IrChange(on_min=60)):
        with pytest.raises(SdValueError):
            bad.target(current)


def test_round_to_slot_and_current_window() -> None:
    assert [round_to_slot(m) for m in (0, 7, 8, 22, 23, 1432, 1439)] == [0, 0, 15, 15, 30, 1425, 0]
    assert current_ir_window((0x001FFFFF, 0, 0xFFFFE000)).text == "19:15-05:15"
    assert current_ir_window((0, 0, 0)) is None and current_ir_window((0xFFFFFFFF,) * 3) is None
    assert current_ir_window((0x0000000F, 0x000000F0, 0)) is None


# ---------------------------------------------------------------- the guarded gate


def test_format_record_bytes() -> None:
    assert build_guarded(1, CLASS_SD, SUB_SD_FORMAT, confirm_erase=True) == FORMAT_RECORD


def test_format_needs_confirmation() -> None:
    with pytest.raises(SdNotAllowedError):
        build_guarded(1, CLASS_SD, SUB_SD_FORMAT)


def _decode(raw: bytes) -> ControlRecord:
    return parse_control(RECORD_CONTROL, raw)


def test_guarded_gate_enumeration() -> None:
    """Over classes 0..0x30, subs 0..16 and the plausible payload sizes only the documented records build."""
    built: dict[tuple[int, int], list[int]] = {}
    for cls in range(0x31):
        for sub in range(17):
            for size in (0, 4, 40, 104, 120):
                try:
                    build_guarded(1, cls, sub, bytes(size), confirm_erase=True)
                except SdNotAllowedError:
                    continue
                built.setdefault((cls, sub), []).append(size)
    assert built == {
        (CLASS_SD, SUB_SD_READ): [0],
        (CLASS_SD, SUB_SD_WRITE): [120],
        (CLASS_SD, SUB_SD_LIST): [0],
        (CLASS_SD, 6): [104],
        (CLASS_SD, SUB_SD_FORMAT): [0],
        (CLASS_IR, SUB_IR_SET): [40],
    }
    for sub in (3, 5, 6, 7, 8):  # playback / delete, frames, download, chunks, thumbnail
        with pytest.raises(SdNotAllowedError):
            build_guarded(1, CLASS_SD, sub, bytes(120), confirm_erase=True)


def test_is_guarded_command() -> None:
    guarded = {(0x0F, sub) for sub in range(1, 17) if sub != 2} | {(0x13, 2)}  # allow-list: only 0x0f/0 and 0x0f/2
    for cls in (0x0F, 0x13, 0x22):
        for sub in range(17):
            assert is_guarded_command(cls, sub) == ((cls, sub) in guarded)


# ----------------------------------------------------------------- status decoding


def test_decode_status_record_sd_and_schedule() -> None:
    status = decode_status_record(CLASS_SD, SUB_SD_READ, CONFIG_CARD_RECORDING)
    assert isinstance(status, CameraStatus)
    assert (status.sd_total_mib, status.sd_free_mib, status.sd_recording) == (30434, 29315, True)
    assert (status.rec_mode, status.rec_width, status.rec_height, status.rec_clip_minutes) == (2, 640, 480, 3)
    assert (status.rec_audio, status.rec_loop) == (True, True)
    assert decode_status_record(CLASS_SD, SUB_SD_READ, b"") is None  # the empty acknowledgement carries no data
    schedule = decode_status_record(0x13, 1, IR_RECORD)
    assert (schedule.ir_mode, schedule.ir_words) == (2, (0x001FFFFF, 0, 0xFFFFE000))
    short = decode_status_record(0x13, 1, bytes(0x10))  # an old short record has no schedule
    assert short.ir_mode is None and short.ir_words is None


def test_fragment_length_is_not_the_datagram_total() -> None:
    """Regression of the "only 9 entries" bug: a list of 21 recordings is 3 fragments; the datagram is
    complete only when all fragments are there (their lengths add up to the total), in any order."""
    frames = [LIST21_FRAME_0, LIST21_FRAME_1, LIST21_FRAME_2]
    for order in ((0, 1, 2), (2, 1, 0), (1, 0, 2), (0, 0, 1, 1, 2, 2, 0)):
        reasm = ReliableControlReassembler(session=1)
        got = [d for i in order if (d := reasm.add(frames[i], 0.0)) is not None]
        assert len(got) == 1
        files, declared = parse_sd_files(parse_control_datagram(got[0]).payload)
        assert (declared, len(files)) == (21, 21)
    reasm = ReliableControlReassembler(session=1)
    assert reasm.add(frames[0], 0.0) is None and reasm.add(frames[1], 0.0) is None  # not after fragment 0
    assert reasm.add(STREAM_FRAME_CHANNEL2, 0.0) is None and is_reliable_control(STREAM_FRAME_CHANNEL2)


def test_record_schedule_encode_decode() -> None:
    assert encode_rec_window(0, 0) == (0xFFFFFFFF,) * 3  # 00:00-00:00 = the whole day
    with pytest.raises(SdValueError):
        encode_rec_window(8 * 60, 8 * 60)
    with pytest.raises(SdValueError):
        encode_rec_window(7, 60)
    day = encode_rec_window(19 * 60, 7 * 60)
    window = rec_window(rec_schedule_all_days(day))
    assert (window.on_min, window.off_min, window.text) == (19 * 60, 7 * 60, "19:00-07:00")
    assert rec_window(rec_schedule_all_days((0xFFFFFFFF,) * 3)).text == "00:00-00:00"  # continuous
    assert rec_window(rec_schedule_all_days((0, 0, 0))) is None  # no slot at all
    assert rec_window((day,) * 6 + ((0xFFFFFFFF,) * 3,)) is None  # the days differ
    assert rec_window(rec_schedule_all_days((0x0F, 0xF0, 0))) is None  # two windows


def test_record_schedule_write_touches_only_the_schedule_block() -> None:
    cfg = parse_sd_config(CONFIG_CARD_RECORDING)
    schedule = rec_schedule_all_days(encode_rec_window(8 * 60, 17 * 60))
    out = with_changes(cfg, SdMutation(schedule=schedule))
    assert [i for i in range(120) if out[i] != CONFIG_CARD_RECORDING[i] and not 0x1C <= i < 0x70] == []
    parsed = parse_sd_config(out)
    assert parsed.schedule == schedule and SdMutation(schedule=schedule).matches(parsed)
    assert not SdMutation(schedule=schedule).matches(cfg)
    with pytest.raises(SdValueError):
        SdMutation(schedule=schedule[:6]).validate()
    assert not SdMutation(schedule=schedule).empty and SdMutation().empty


def test_reboot_record_and_guards() -> None:
    record = build_guarded(1, CLASS_REBOOT, 0)
    assert record == bytes.fromhex("32544547" "0100" "1400" "01000000" "50000000" "00000000" "00000000" "00000000")
    with pytest.raises(SdNotAllowedError):
        build_guarded(1, CLASS_REBOOT, 0, b"\x00")
    with pytest.raises(SdNotAllowedError):
        build_guarded(1, CLASS_REBOOT, 1)
    assert all(is_guarded_command(CLASS_REBOOT, sub) for sub in range(17))  # never through the raw path


def _repeat(frame: bytes, msg: int) -> bytes:
    """The same fragment in another repetition of the reply: the message id (low 16 bits of the pktid) differs."""
    pktid = struct.unpack_from("<I", frame, 0x10)[0]
    return frame[:0x10] + struct.pack("<I", (pktid & 0xFFFF0000) | msg) + frame[0x14:]


def test_fragments_are_merged_across_repetitions() -> None:
    """Every repetition loses other fragments; the union of the repetitions completes the list."""
    frames = [LIST21_FRAME_0, LIST21_FRAME_1, LIST21_FRAME_2]
    reasm = ReliableControlReassembler(session=1)
    assert reasm.add(_repeat(frames[0], 0x10), 0.0) is None
    assert reasm.add(_repeat(frames[2], 0x10), 0.0) is None
    datagram = reasm.add(_repeat(frames[1], 0x11), 2.0)  # the next repetition brings the missing middle one
    files, declared = parse_sd_files(parse_control_datagram(datagram).payload)
    assert (declared, len(files)) == (21, 21)
    # A list that changed (another total length) is a different collection and is not mixed in.
    reasm = ReliableControlReassembler(session=1)
    reasm.add(frames[0], 0.0)
    other = bytearray(frames[1])
    other[0x20:0x24] = (3000).to_bytes(4, "little")
    assert reasm.add(bytes(other), 0.0) is None and reasm.add(frames[2], 0.0) is None
    assert len(reasm._pending) == 2


@pytest.mark.parametrize("session", [1, 2, 3, 7, 8])
def test_reassembly_uses_the_session_of_the_connection(session: int) -> None:
    """The +0x08 field is the session id the camera gave at login, not a fixed channel."""
    datagram = b"".join(  # a small control datagram: type 2, class 0x0f, sub 2, an empty list payload
        [struct.pack("<5I", 2, 0x0F, 2, 12, 0), struct.pack("<III", 0, 1, 1)]
    )
    own = ReliableControlReassembler(session=session)
    foreign = ReliableControlReassembler(session=session % 8 + 1)
    frames = [reliable_frame(0x10, datagram, 0, session=session)]
    assert foreign.add(frames[0], 0.0) is None
    assert own.add(frames[0], 0.0) == datagram
    assert ReliableControlReassembler().add(frames[0], 0.0) is None  # no session known yet: nothing is taken


def test_a_stray_stream_frame_is_not_a_control_datagram() -> None:
    with pytest.raises(ShortPacketError):
        parse_control_datagram(b"\xff\xd8\xff\xe0" + bytes(40))
