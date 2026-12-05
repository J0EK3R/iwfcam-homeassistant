"""Tests of tools/decode_capture.py with synthetic pcap and pcapng files."""

from __future__ import annotations

import importlib.util
import struct
import sys
from pathlib import Path

from custom_components.iwfcam.protocol.control import build_control, build_heartbeat, build_live
from custom_components.iwfcam.protocol.packet import RECORD_CONTROL_RESPONSE, build_record
from custom_components.iwfcam.protocol.search import build_search_request

_SPEC = importlib.util.spec_from_file_location(
    "decode_capture", Path(__file__).resolve().parent.parent / "tools" / "decode_capture.py"
)
decode_capture = importlib.util.module_from_spec(_SPEC)
sys.modules["decode_capture"] = decode_capture  # dataclasses need the module registered
_SPEC.loader.exec_module(decode_capture)

CAM = "192.168.1.50"
APP = "192.168.1.20"


def _ip_udp(src: str, sport: int, dst: str, dport: int, payload: bytes) -> bytes:
    """IPv4 + UDP headers (checksums are not checked by the decoder)."""
    udp = struct.pack(">HHHH", sport, dport, 8 + len(payload), 0) + payload
    ip = struct.pack(
        ">BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
        bytes(map(int, src.split("."))), bytes(map(int, dst.split("."))),
    )
    return ip + udp


def _datagrams() -> list[tuple[str, int, str, int, bytes]]:
    answer = build_record(RECORD_CONTROL_RESPONSE, build_control(1, 0x30, 2, b"\x01")[8:])
    return [
        (APP, 5000, CAM, 10104, build_search_request()),
        (APP, 5000, CAM, 32000, build_live(1, 1)),
        (APP, 5000, CAM, 32000, build_heartbeat(1, 1)),
        (APP, 5000, CAM, 32000, build_control(1, 0x30, 1, b"IR\x00\x01")),
        (CAM, 32000, APP, 5000, answer),
    ]


def _write_pcap(path: Path) -> None:
    out = bytearray(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
    for i, (s, sp, d, dp, pl) in enumerate(_datagrams()):
        frame = b"\x00" * 12 + b"\x08\x00" + _ip_udp(s, sp, d, dp, pl)  # Ethernet
        out += struct.pack("<IIII", 1000 + i, 0, len(frame), len(frame)) + frame
    path.write_bytes(bytes(out))


def _block(btype: int, body: bytes) -> bytes:
    body += b"\x00" * (-len(body) % 4)
    return struct.pack("<II", btype, len(body) + 12) + body + struct.pack("<I", len(body) + 12)


def _write_pcapng(path: Path) -> None:
    out = bytearray(_block(0x0A0D0D0A, b"\x4d\x3c\x2b\x1a" + struct.pack("<HHq", 1, 0, -1)))
    out += _block(1, struct.pack("<HHI", 101, 0, 65535))  # raw IPv4 like PCAPdroid
    for i, (s, sp, d, dp, pl) in enumerate(_datagrams()):
        pkt = _ip_udp(s, sp, d, dp, pl)
        ts = (1000 + i) * 1_000_000
        out += _block(6, struct.pack("<IIIII", 0, ts >> 32, ts & 0xFFFFFFFF, len(pkt), len(pkt)) + pkt)
    path.write_bytes(bytes(out))


def _check(path: Path) -> None:
    packets = sorted(decode_capture.udp_packets(path), key=lambda p: p.time)
    events, counts = decode_capture.decode(packets, CAM, heartbeats=False)
    kinds = [e["kind"] for e in events]
    assert kinds == ["search request", "control", "control", "answer"]
    assert events[2]["class"] == "0x30" and events[2]["text"] == "IR.."
    assert events[3]["dir"] == "cam->app"
    assert counts["heartbeat"] == 1


def test_pcap(tmp_path: Path) -> None:
    p = tmp_path / "x.pcap"
    _write_pcap(p)
    _check(p)


def test_pcapng(tmp_path: Path, capsys) -> None:
    p = tmp_path / "x.pcapng"
    _write_pcapng(p)
    _check(p)
    assert decode_capture.main([str(p), "--camera", CAM]) == 0
    assert "class=0x30" in capsys.readouterr().out
