"""RTP/JPEG and PCMU packetisers and the stream timeline."""

from __future__ import annotations

import struct

import pytest

from custom_components.iwfcam.stream.rtp import (
    MAX_PAYLOAD,
    PcmuPacketizer,
    RtpJpegPacketizer,
    UnsupportedJpegError,
    parse_jpeg,
)
from custom_components.iwfcam.stream.timeline import (
    AUDIO_RESYNC_US,
    MIN_VIDEO_STEP_US,
    RECONNECT_GAP_US,
    StreamTimeline,
)

from .fakecam import build_test_jpeg


def depacketize(packets: list[bytes]) -> dict:
    """Minimal RFC 2435 receiver: returns type, size, tables, restart header and scan data."""
    scan = b""
    info: dict = {"tables": b"", "restart": None}
    expected_offset = 0
    for i, pkt in enumerate(packets):
        assert pkt[0] == 0x80 and pkt[1] & 0x7F == 26
        assert (pkt[1] & 0x80 != 0) == (i == len(packets) - 1)  # marker only on the last packet
        payload = pkt[12:]
        offset = int.from_bytes(payload[1:4], "big")
        assert offset == expected_offset
        jtype, q, w8, h8 = payload[4], payload[5], payload[6], payload[7]
        pos = 8
        if jtype & 64:
            info["restart"] = struct.unpack(">HH", payload[pos : pos + 4])
            pos += 4
        if offset == 0:
            assert q == 255
            _, precision, length = struct.unpack(">BBH", payload[pos : pos + 4])
            assert precision == 0
            info["tables"] = payload[pos + 4 : pos + 4 + length]
            pos += 4 + length
        else:
            assert info["tables"]  # tables only in the first packet
        info.update(type=jtype, width=w8 * 8, height=h8 * 8)
        scan += payload[pos:]
        expected_offset = len(scan)
        assert len(payload) <= MAX_PAYLOAD
    info["scan"] = scan
    return info


@pytest.mark.parametrize("fill", [False, True])
@pytest.mark.parametrize(("sampling", "jtype"), [(0x21, 0), (0x22, 1)])
def test_jpeg_roundtrip(sampling: int, jtype: int, fill: bool) -> None:
    src = build_test_jpeg(y_sampling=sampling, fill=fill)
    parsed = parse_jpeg(src)
    packets = RtpJpegPacketizer(0x1234, 65535, 0xFFFFFF00).packetize(parsed, 1_000_000)
    assert len(packets) > 1
    got = depacketize(packets)
    assert got["type"] == jtype
    assert (got["width"], got["height"]) == (640, 480)
    assert got["tables"] == bytes(range(1, 129))  # both quantisation tables in id order
    assert got["scan"] == bytes(i % 250 for i in range(3000))  # EOI is not transported


def test_restart_interval_adds_header() -> None:
    parsed = parse_jpeg(build_test_jpeg(restart=40))
    got = depacketize(RtpJpegPacketizer(1, 0, 0).packetize(parsed, 0))
    assert got["type"] == 64
    assert got["restart"] == (40, 0xFFFF)


def test_sequence_numbers_wrap_and_timestamps_are_shared_per_frame() -> None:
    pz = RtpJpegPacketizer(7, 65535, 0xFFFFFFF0)
    packets = pz.packetize(parse_jpeg(build_test_jpeg()), 2_000_000)
    seqs = [struct.unpack(">H", p[2:4])[0] for p in packets]
    assert seqs[:3] == [65535, 0, 1]
    stamps = {struct.unpack(">I", p[4:8])[0] for p in packets}
    assert stamps == {(0xFFFFFFF0 + 2 * 90_000) & 0xFFFFFFFF}  # 2 s at 90 kHz, wrapped
    assert {struct.unpack(">I", p[8:12])[0] for p in packets} == {7}


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"not a jpeg",
        build_test_jpeg(width=641),
        build_test_jpeg(width=2040),
        build_test_jpeg(y_sampling=0x11),
        b"\xff\xd8\xff\xc2\x00\x02",  # progressive
        build_test_jpeg()[:30],  # truncated
    ],
)
def test_unsupported_jpeg_raises_value_error(bad: bytes) -> None:
    with pytest.raises(UnsupportedJpegError):
        parse_jpeg(bad)


def test_pcmu_packets_are_160_bytes_and_continuous() -> None:
    pz = PcmuPacketizer(9, 10, 1000)
    first = pz.packetize(bytes(1025), 0, resync=True)
    second = pz.packetize(bytes(1025), 128_125, resync=False)
    packets = first + second
    assert len(first) == 6 and len(second) == 6  # 65 bytes carried over, 130 left at the end
    assert all(len(p) == 12 + 160 and p[1] == 0 for p in packets)
    stamps = [struct.unpack(">I", p[4:8])[0] for p in packets]
    assert stamps == [1000 + 160 * i for i in range(12)]
    assert [struct.unpack(">H", p[2:4])[0] for p in packets] == list(range(10, 22))


def test_pcmu_resync_drops_remainder_and_jumps() -> None:
    pz = PcmuPacketizer(9, 0, 0)
    pz.packetize(bytes(200), 0, resync=True)  # 40 bytes pending
    packets = pz.packetize(bytes(160), 1_000_000, resync=True)
    assert len(packets) == 1
    assert struct.unpack(">I", packets[0][4:8])[0] == 8000  # 1 s at 8 kHz


# --------------------------------------------------------------- timeline


def test_video_is_monotonic_and_starts_at_zero() -> None:
    tl = StreamTimeline()
    assert tl.video(5000) == 0
    assert tl.video(5040) == 40_000
    assert tl.video(5040) == 40_000 + MIN_VIDEO_STEP_US  # equal stamp still moves forward
    assert tl.video(5030) > 40_000


def test_camera_counter_wrap() -> None:
    tl = StreamTimeline()
    tl.video(0xFFFFFFF0)
    assert tl.video(0x10) == 32_000  # 32 ms later across the 32-bit wrap


def test_new_session_continues_after_last_output() -> None:
    tl = StreamTimeline()
    tl.video(100_000)
    last = tl.video(100_500)
    tl.new_session()
    assert tl.video(7) == last + RECONNECT_GAP_US  # camera clock restarted, timeline did not


def test_audio_follows_sample_clock_and_resyncs_on_drift() -> None:
    tl = StreamTimeline()
    tl.video(1000)
    pts1, resync1 = tl.audio(1000, 1025)
    pts2, resync2 = tl.audio(1140, 1025)  # camera stamps jitter by a few ms
    assert (resync1, resync2) == (True, False)
    assert pts2 == pts1 + 128_125  # exactly one block later
    pts3, resync3 = tl.audio(1140 + 1000, 1025)  # lost blocks: camera jumped ahead
    assert resync3 and pts3 == 1_140_000
    assert AUDIO_RESYNC_US == 250_000
