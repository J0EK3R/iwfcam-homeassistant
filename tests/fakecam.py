"""In-process fake of the camera's UDP service for the tests.

It answers searches, checks the login password, streams small MJPEG frames
fragmented like the real camera (1032-byte chunks, 5-byte trailer) and records
what the client sent. Modelled on ``internal/fakecam`` of the Go bridge.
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
        if self._streamer:
            self._streamer.cancel()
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
        ok = (self.cfg.accept_hashed and text == hashed_password(self.cfg.password)) or (
            self.cfg.accept_plain and text == self.cfg.password
        )
        resp = bytearray(build_login_header(CMD_CONNECT_RESPONSE, 84)) + bytearray(84)
        struct.pack_into("<II", resp, 0x14, 0 if ok else 3, 1 if ok else 0)
        if ok:
            self.client = addr
        proto.transport.sendto(bytes(resp), addr)

    def _on_control(self, proto, rec, addr) -> None:
        if rec.cls == CLASS_HEARTBEAT:
            self.heartbeats += 1
            return
        if rec.cls == CLASS_LOGOUT:
            self.logouts += 1
            return
        if rec.cls == CLASS_TIME_SYNC:
            self.time_syncs += 1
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
