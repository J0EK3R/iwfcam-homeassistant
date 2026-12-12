"""Tests of the playback protocol: request builder, JPEG extraction and the per-message reassembler."""

from __future__ import annotations

import struct

import pytest

from custom_components.iwfcam.protocol import is_guarded_command
from custom_components.iwfcam.protocol.control import RECORD_CONTROL, parse_control
from custom_components.iwfcam.protocol.packet import split_records
from custom_components.iwfcam.protocol.playback import (
    PLAY_OP_GOTO,
    PLAY_OP_PLAY,
    PLAY_OP_SPEED,
    PLAY_OP_STOP,
    PlaybackFrameError,
    StreamReassembler,
    build_sd_play,
    extract_jpeg,
)
from custom_components.iwfcam.protocol.sdcard import SdNotAllowedError

from .fakecam import FAKE_JPEG, reliable_frame

NAME = "2026-12-09_08-20-13.avi"


def _payload(request: bytes) -> tuple[int, int, bytes]:
    """(class, sub, payload) of a built control request."""
    (rec,) = split_records(request)
    parsed = parse_control(RECORD_CONTROL, rec.raw)
    return parsed.cls, parsed.sub, parsed.payload


def test_play_request_layout() -> None:
    cls, sub, payload = _payload(build_sd_play(7, PLAY_OP_PLAY, 0, NAME))
    assert (cls, sub, len(payload)) == (0x0F, 3, 120)
    assert struct.unpack_from("<III", payload, 0) == (3, 0, 0)
    assert payload[0x0C : 0x0C + len(NAME)] == NAME.encode() and not any(payload[0x0C + len(NAME) :])


@pytest.mark.parametrize("op", [PLAY_OP_GOTO, PLAY_OP_STOP, PLAY_OP_SPEED])
def test_control_requests_carry_no_name(op: int) -> None:
    _cls, _sub, payload = _payload(build_sd_play(7, op, 5, NAME))
    assert struct.unpack_from("<II", payload, 0) == (op, 5) and not any(payload[0x0C:])


@pytest.mark.parametrize("op", [0, 1, 2, 6, 8, 0x103, 0xFFFFFFFF])
def test_delete_and_every_other_op_cannot_be_built(op: int) -> None:
    with pytest.raises(SdNotAllowedError):
        build_sd_play(7, op, 0, NAME)


@pytest.mark.parametrize("name", ["", "../x.avi", "a.mp4", "a" * 40 + ".avi", "a b.avi"])
def test_play_needs_a_valid_name(name: str) -> None:
    with pytest.raises(SdNotAllowedError):
        build_sd_play(7, PLAY_OP_PLAY, 0, name)


def test_the_raw_command_service_still_refuses_playback() -> None:
    assert is_guarded_command(0x0F, 3)


def test_extract_jpeg() -> None:
    assert extract_jpeg(FAKE_JPEG) == FAKE_JPEG
    assert extract_jpeg(bytes(16) + FAKE_JPEG[0:0] + b"\xff\xd8abc\xff\xd9" + b"trailer") == b"\xff\xd8abc\xff\xd9"
    with pytest.raises(PlaybackFrameError):
        extract_jpeg(bytes(100) + FAKE_JPEG)  # the SOI is not within the first 64 bytes
    with pytest.raises(PlaybackFrameError):
        extract_jpeg(b"\xff\xd8 no end")


def _frames(msg: int, data: bytes, size: int = 300, session: int = 5) -> list[bytes]:
    count = -(-len(data) // size)
    return [split_records(reliable_frame(msg, data, i, size, session=session))[0].raw for i in range(count)]


def _feed(reasm: StreamReassembler, frames: list[bytes], now: float = 0.0) -> list[bytes]:
    return [m for f in frames if (m := reasm.add(f, now)) is not None]


def test_a_frame_in_order_and_out_of_order() -> None:
    data = FAKE_JPEG
    assert _feed(StreamReassembler(5), _frames(1, data)) == [data]
    assert _feed(StreamReassembler(5), list(reversed(_frames(1, data)))) == [data]


def test_equal_sized_consecutive_frames_are_not_mixed() -> None:
    a = b"\xff\xd8" + b"A" * 996 + b"\xff\xd9"
    b = b"\xff\xd8" + b"B" * 996 + b"\xff\xd9"
    reasm = StreamReassembler(5)
    fa, fb = _frames(1, a), _frames(2, b)
    # Interleaved delivery with a lost fragment of the first frame: the second must still be exact.
    out = _feed(reasm, [fa[0], fb[0], fb[1], fa[2], fb[2], fb[3]] + fb[4:])
    assert out == [b]


def test_a_repeated_fragment_of_a_finished_frame_is_ignored() -> None:
    reasm = StreamReassembler(5)
    frames = _frames(1, FAKE_JPEG)
    assert _feed(reasm, frames) == [FAKE_JPEG]
    assert _feed(reasm, frames) == []  # a resend after completion yields nothing


def test_duplicate_fragments_and_foreign_sessions() -> None:
    reasm = StreamReassembler(5)
    frames = _frames(1, FAKE_JPEG)
    assert _feed(reasm, [frames[0], frames[0]] + frames[1:]) == [FAKE_JPEG]
    assert _feed(StreamReassembler(6), frames) == []


def test_incomplete_frames_expire_and_are_bounded() -> None:
    reasm = StreamReassembler(5)
    frames = _frames(1, FAKE_JPEG)
    reasm.add(frames[0], 0.0)
    assert _feed(reasm, frames[1:], now=60.0) == []  # the first fragment expired
    for msg in range(100, 200):  # a flood of incomplete frames does not grow without bound
        reasm.add(_frames(msg, FAKE_JPEG)[0], 100.0 + msg)
    assert len(reasm._pending) <= 16
