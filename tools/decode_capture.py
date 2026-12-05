#!/usr/bin/env python3
"""Decode the iWFCam "TEG" protocol in a packet capture.

Reads a pcap or pcapng file (Wireshark, tcpdump, PCAPdroid), keeps the UDP
traffic of the camera and prints every search, login and control record in
order, with time, direction, class, sub command and payload. Media records
(video/audio) and ACKs are only counted, heartbeats are hidden unless
``--heartbeats`` is given.

Typical use (switch exactly one setting in the app during the capture)::

    python3 tools/decode_capture.py ir_on.pcapng --camera 192.168.1.50
    python3 tools/decode_capture.py ir_on.pcapng --camera 192.168.1.50 --json > ir_on.json

No third-party packages are needed. Supported link types: Ethernet, raw IPv4
(PCAPdroid), Linux cooked capture v1/v2 and BSD loopback.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import struct
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

# The decoder is usable without Home Assistant: import the protocol package by path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "iwfcam"))

from protocol.control import CLASS_HEARTBEAT, parse_control  # noqa: E402
from protocol.login import parse_login_response  # noqa: E402
from protocol.packet import (  # noqa: E402
    CMD_CONNECT_REQUEST,
    CMD_CONNECT_RESPONSE,
    CMD_SEARCH_REPLY,
    CMD_SEARCH_REQUEST,
    MAGIC_LOGIN,
    MAGIC_SESSION,
    RECORD_ACK,
    RECORD_CONTROL,
    RECORD_CONTROL_RESPONSE,
    RECORD_MEDIA,
    ShortPacketError,
    split_records,
)
from protocol.search import parse_search_reply  # noqa: E402

# Link layer types (pcap LINKTYPE_* values).
LINK_NULL = 0  # BSD loopback: 4-byte address family
LINK_ETHERNET = 1
LINK_RAW = 101  # raw IP (PCAPdroid)
LINK_LINUX_SLL = 113
LINK_IPV4 = 228
LINK_LINUX_SLL2 = 276


@dataclass(slots=True)
class UdpPacket:
    """One UDP datagram from the capture."""

    time: float  # seconds since the epoch
    src: str
    sport: int
    dst: str
    dport: int
    payload: bytes


# ----------------------------------------------------------------- file formats


def read_packets(path: Path) -> Iterator[tuple[float, int, bytes]]:
    """Yield (timestamp, link type, frame) from a pcap or pcapng file."""
    data = path.read_bytes()
    magic = data[:4]
    if magic == b"\x0a\x0d\x0d\x0a":
        yield from _read_pcapng(data)
    elif magic in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        yield from _read_pcap(data)
    else:
        raise ValueError(f"{path}: neither pcap nor pcapng")


def _read_pcap(data: bytes) -> Iterator[tuple[float, int, bytes]]:
    """Classic pcap: 24-byte header, then 16-byte record headers."""
    little = data[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1")
    nano = data[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    e = "<" if little else ">"
    linktype = struct.unpack_from(e + "I", data, 20)[0] & 0x0FFFFFFF
    pos = 24
    while pos + 16 <= len(data):
        sec, frac, incl, _orig = struct.unpack_from(e + "IIII", data, pos)
        pos += 16
        frame = data[pos : pos + incl]
        pos += incl
        yield sec + frac / (1e9 if nano else 1e6), linktype, frame


def _read_pcapng(data: bytes) -> Iterator[tuple[float, int, bytes]]:
    """pcapng: section header, interface descriptions, (enhanced) packet blocks."""
    pos = 0
    e = "<"
    interfaces: list[tuple[int, float]] = []  # (link type, timestamp resolution)
    while pos + 12 <= len(data):
        btype = struct.unpack_from(e + "I", data, pos)[0]
        if btype == 0x0A0D0D0A:  # section header: byte order magic decides
            e = "<" if data[pos + 8 : pos + 12] == b"\x4d\x3c\x2b\x1a" else ">"
            interfaces = []
        blen = struct.unpack_from(e + "I", data, pos + 4)[0]
        if blen < 12 or pos + blen > len(data):
            break
        body = data[pos + 8 : pos + blen - 4]
        if btype == 1:  # interface description
            linktype = struct.unpack_from(e + "H", body, 0)[0]
            interfaces.append((linktype, _if_tsresol(body[8:], e)))
        elif btype == 6:  # enhanced packet block
            ifid, ts_hi, ts_lo, incl = struct.unpack_from(e + "IIII", body, 0)
            linktype, resol = interfaces[ifid] if ifid < len(interfaces) else (LINK_ETHERNET, 1e-6)
            yield ((ts_hi << 32) | ts_lo) * resol, linktype, body[20 : 20 + incl]
        elif btype == 3:  # simple packet block (no timestamp)
            linktype = interfaces[0][0] if interfaces else LINK_ETHERNET
            yield 0.0, linktype, body[4:]
        pos += blen


def _if_tsresol(options: bytes, e: str) -> float:
    """Timestamp resolution from the if_tsresol option (default microseconds)."""
    pos = 0
    while pos + 4 <= len(options):
        code, length = struct.unpack_from(e + "HH", options, pos)
        if code == 0:
            break
        if code == 9 and length >= 1:  # if_tsresol
            v = options[pos + 4]
            return 2.0 ** -(v & 0x7F) if v & 0x80 else 10.0 ** -v
        pos += 4 + ((length + 3) & ~3)
    return 1e-6


# ------------------------------------------------------------------- IP / UDP


def udp_packets(path: Path) -> Iterator[UdpPacket]:
    """Yield the IPv4/UDP datagrams of a capture (no IP fragment reassembly)."""
    for ts, linktype, frame in read_packets(path):
        ip = _ip_payload(linktype, frame)
        if ip is None or len(ip) < 20 or ip[0] >> 4 != 4 or ip[9] != 17:
            continue
        if struct.unpack_from(">H", ip, 6)[0] & 0x3FFF:  # MF flag or offset: fragment
            continue
        ihl = (ip[0] & 0x0F) * 4
        udp = ip[ihl:]
        if len(udp) < 8:
            continue
        sport, dport, ulen = struct.unpack_from(">HHH", udp, 0)
        yield UdpPacket(
            ts,
            str(ipaddress.IPv4Address(ip[12:16])),
            sport,
            str(ipaddress.IPv4Address(ip[16:20])),
            dport,
            bytes(udp[8:ulen]) if ulen >= 8 else bytes(udp[8:]),
        )


def _ip_payload(linktype: int, frame: bytes) -> bytes | None:
    """Strip the link layer header; return the IPv4 packet or None."""
    if linktype == LINK_ETHERNET:
        pos, ethertype = 14, struct.unpack_from(">H", frame, 12)[0] if len(frame) >= 14 else 0
        while ethertype == 0x8100 and len(frame) >= pos + 4:  # VLAN tags
            ethertype = struct.unpack_from(">H", frame, pos + 2)[0]
            pos += 4
        return frame[pos:] if ethertype == 0x0800 else None
    if linktype in (LINK_RAW, LINK_IPV4):
        return frame
    if linktype == LINK_LINUX_SLL:
        return frame[16:] if len(frame) >= 16 and frame[14:16] == b"\x08\x00" else None
    if linktype == LINK_LINUX_SLL2:
        return frame[20:] if len(frame) >= 20 and frame[0:2] == b"\x08\x00" else None
    if linktype == LINK_NULL:
        return frame[4:]
    return None


# --------------------------------------------------------------------- decode


def printable(data: bytes) -> str:
    """Bytes as text, non-printable characters as dots."""
    return "".join(chr(b) if 32 <= b < 127 else "." for b in data)


def decode(packets: list[UdpPacket], camera: str | None, heartbeats: bool) -> tuple[list[dict], Counter]:
    """Turn the TEG datagrams into a list of event dicts plus media counters."""
    events: list[dict] = []
    counts: Counter = Counter()
    t0 = packets[0].time if packets else 0.0
    for p in packets:
        if camera and camera not in (p.src, p.dst):
            continue
        if p.payload[:4] not in (MAGIC_LOGIN, MAGIC_SESSION):
            continue
        # Direction: the camera is the configured address, or the side using port 10104.
        from_cam = p.src == camera if camera else p.sport == 10104
        base = {
            "t": round(p.time - t0, 3),
            "dir": "cam->app" if from_cam else "app->cam",
            "src": f"{p.src}:{p.sport}",
            "dst": f"{p.dst}:{p.dport}",
        }
        if p.payload[:4] == MAGIC_LOGIN:
            events.append(base | _decode_login_layer(p.payload))
            continue
        for rec in split_records(p.payload):
            if rec.type in (RECORD_CONTROL, RECORD_CONTROL_RESPONSE):
                try:
                    c = parse_control(rec.type, rec.raw)
                except ShortPacketError:
                    counts["bad control"] += 1
                    continue
                if c.cls == CLASS_HEARTBEAT and not heartbeats:
                    counts["heartbeat"] += 1
                    continue
                events.append(
                    base
                    | {
                        "kind": "control" if rec.type == RECORD_CONTROL else "answer",
                        "session": c.session,
                        "class": f"0x{c.cls:x}",
                        "sub": f"0x{c.sub:x}",
                        "len": len(c.payload),
                        "hex": c.payload.hex(" "),
                        "text": printable(c.payload),
                    }
                )
            elif rec.type == RECORD_MEDIA:
                counts["media " + base["dir"]] += 1
            elif rec.type == RECORD_ACK:
                counts["ack " + base["dir"]] += 1
            else:
                counts[f"record type {rec.type}"] += 1
    return events, counts


def _decode_login_layer(dg: bytes) -> dict:
    """Describe a "1TEG" datagram (search or login)."""
    cmd = struct.unpack_from("<H", dg, 4)[0] if len(dg) >= 6 else -1
    if cmd == CMD_SEARCH_REQUEST:
        return {"kind": "search request"}
    if cmd == CMD_SEARCH_REPLY:
        try:
            info = parse_search_reply(dg)
            return {"kind": "search reply", "uid": info.uid, "ip": info.ip, "session_port": info.port}
        except ShortPacketError:
            return {"kind": "search reply (bad)"}
    if cmd == CMD_CONNECT_REQUEST:
        # The password field is not printed: it is the (hashed) camera password.
        return {"kind": "login request", "hex": dg[:0x20].hex(" ") + " <password hidden>"}
    if cmd == CMD_CONNECT_RESPONSE:
        try:
            r = parse_login_response(dg)
            return {"kind": "login response", "result": r.result, "session": r.session}
        except ShortPacketError:
            return {"kind": "login response (bad)"}
    return {"kind": f"1TEG cmd 0x{cmd:x}", "hex": dg.hex(" ")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("capture", type=Path, help="pcap or pcapng file")
    ap.add_argument("--camera", help="IP address of the camera (recommended)")
    ap.add_argument("--heartbeats", action="store_true", help="also show heartbeat records")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)

    packets = sorted(udp_packets(args.capture), key=lambda p: p.time)
    events, counts = decode(packets, args.camera, args.heartbeats)
    if args.json:
        json.dump({"events": events, "counts": dict(counts)}, sys.stdout, indent=1)
        print()
        return 0
    for ev in events:
        head = f"{ev['t']:9.3f}  {ev['dir']}  {ev['kind']:<15}"
        if ev["kind"] in ("control", "answer"):
            print(f"{head} class={ev['class']:<6} sub={ev['sub']:<6} len={ev['len']:<4} {ev['hex']}")
            if ev["len"]:
                print(f"{'':>45}text: {ev['text']}")
        else:
            rest = {k: v for k, v in ev.items() if k not in ("t", "dir", "kind", "src", "dst")}
            print(f"{head} {rest if rest else ''}")
    print("\ncounts:", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "-")
    return 0


if __name__ == "__main__":
    sys.exit(main())
