"""In-process fake of the camera's UDP service for the tests.

It answers searches, checks the login password, streams small MJPEG frames
fragmented like the real camera (1032-byte chunks, 5-byte trailer) and records
what the client sent. Modelled on ``internal/fakecam`` of the Go bridge.

It also plays the status records of a real camera: after the time sync it pushes
device info, Wi-Fi list and battery, then the battery push repeats; the three
status reads are answered with type 1 records. All values are made up
(documentation addresses, ``TestNet-*`` network names).
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass, field

from custom_components.iwfcam.protocol.control import (
    CLASS_HEARTBEAT,
    CLASS_LIVE,
    CLASS_LOGOUT,
    CLASS_TIME_SYNC,
    SUB_LIVE,
    build_control,
    parse_control,
)
from custom_components.iwfcam.protocol.packet import (
    CMD_CONNECT_REQUEST,
    CMD_CONNECT_RESPONSE,
    CMD_SEARCH_REPLY,
    CMD_SEARCH_REQUEST,
    MAGIC_LOGIN,
    RECORD_ACK,
    RECORD_CONTROL,
    RECORD_CONTROL_RESPONSE,
    RECORD_MEDIA,
    build_login_header,
    build_record,
    split_records,
)
from custom_components.iwfcam.protocol.password import hashed_password
from custom_components.iwfcam.protocol.status import STATUS_READS


def battery_push(percent: int = 100, charging: bool = True, millivolt: int = 4712, report: int = 16) -> bytes:
    """Payload of a class 0xd / sub 9 battery push (20 bytes)."""
    value = percent | (0x100 if charging else 0)
    return struct.pack("<IIIII", 0, 0, report, value, millivolt)


def power_config(percent: int = 100, millivolt: int = 4712, idle: int = 15, sleep: bool = False) -> bytes:
    """Payload of the class 0x22 / sub 0 answer (88 bytes). Bit 2 of the flags is always set."""
    payload = bytearray(88)
    payload[2] = percent
    struct.pack_into("<HHI", payload, 4, millivolt, idle, 4 | (1 if sleep else 0))
    return bytes(payload)


def wifi_record(entries: list[tuple[str, int, bool]] | None = None, declared: int | None = None) -> bytes:
    """Payload of the class 0xe / sub 2 answer: 12 byte header + 36 byte entries.

    ``entries`` are (network name, signal %, connected flag). ``declared``
    overrides the entry count in the header (a real camera says 7 for 6 entries).
    """
    if entries is None:
        entries = [
            ("TestNet-A", 95, True),
            ("TestNet-A", 46, True),
            ("TestNet-A", 42, True),
            ("TestNet-B", 95, False),
            ("TestNet-B", 46, False),
            ("TestNet-B", 46, False),
        ]
    head = struct.pack("<I4sI", 3, bytes([192, 0, 2, 10]), len(entries) if declared is None else declared)
    body = b""
    for name, signal, connected in entries:
        entry = bytearray(36)
        entry[: len(name)] = name.encode()
        entry[0x22] = signal
        entry[0x23] = 1 if connected else 0
        body += bytes(entry)
    return head + body


def device_info_record(hardware: tuple[int, ...] = (1, 2, 0, 0), firmware: tuple[int, ...] = (1, 5, 12, 0)) -> bytes:
    """Payload of the class 0x1a / sub 0 answer (132 bytes) with the version bytes."""
    payload = bytearray(132)
    payload[:4] = b"Cam1"
    payload[0x3C:0x40] = bytes(hardware)
    payload[0x40:0x44] = bytes(firmware)
    return bytes(payload)


# A tiny but structurally valid JPEG (SOI ... EOI); the client only checks markers.
FAKE_JPEG = b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + bytes(
    range(256)
) * 12 + b"\xff\xd9"


@dataclass
class FakeCamConfig:
    uid: str = "BH1-FAKE-0001"
    password: str = "secret"
    accept_hashed: bool = True
    accept_plain: bool = True
    frame_period: float = 0.02
    chunk: int = 1032
    # Answer for an unknown command (class, sub) -> payload of a type 2 record.
    replies: dict[tuple[int, int], bytes] = field(default_factory=dict)
    # Status values reported by the camera (change them while a test runs).
    percent: int = 100
    charging: bool = True
    millivolt: int = 4712
    sleep_enabled: bool = False
    # Seconds between battery pushes; 0 (default) = no unprompted status records,
    # so tests that count control records stay exact. The real camera uses ~2 s.
    push_period: float = 0.0
    sessions_full: bool = False  # answer every login with "no free session slot"


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, handler) -> None:
        self.handler = handler
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        self.handler(self, data, addr)


class FakeCam:
    """Fake camera on 127.0.0.1 with ephemeral search and session ports."""

    def __init__(self, cfg: FakeCamConfig | None = None) -> None:
        self.cfg = cfg or FakeCamConfig()
        self.search: _Proto | None = None
        self.session: _Proto | None = None
        self.info: _Proto | None = None  # UDP 17900 device info service
        self.mac = bytes([0xC8, 0x47, 0x8C, 0x00, 0x00, 0x01])
        self.client: tuple[str, int] | None = None
        self.live_mask = 0
        self.frame_id = 0
        self._streamer: asyncio.Task | None = None
        # Observations for the tests.
        self.logins = 0
        self.passwords: list[bytes] = []
        self.heartbeats = 0
        self.time_syncs = 0
        self.live_masks: list[int] = []
        self.ack_items = 0
        self.raw_commands: list[tuple[int, int, bytes]] = []
        self.logouts = 0
        self.status_requests: list[tuple[int, int]] = []  # status reads received
        self._pusher: asyncio.Task | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        _, self.search = await loop.create_datagram_endpoint(
            lambda: _Proto(self._on_search), local_addr=("127.0.0.1", 0)
        )
        _, self.session = await loop.create_datagram_endpoint(
            lambda: _Proto(self._on_session), local_addr=("127.0.0.1", 0)
        )
        _, self.info = await loop.create_datagram_endpoint(
            lambda: _Proto(self._on_info), local_addr=("127.0.0.1", 0)
        )

    async def stop(self) -> None:
        for task in (self._streamer, self._pusher):
            if task:
                task.cancel()
        for p in (self.search, self.session, self.info):
            if p and p.transport:
                p.transport.close()

    @property
    def search_port(self) -> int:
        return self.search.transport.get_extra_info("sockname")[1]

    @property
    def info_port(self) -> int:
        return self.info.transport.get_extra_info("sockname")[1]

    def _on_info(self, proto, data, addr) -> None:
        """Answer a UDP 17900 request with a 240-byte device info record."""
        if len(data) != 8 or data[4] != 8:
            return
        rec = bytearray(240)
        rec[0] = 5
        rec[2] = data[2]  # echo the sequence number
        struct.pack_into("<I", rec, 4, 240)
        rec[0x14:0x18] = bytes([127, 0, 0, 1])
        rec[0x18:0x1C] = bytes([255, 255, 255, 0])
        rec[0x24:0x2A] = self.mac
        rec[0x2C:0x3A] = b"1.5.12 A BH&C,"
        uid = self.cfg.uid.encode()
        rec[0xBC : 0xBC + len(uid)] = uid
        proto.transport.sendto(bytes(rec), addr)

    @property
    def session_port(self) -> int:
        return self.session.transport.get_extra_info("sockname")[1]

    # ----------------------------------------------------------------- search

    def _on_search(self, proto, data, addr) -> None:
        if len(data) < 8 or data[:4] != MAGIC_LOGIN or struct.unpack_from("<H", data, 4)[0] != CMD_SEARCH_REQUEST:
            return
        item = bytearray(60)
        struct.pack_into("<III", item, 0, 0x200, 0, 0)
        struct.pack_into(">H", item, 0x12, self.session_port)
        item[0x14:0x18] = bytes([127, 0, 0, 1])
        uid = self.cfg.uid.encode()
        item[0x18 : 0x18 + len(uid)] = uid
        item[0x3A] = 1
        reply = build_login_header(CMD_SEARCH_REPLY, 0x44) + struct.pack("<II", 1, 1) + item
        proto.transport.sendto(bytes(reply), addr)

    # ---------------------------------------------------------------- session

    def _on_session(self, proto, data, addr) -> None:
        if data[:4] == MAGIC_LOGIN and struct.unpack_from("<H", data, 4)[0] == CMD_CONNECT_REQUEST:
            self._on_login(proto, data, addr)
            return
        for rec in split_records(data):
            if rec.type == RECORD_ACK:
                self.ack_items += rec.raw[0x0F]
            elif rec.type == RECORD_CONTROL:
                self._on_control(proto, parse_control(rec.type, rec.raw), addr)

    def _on_login(self, proto, data, addr) -> None:
        self.logins += 1
        field_ = data[0x20:0x30]
        self.passwords.append(field_)
        text = field_.rstrip(b"\x00").decode()
        password_ok = (self.cfg.accept_hashed and text == hashed_password(self.cfg.password)) or (
            self.cfg.accept_plain and text == self.cfg.password
        )
        ok = password_ok and not self.cfg.sessions_full
        resp = bytearray(build_login_header(CMD_CONNECT_RESPONSE, 84)) + bytearray(84)
        result = 2 if self.cfg.sessions_full else 3  # 2 = all slots in use, 3 = wrong password
        struct.pack_into("<II", resp, 0x14, 0 if ok else result, 1 if ok else 0)
        if ok:
            self.client = addr
        proto.transport.sendto(bytes(resp), addr)

    def _on_control(self, proto, rec, addr) -> None:
        if rec.cls == CLASS_HEARTBEAT:
            self.heartbeats += 1
            return
        if rec.cls == CLASS_LOGOUT:
            self.logouts += 1
            if self._pusher is not None:
                self._pusher.cancel()
                self._pusher = None
            return
        if rec.cls == CLASS_TIME_SYNC:
            self.time_syncs += 1
            if self.cfg.push_period > 0 and self._pusher is None:
                self._pusher = asyncio.get_running_loop().create_task(self._push_status(proto))
            return
        if (rec.cls, rec.sub) in STATUS_READS:
            self.status_requests.append((rec.cls, rec.sub))
            # A payload given in cfg.replies overrides the generated status.
            payload = self.cfg.replies.get((rec.cls, rec.sub))
            if payload is None:
                payload = self._status_payload(rec.cls, rec.sub)
            self._send_control(proto, rec.cls, rec.sub, payload)
            return
        if rec.cls == CLASS_LIVE and rec.sub == SUB_LIVE:
            mask = struct.unpack_from("<I", rec.payload, 4)[0]
            self.live_masks.append(mask)
            self.live_mask = mask
            if mask and self._streamer is None:
                self._streamer = asyncio.get_running_loop().create_task(self._stream(proto))
            elif not mask and self._streamer is not None:
                self._streamer.cancel()
                self._streamer = None
            return
        self.raw_commands.append((rec.cls, rec.sub, rec.payload))
        reply = self.cfg.replies.get((rec.cls, rec.sub))
        if reply is not None:
            body = build_control(rec.session, rec.cls, rec.sub, reply)[8:]
            proto.transport.sendto(build_record(RECORD_CONTROL_RESPONSE, body), addr)

    def _status_payload(self, cls: int, sub: int) -> bytes:
        """Payload of the status record (cls, sub) built from the configured values."""
        if (cls, sub) == (0x22, 0):
            return power_config(self.cfg.percent, self.cfg.millivolt, sleep=self.cfg.sleep_enabled)
        if (cls, sub) == (0xE, 2):
            return wifi_record()
        if (cls, sub) == (0x1A, 0):
            return device_info_record()
        return battery_push(self.cfg.percent, self.cfg.charging, self.cfg.millivolt)

    def _send_control(self, proto, cls: int, sub: int, payload: bytes) -> None:
        """Send a type 1 control record to the logged-in client."""
        body = build_control(0, cls, sub, payload)[8:]
        if self.client is not None:
            proto.transport.sendto(build_record(RECORD_CONTROL, body), self.client)

    async def _push_status(self, proto) -> None:
        """Push device info, Wi-Fi list and battery after login, then the battery repeatedly."""
        for cls, sub in ((0x1A, 0), (0xE, 2)):
            self._send_control(proto, cls, sub, self._status_payload(cls, sub))
        while True:
            self._send_control(proto, 0xD, 9, self._status_payload(0xD, 9))
            await asyncio.sleep(self.cfg.push_period)

    async def _stream(self, proto) -> None:
        """Send FAKE_JPEG frames, fragmented like the real camera."""
        payload = FAKE_JPEG + b"\x00" + struct.pack("<I", len(FAKE_JPEG))  # 5-byte trailer
        chunk = self.cfg.chunk
        parts = [payload[i : i + chunk] for i in range(0, len(payload), chunk)]
        while True:
            self.frame_id = (self.frame_id + 1) & 0xFFFF
            for idx, part in enumerate(parts):
                body = struct.pack("<IHHHHI", 1, 1, 0, self.frame_id, idx, len(part))
                if idx == 0:
                    body += struct.pack("<IIHHI", len(payload), len(parts), 640, 480, 1000)
                proto.transport.sendto(build_record(RECORD_MEDIA, body + part), self.client)
            await asyncio.sleep(self.cfg.frame_period)
