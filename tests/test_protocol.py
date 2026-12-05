"""Unit tests of the packet codecs (no network)."""

from __future__ import annotations

import struct

import pytest

from custom_components.iwfcam.protocol.control import (
    build_control,
    build_heartbeat,
    build_live,
    build_time_sync,
    parse_control,
)
from custom_components.iwfcam.protocol.login import (
    AuthError,
    SessionsFullError,
    build_login_request,
    parse_login_response,
    result_error,
)
from custom_components.iwfcam.protocol.media import (
    BadJpegError,
    FrameHeader,
    Reassembler,
    VideoFragment,
    build_acks,
    parse_media,
    strip_jpeg_trailer,
)
from custom_components.iwfcam.protocol.packet import (
    RECORD_CONTROL,
    ShortPacketError,
    build_record,
    split_records,
)
from custom_components.iwfcam.protocol.password import (
    PasswordTooLongError,
    hashed_password,
    password_field,
)
from custom_components.iwfcam.protocol.search import build_search_request, parse_search_reply


@pytest.mark.parametrize(
    ("password", "expected"),
    [
        # Test vectors from docs/protocol.md of the bridge (checked on a real camera).
        ("8888", "\t9e8040834b3a"),
        ("", "\t0"),
        ("admin", "\t355762e276c5"),
        ("123456", "\t9dd9ecfba905"),
        ("Esn8110!@#$", "\ta922206711a3"),
    ],
)
def test_hashed_password(password: str, expected: str) -> None:
    assert hashed_password(password) == expected


def test_password_field() -> None:
    assert password_field("8888", False) == b"8888" + b"\x00" * 12
    assert password_field("8888", True) == b"\t9e8040834b3a" + b"\x00" * 3
    with pytest.raises(PasswordTooLongError):
        password_field("x" * 16, False)


def test_search_request() -> None:
    req = build_search_request()
    assert len(req) == 20
    assert req[:4] == b"1TEG"
    assert struct.unpack_from("<HHI", req, 4) == (0x0B, 12, 1)


def test_parse_search_reply() -> None:
    item = bytearray(60)
    struct.pack_into("<III", item, 0, 0x200, 7, 9)
    struct.pack_into(">H", item, 0x12, 32100)
    item[0x14:0x18] = bytes([192, 168, 1, 50])
    item[0x18:0x1D] = b"BH1XY"
    struct.pack_into(">H", item, 0x38, 80)
    item[0x3A] = 1
    dg = b"1TEG" + struct.pack("<HHII", 0x0C, 0x44, 1, 1) + bytes(item)
    info = parse_search_reply(dg)
    assert (info.id1, info.id2, info.port, info.ip, info.uid, info.http_port, info.hash_level) == (
        7, 9, 32100, "192.168.1.50", "BH1XY", 80, 1,
    )
    with pytest.raises(ShortPacketError):
        parse_search_reply(dg[:40])


def test_login_request_layout() -> None:
    req = build_login_request(
        id1=1, id2=2, local_ip="192.168.1.10", local_port=0x1234, password=password_field("8888", True)
    )
    assert len(req) == 48
    assert struct.unpack_from("<HH", req, 4) == (0x0D, 40)
    assert struct.unpack_from("<III", req, 8) == (0, 1, 2)
    assert req[0x1A:0x1C] == b"\x12\x34"  # big endian port
    assert req[0x1C:0x20] == bytes([192, 168, 1, 10])
    assert req[0x20:0x2D] == b"\t9e8040834b3a"


def test_login_response() -> None:
    dg = bytearray(b"1TEG" + struct.pack("<HH", 0x0E, 84) + bytes(84))
    struct.pack_into("<II", dg, 0x14, 0, 3)
    resp = parse_login_response(bytes(dg))
    assert (resp.result, resp.session) == (0, 3)
    assert result_error(0) is None
    assert isinstance(result_error(3), AuthError)
    assert isinstance(result_error(2), SessionsFullError)


def test_records_and_controls() -> None:
    live = build_live(3, 1)
    hb = build_heartbeat(3, 7)
    recs = split_records(live + hb + b"2TEG\x01\x00\xff\x00")  # last one truncated
    assert [r.type for r in recs] == [RECORD_CONTROL, RECORD_CONTROL]
    rec = parse_control(recs[0].type, recs[0].raw)
    assert (rec.session, rec.cls, rec.sub, rec.payload) == (3, 0, 1, struct.pack("<II", 0, 1))
    rec = parse_control(recs[1].type, recs[1].raw)
    assert (rec.cls, rec.sub, rec.payload) == (2, 0, struct.pack("<IHH", 0, 7, 0))
    ts = parse_control(RECORD_CONTROL, build_time_sync(1, 1_700_000_000))
    assert (ts.cls, ts.sub, len(ts.payload)) == (0x15, 2, 32)
    assert struct.unpack_from("<I", ts.payload, 24)[0] == 1_700_000_000
    raw = build_control(1, 0x20, 5, b"\x01\x02")
    assert parse_control(1, raw).payload == b"\x01\x02"


def test_acks() -> None:
    acks, counter = build_acks(2, 255, [5, 6])
    assert counter == 0  # wraps
    assert len(acks) == 1
    a = acks[0]
    assert a[:4] == b"2TEG" and struct.unpack_from("<H", a, 4)[0] == 4
    assert a[0x0F] == 2
    assert a[0x10:0x18] == b"\x01\x02\x00\x00\x05\x00\xff\xff"
    many, _ = build_acks(2, 0, list(range(300)))
    assert len(many) == 2


def test_strip_jpeg_trailer() -> None:
    jpeg = b"\xff\xd8abc\xff\xd9"
    assert strip_jpeg_trailer(jpeg + b"\x00" + struct.pack("<I", len(jpeg))) == jpeg
    assert strip_jpeg_trailer(jpeg) == jpeg
    with pytest.raises(BadJpegError):
        strip_jpeg_trailer(b"nojpegdata")


def _video(frame_id: int, idx: int, data: bytes, header: tuple[int, int] | None = None) -> bytes:
    body = struct.pack("<IHHHHI", 1, 1, 0, frame_id, idx, len(data))
    if header:
        body += struct.pack("<IIHHI", header[0], header[1], 640, 480, 0)
    return build_record(3, body + data)


def test_reassembly_out_of_order() -> None:
    r = Reassembler()
    payload = bytes(range(200)) * 10  # 2000 bytes -> 2 fragments
    f1 = parse_media(_video(9, 1, payload[1032:]))
    f0 = parse_media(_video(9, 0, payload[:1032], (len(payload), 2)))
    assert r.add(f1, 0.0) is None
    frame = r.add(f0, 0.1)
    assert frame is not None and frame.payload == payload and frame.header.width == 640
    # A late duplicate of a completed frame is ignored.
    assert r.add(f0, 0.2) is None


def test_reassembly_timeout_and_supersede() -> None:
    r = Reassembler()
    hdr = FrameHeader(2000, 2, 640, 480, 0)
    r.add(VideoFragment(1, 0, hdr, b"a" * 1032), 0.0)
    r.expire(5.0)
    assert r.stats.frames_dropped == 1
    # An unfinished older frame is dropped when a newer one completes.
    r.add(VideoFragment(2, 0, hdr, b"a" * 1032), 6.0)
    r.add(VideoFragment(3, 0, FrameHeader(4, 1, 1, 1, 0), b"abcd"), 6.0)
    assert r.stats.frames_dropped == 2
    assert r.stats.frames_ok == 1
