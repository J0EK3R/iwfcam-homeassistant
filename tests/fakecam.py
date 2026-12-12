"""In-process fake of the camera's UDP service for the tests.

It answers searches, checks the login password, streams small MJPEG frames
fragmented like the real camera (1032-byte chunks, 5-byte trailer) and records
what the client sent. Modelled on ``internal/fakecam`` of the Go bridge.

It also plays the status records of a real camera: after the time sync it pushes
device info, Wi-Fi list and battery, then the battery push repeats; the status
reads are answered with type 1 records.

It also models the settings of the camera: night vision, status LED, flip and
mirror counters, brightness and contrast. A settings command is acknowledged
with an empty type 2 record of its class (sub 0) and, for class 0x13, followed
by a pushed settings record (0x13 / 1). A live request is answered with the
stream parameters (0x0 / 8|mask). All values are made up (documentation
addresses, ``TestNet-*`` network names).

The login password is enforced against ``FakeCam.password`` and can be changed with the
class 0x12 / sub 1 command (68 byte plain text payload, acknowledged with ``0x12 / 0``).
"""

from __future__ import annotations

import asyncio
import random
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


def settings_record(
    ir: bool = False, led_off: bool = False, ir_mode: int = 0, ir_words: tuple[int, int, int] = (0, 0, 0)
) -> bytes:
    """Payload of the class 0x13 / sub 1 settings record (40 bytes) with the night-vision schedule."""
    payload = bytearray(40)
    struct.pack_into("<HHI", payload, 0x08, int(ir), int(ir), 0x09 | (0x10 if led_off else 0))
    struct.pack_into("<IIII", payload, 0x14, ir_mode, *ir_words)
    return bytes(payload)


# --- SD card (class 0x0f) -----------------------------------------------------------------
# The same golden vectors as the Go tests of the bridge (internal/protocol/vectors_test.go).
SAMPLE_FILES = [
    # (name, start, end, size): six 180 second clips of the documented sample list
    ("2026-12-09_08-20-13.avi", 1796804414, 1796804594, 45311),
    ("2026-12-09_08-23-14.avi", 1796804595, 1796804775, 45636),
    ("2026-12-09_08-26-15.avi", 1796804776, 1796804956, 44980),
    ("2026-12-09_08-29-15.avi", 1796804957, 1796805137, 45102),
    ("2026-12-09_08-32-15.avi", 1796805138, 1796805318, 45377),
    ("2026-12-09_08-35-15.avi", 1796805319, 1796805499, 45220),
]


def fake_file(name: str, size: int, riff: int | None = None) -> bytes:
    """Deterministic fake recording: an AVI header with the RIFF size (size - 8 unless given), then a pattern."""
    data = bytearray((i * 7 + len(name)) & 0xFF for i in range(size))
    if size >= 12:
        data[:4] = b"RIFF"
        data[4:8] = struct.pack("<I", size - 8 if riff is None else riff)
        data[8:12] = b"AVI "
    return bytes(data)


def sd_config_record(
    *,
    status: int = 0,
    mode: int = 2,
    clip: int = 3,
    voice: bool = True,
    loop: bool = True,
    size: int = 30434,
    free: int = 29315,
    schedule: tuple[int, ...] | None = None,
) -> bytes:
    """Payload of the class 0x0f / sub 0 record (120 bytes); a camera without card has size = free = 0."""
    payload = bytearray(120)
    struct.pack_into("<IIIHHI", payload, 0, 1, status, mode, 640, 480, clip)
    payload[0x14], payload[0x15] = int(voice), int(loop)
    words = schedule if schedule is not None else (0xFFFFFFFF,) * 21
    struct.pack_into("<21I", payload, 0x1C, *words)
    struct.pack_into("<ii", payload, 0x70, size, free)
    return bytes(payload)


def sd_list_payload(files=SAMPLE_FILES) -> bytes:
    """Payload of the class 0x0f / sub 2 reply: 12 byte header, 108 byte entries, 8 pad bytes."""
    out = bytearray(struct.pack("<III", len(files), 1, 1))
    for name, start, end, size in files:
        entry = bytearray(108)
        entry[: len(name)] = name.encode()
        for k in range(0x24, 0x48, 4):  # firmware-internal pointers the client ignores
            struct.pack_into("<I", entry, k, 0x20123450 + k)
        entry[0x48 : 0x48 + 13] = b"1:/recdata.db"
        struct.pack_into("<III", entry, 0x60, start, end, size)
        out += entry
    return bytes(out) + bytes(8)


def reliable_frame(msg: int, datagram: bytes, index: int, size: int = 0x408, *, session: int = 1) -> bytes:
    """Fragment ``index`` (of ``size`` payload bytes) of a control datagram as a type 3 frame.

    Layout: the session id of the connection, subtype 0x00030001, pktid = message id | index << 16,
    length of this fragment, fragment count, reserved 0, total length (repeated on every fragment), payload.
    """
    count = -(-len(datagram) // size)
    chunk = datagram[index * size : (index + 1) * size]
    body = struct.pack("<7I", session, 0x00030001, msg | index << 16, len(chunk), count, 0, len(datagram))
    return build_record(RECORD_MEDIA, body + chunk)


def stream_params(brightness: int = 50, contrast: int = 50) -> bytes:
    """Payload of the class 0 / sub 8..0xb stream parameters (84 bytes)."""
    payload = bytearray(84)
    struct.pack_into("<IIII", payload, 0x10, 640, 480, 20, brightness)
    struct.pack_into("<I", payload, 0x20, contrast)
    payload[0x3C:0x40] = b"MJPG"
    return bytes(payload)


# A tiny but structurally valid JPEG (SOI ... EOI); the client only checks markers.
FAKE_JPEG = b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + bytes(
    range(256)
) * 12 + b"\xff\xd9"


def build_test_jpeg(
    *, y_sampling: int = 0x21, width: int = 640, height: int = 480, restart: int = 0, fill: bool = False,
    scan: bytes | None = None,
) -> bytes:
    """A structurally valid baseline JPEG (headers + made-up scan data) for the RTP/JPEG tests.

    ``y_sampling`` 0x21 is 4:2:2, 0x22 is 4:2:0; ``fill`` inserts 0xFF fill bytes between the
    header segments like the real camera does. The entropy coded data is arbitrary bytes
    without 0xFF, which is enough for a packetiser that does not decode it.
    """
    def seg(marker: int, body: bytes) -> bytes:
        return (b"\xff" if fill else b"") + bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body

    qt0, qt1 = bytes(range(1, 65)), bytes(range(65, 129))
    sof = struct.pack(">BHHB", 8, height, width, 3) + bytes([1, y_sampling, 0, 2, 0x11, 1, 3, 0x11, 1])
    out = b"\xff\xd8" + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    out += seg(0xDB, b"\x00" + qt0) + seg(0xDB, b"\x01" + qt1) + seg(0xC0, sof)
    out += seg(0xC4, b"\x00" + bytes(16) + b"\x00")  # a Huffman table the packetiser skips
    if restart:
        out += seg(0xDD, struct.pack(">H", restart))
    out += seg(0xDA, bytes([3, 1, 0, 2, 0x11, 3, 0x11, 0, 63, 0]))
    return out + (scan if scan is not None else bytes(i % 250 for i in range(3000))) + b"\xff\xd9"


def build_adpcm_block(seed: int = 0) -> bytes:
    """A 516-byte audio block: predictor ``seed``, step index 20, pseudo random codes."""
    return struct.pack("<hBB", seed, 20, 0) + bytes((i * 37 + seed) & 0xFF for i in range(512))


@dataclass
class FakeCamConfig:
    uid: str = "BH1-FAKE-0001"
    password: str = "secret"
    # Model string reported on UDP 17900 (at most 16 bytes; the real camera ends it with a comma).
    model: bytes = b"1.5.12 A BH&C,"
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
    # Settings behaviour switches.
    no_ack: bool = False  # never acknowledge a settings command
    no_push: bool = False  # do not push the settings record after a 0x13 command
    ack_delay: float = 0.0  # seconds between receiving a settings command and its ack
    # Password change switches.
    ignore_password_change: bool = False  # acknowledge but never apply (NOT_APPLIED path)
    no_password_ack: bool = False  # apply but never acknowledge (lost-ack path)
    max_sessions: int | None = None  # login result 2 when this many other clients are logged in
    # Initial settings state of the camera.
    ir: bool = False
    led_off: bool = False
    brightness: int = 50
    contrast: int = 50
    # SD card model (class 0x0f). sd_enabled=False is a camera without SD support: it never answers class 0x0f.
    session_id: int = 1  # the session id the camera gives at login (it is also in the reliable frames)
    sd_enabled: bool = False
    no_card: bool = False  # card slot empty: size / free 0 / 0, empty list
    sd_size: int = 30434  # MiB
    sd_free: int = 29315  # MiB
    sd_files: list[tuple[str, int, int, int]] | None = None  # None = the six sample recordings
    sd_recording: bool = False
    sd_fragment: int = 0x408  # list datagram bytes per reliable frame (the camera's fragment size)
    sd_dup: bool = False  # send every list frame twice with the same packet id
    sd_drop_first: bool = False  # lose the last fragment of the first list transmission
    sd_format_delay: float = 0.0  # seconds until a format wipes the card
    sd_data_sizes: dict[str, int] = field(default_factory=dict)  # real length by name (the list Size is smaller)
    sd_download_riff: int | None = None  # the RIFF size field of the fake files (default: length - 8)
    sd_download_eof: bool = False  # answer a request at / beyond the end with a chunk of length 0
    sd_download_delay: float = 0.0  # seconds before each download chunk is answered
    sd_play_frames: int = 0  # playback (0x0f / 3 op 3): pictures sent per play request; 0 = not supported (silent)
    sd_play_period: float = 0.005  # seconds between two playback pictures
    sd_play_endless: bool = False  # never stop sending pictures (until the stop op)
    sd_download_endless: bool = False  # never end: answer beyond the end with 896 zero bytes
    sd_download_no_data: bool = False  # never answer a download request
    sd_download_lose: int | None = None  # never answer the request at this offset
    sd_download_drop_first: bool = False  # lose the first reply of every chunk
    sd_loss: float = 0.35  # with sd_lossy: the share of fragments lost per repetition
    sd_lossy: bool = False  # every repetition of a long list loses a third of the fragments
    sd_never_complete: bool = False  # lose the last fragment of every transmission: the list never completes
    sd_list_no_data: bool = False  # answer a list request only with the empty acknowledgement
    sd_revert: bool = False  # accept SD / IR writes (and push the old values) without applying them
    sd_no_ack: bool = False  # never answer an SD or IR write
    ir_mode: int = 0  # night-vision schedule of the camera
    ir_words: tuple[int, int, int] = (0, 0, 0)
    jpeg: bytes = FAKE_JPEG  # frame content of the live stream
    audio_period: float = 0.12  # seconds between audio blocks (sent when live mask bit 1 is set)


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
        self._audio: asyncio.Task | None = None
        # Observations for the tests.
        self.logins = 0
        self.passwords: list[bytes] = []
        self.heartbeats = 0
        self.time_syncs = 0
        self.live_masks: list[int] = []
        self.ack_items = 0
        self.raw_commands: list[tuple[int, int, bytes]] = []
        self.ota_urls: list[str] = []  # download URLs of the OTA triggers (0x1a / 3) received
        self.logouts = 0
        self.status_requests: list[tuple[int, int]] = []  # status reads received
        self.received: list[tuple[int, int, bytes]] = []  # settings commands received
        self.password = self.cfg.password  # the password the camera currently enforces
        self.password_changes: list[tuple[str, str]] = []  # applied (old, new) pairs
        self.rejected_password_changes = 0  # commands whose old password did not match
        self.slots: set[tuple[str, int]] = set()  # clients with a session slot
        self.forbidden: list[tuple[int, int]] = []  # commands that must never arrive
        self.ir = self.cfg.ir
        self.led_off = self.cfg.led_off
        self.brightness = self.cfg.brightness
        self.contrast = self.cfg.contrast
        self.flip_count = 0
        self.mirror_count = 0
        self._pusher: asyncio.Task | None = None
        # SD card / schedule model.
        self.sd_size = 0 if self.cfg.no_card else self.cfg.sd_size
        self.sd_free = 0 if self.cfg.no_card else self.cfg.sd_free
        files = SAMPLE_FILES if self.cfg.sd_files is None else self.cfg.sd_files
        self.sd_files = [] if self.cfg.no_card else list(files)
        self.sd_mode, self.sd_clip, self.sd_voice, self.sd_loop = 2, 3, True, True
        self.sd_schedule = (0xFFFFFFFF,) * 21
        self.sd_commands: list[tuple[int, int, bytes]] = []  # every class 0x0f / 0x13 sub 2 command received
        self.download_requests: list[tuple[str, int]] = []  # (name, offset) of every 0x0f / 6 received
        self._dropped: set[tuple[str, int]] = set()
        self.play_requests: list[tuple[int, int, str]] = []  # (op, arg, name) of every playback control received
        self.play_stops = 0  # stop ops (5) received
        self.play_frames_sent = 0
        self._play_task: asyncio.Task | None = None
        self.reboots = 0  # reboot records (0x50 / 0) received
        self.format_count = 0  # format records (0x0f / 4) received
        self.list_ids: set[int] = set()  # low 16 bits of the list packet ids sent completely
        self.acked_ids: set[int] = set()  # frame ids the client acknowledged
        self.ir_mode = self.cfg.ir_mode
        self.ir_words = self.cfg.ir_words
        self._pktid = 0
        self._tasks: list[asyncio.Task] = []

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
        for task in (self._streamer, self._audio, self._pusher, *self._tasks):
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
        rec[0x2C:0x3C] = self.cfg.model.ljust(16, b"\x00")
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
                for k in range(rec.raw[0x0F]):  # items 01 02 00 00 | u16 id | ff ff
                    item = rec.raw[0x10 + 8 * k : 0x18 + 8 * k]
                    if len(item) == 8 and item[0] == 1:
                        self.acked_ids.add(struct.unpack_from("<H", item, 4)[0])
            elif rec.type == RECORD_CONTROL:
                self._on_control(proto, parse_control(rec.type, rec.raw), addr)

    def _on_login(self, proto, data, addr) -> None:
        self.logins += 1
        field_ = data[0x20:0x30]
        self.passwords.append(field_)
        text = field_.rstrip(b"\x00").decode()
        password_ok = (self.cfg.accept_hashed and text == hashed_password(self.password)) or (
            self.cfg.accept_plain and text == self.password
        )
        full = self.cfg.sessions_full or (
            self.cfg.max_sessions is not None
            and addr not in self.slots
            and len(self.slots) >= self.cfg.max_sessions
        )
        ok = password_ok and not full
        resp = bytearray(build_login_header(CMD_CONNECT_RESPONSE, 84)) + bytearray(84)
        result = 2 if full else 3  # 2 = all slots in use, 3 = wrong password
        struct.pack_into("<II", resp, 0x14, 0 if ok else result, self.cfg.session_id if ok else 0)
        if ok:
            self.client = addr
            self.slots.add(addr)
        proto.transport.sendto(bytes(resp), addr)

    def _on_control(self, proto, rec, addr) -> None:
        if rec.cls == CLASS_HEARTBEAT:
            self.heartbeats += 1
            return
        if rec.cls == CLASS_LOGOUT:
            self.logouts += 1
            self.slots.discard(addr)
            if self.client == addr and self.slots:
                self.client = next(iter(self.slots))  # pushes go to a client that is still logged in
            if self._pusher is not None:
                self._pusher.cancel()
                self._pusher = None
            return
        if rec.cls == CLASS_TIME_SYNC:
            self.time_syncs += 1
            if self.cfg.push_period > 0 and self._pusher is None:
                self._pusher = asyncio.get_running_loop().create_task(self._push_status(proto))
            return
        if (rec.cls, rec.sub) == (0x22, 5):
            # Request sleep: the camera would vanish from the LAN. Never allowed.
            self.forbidden.append((rec.cls, rec.sub))
            raise AssertionError("the fake camera received 0x22 / 5 (request sleep)")
        if rec.cls == 0x12 and rec.sub == 1:
            self._on_password_change(proto, rec, addr)
            return
        if (rec.cls, rec.sub) == (0x1A, 3):
            # OTA trigger: byte 0 must be the start opcode 0x01; the URL is NUL terminated at offset 4.
            if rec.payload[:1] == b"\x01":
                self.ota_urls.append(rec.payload[4:].split(b"\x00")[0].decode("ascii"))
            self._send_control(proto, 0x1A, 0, b"", RECORD_CONTROL_RESPONSE)
            return
        if rec.cls == 0x50 and rec.sub == 0 and not rec.payload:
            self.reboots += 1  # the real camera restarts and answers nothing
            return
        if rec.cls == 0x0F:
            self._on_sd(proto, rec)
            return
        if (rec.cls, rec.sub) == (0x13, 2):
            self._on_ir_write(proto, rec)
            return
        if self._is_setting(rec.cls, rec.sub):
            self._on_setting(proto, rec, addr)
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
            # Like the real camera: every live request is answered with the stream parameters.
            params = self._status_payload(CLASS_LIVE, 8)
            self._send_control(proto, CLASS_LIVE, 8 | mask, params, RECORD_CONTROL_RESPONSE)
            if mask and self._streamer is None:
                self._streamer = asyncio.get_running_loop().create_task(self._stream(proto))
            elif not mask and self._streamer is not None:
                self._streamer.cancel()
                self._streamer = None
            if mask & 2 and self._audio is None:
                self._audio = asyncio.get_running_loop().create_task(self._stream_audio(proto))
            elif not mask & 2 and self._audio is not None:
                self._audio.cancel()
                self._audio = None
            return
        self.raw_commands.append((rec.cls, rec.sub, rec.payload))
        reply = self.cfg.replies.get((rec.cls, rec.sub))
        if reply is not None:
            body = build_control(rec.session, rec.cls, rec.sub, reply)[8:]
            proto.transport.sendto(build_record(RECORD_CONTROL_RESPONSE, body), addr)

    def _on_password_change(self, proto, rec, addr) -> None:
        """Apply a password change when the old password matches; always acknowledge.

        Sessions that are already logged in stay valid, only new logins need the new
        password. The duplicate the client sends 100 ms later no longer matches (old !=
        new password now) and is merely acknowledged.
        """
        assert len(rec.payload) == 68, "password change payload must be 68 bytes"
        self.received.append((rec.cls, rec.sub, rec.payload))
        old = rec.payload[:32].rstrip(b"\x00").decode()
        new = rec.payload[32:64].rstrip(b"\x00").decode()
        if old != self.password:
            self.rejected_password_changes += 1
        elif not self.cfg.ignore_password_change:
            self.password = new
            self.cfg.password = new  # keep the config in sync for tests that read it
            self.password_changes.append((old, new))
        if self.cfg.no_password_ack:
            return
        body = build_control(0, 0x12, 0, b"")[8:]
        proto.transport.sendto(build_record(RECORD_CONTROL_RESPONSE, body), addr)

    def _status_payload(self, cls: int, sub: int) -> bytes:
        """Payload of the status record (cls, sub) built from the configured values."""
        if (cls, sub) == (0x22, 0):
            return power_config(self.cfg.percent, self.cfg.millivolt, sleep=self.cfg.sleep_enabled)
        if (cls, sub) == (0xE, 2):
            return wifi_record()
        if (cls, sub) == (0x1A, 0):
            return device_info_record()
        if (cls, sub) == (0x13, 1):
            return settings_record(self.ir, self.led_off, self.ir_mode, self.ir_words)
        if cls == CLASS_LIVE:
            return stream_params(self.brightness, self.contrast)
        return battery_push(self.cfg.percent, self.cfg.charging, self.cfg.millivolt)

    def _send_control(
        self, proto, cls: int, sub: int, payload: bytes, rec_type: int = RECORD_CONTROL
    ) -> None:
        """Send a control record (type 1 by default, type 2 for answers) to the logged-in client."""
        body = build_control(0, cls, sub, payload)[8:]
        if self.client is not None:
            proto.transport.sendto(build_record(rec_type, body), self.client)

    @staticmethod
    def _is_setting(cls: int, sub: int) -> bool:
        """True for the settings commands the fake models (not the 0x13 / 1 read)."""
        return (cls == 0x13 and sub in (3, 4, 5)) or (cls == 8 and sub in (1, 2)) or (
            cls in (6, 7) and 0 <= sub <= 100
        )

    def _on_setting(self, proto, rec, addr) -> None:
        """Apply a settings command, acknowledge it and push the settings record."""
        self.received.append((rec.cls, rec.sub, rec.payload))
        if rec.cls == 0x13 and rec.sub in (3, 4):
            self.ir = rec.sub == 3
        elif rec.cls == 0x13:
            self.led_off = rec.payload[2] == 1
        elif rec.cls == 8:
            if rec.sub == 1:
                self.flip_count += 1
            else:
                self.mirror_count += 1
        elif rec.cls == 6:
            self.brightness = rec.sub
        else:
            self.contrast = rec.sub
        if self.cfg.no_ack:
            return
        loop = asyncio.get_running_loop()
        loop.call_later(self.cfg.ack_delay, self._ack_setting, proto, rec.cls)

    def _ack_setting(self, proto, cls: int) -> None:
        """Send the empty type 2 acknowledgement (sub 0) and the pushed settings record."""
        self._send_control(proto, cls, 0, b"", RECORD_CONTROL_RESPONSE)
        if cls == 0x13 and not self.cfg.no_push:
            self._send_control(proto, 0x13, 1, settings_record(self.ir, self.led_off, self.ir_mode, self.ir_words))

    # ------------------------------------------------------------- SD card and schedule

    def sd_config(self) -> bytes:
        """The 120 byte record of the current card state."""
        return sd_config_record(
            status=int(self.cfg.sd_recording),
            mode=self.sd_mode,
            clip=self.sd_clip,
            voice=self.sd_voice,
            loop=self.sd_loop,
            size=self.sd_size,
            free=self.sd_free,
            schedule=self.sd_schedule,
        )

    def _send_sd_config(self, proto) -> None:
        """Like the real camera: the empty type 2 acknowledgement first, then the type 1 record."""
        self._send_control(proto, 0x0F, 0, b"", RECORD_CONTROL_RESPONSE)
        self._send_control(proto, 0x0F, 0, self.sd_config())

    def _on_sd(self, proto, rec) -> None:
        """Class 0x0f: read (0), write (1), list (2), format (4); other subs are only recorded."""
        self.sd_commands.append((rec.cls, rec.sub, rec.payload))
        if rec.sub == 3 and self.cfg.sd_play_frames and len(rec.payload) == 120:
            self._on_play(proto, rec.payload)
            return
        if rec.sub in (3, 8):
            self.forbidden.append((rec.cls, rec.sub))  # playback / delete, thumbnail
        if rec.sub == 0:
            self.status_requests.append((rec.cls, rec.sub))
        if not self.cfg.sd_enabled:
            return  # a camera without SD support stays silent
        if rec.sub == 0:
            self._send_sd_config(proto)
        elif rec.sub == 1 and len(rec.payload) == 120:
            if self.cfg.sd_no_ack:
                return
            if not self.cfg.sd_revert:
                self.sd_mode = struct.unpack_from("<I", rec.payload, 0x08)[0]
                self.sd_clip = struct.unpack_from("<I", rec.payload, 0x10)[0]
                self.sd_voice, self.sd_loop = bool(rec.payload[0x14]), bool(rec.payload[0x15])
                self.sd_schedule = struct.unpack_from("<21I", rec.payload, 0x1C)
            self._send_sd_config(proto)  # the camera re-sends sub 0 after a set
        elif rec.sub == 2:
            self._send_control(proto, 0x0F, 2, b"", RECORD_CONTROL_RESPONSE)
            if self.sd_size > 0 and not self.cfg.sd_list_no_data:
                body = sd_list_payload(self.sd_files)
                datagram = struct.pack("<5I", 2, 0x0F, 2, len(body), 0) + body
                self._tasks.append(asyncio.get_running_loop().create_task(self._send_list(proto, datagram)))
        elif rec.sub == 6 and len(rec.payload) == 104:
            self._on_download(proto, rec.payload)
        elif rec.sub == 4 and not rec.payload:
            self.format_count += 1
            if self.sd_size > 0:
                self._tasks.append(asyncio.get_running_loop().create_task(self._wipe()))

    def _on_play(self, proto, payload: bytes) -> None:
        """Playback control 0x0f / 3: op 3 starts the pictures, op 5 stops them; 4 and 7 are only recorded."""
        op, arg = struct.unpack_from("<II", payload, 0)
        name = payload[0x0C:0x30].rstrip(b"\x00").decode()
        self.play_requests.append((op, arg, name))
        if op == 2:
            self.forbidden.append((0x0F, 3))  # delete must never arrive
        elif op == 3 and self._play_task is None:
            self._play_task = asyncio.get_running_loop().create_task(self._play(proto))
            self._tasks.append(self._play_task)
        elif op == 5:
            self.play_stops += 1
            if self._play_task is not None:
                self._play_task.cancel()
                self._play_task = None

    async def _play(self, proto) -> None:
        """Send the playback pictures: one reliable message per picture, a new message id each."""
        sent = 0
        while self.cfg.sd_play_endless or sent < self.cfg.sd_play_frames:
            self._pktid += 1
            msg = self._pktid & 0xFFFF
            picture = FAKE_JPEG + b"\x00" + struct.pack("<I", len(FAKE_JPEG))  # like the live stream: a trailer
            frag = self.cfg.sd_fragment
            for i in range(-(-len(picture) // frag)):
                if self.client is not None:
                    proto.transport.sendto(
                        reliable_frame(msg, picture, i, frag, session=self.cfg.session_id), self.client
                    )
            sent += 1
            self.play_frames_sent += 1
            await asyncio.sleep(self.cfg.sd_play_period)
        self._play_task = None

    def _on_download(self, proto, payload: bytes) -> None:
        """Answer a download request with ONE chunk (0x0f / 7): name[0x64], offset, len, data (896 bytes)."""
        name = payload[:0x64].rstrip(b"\x00").decode()
        offset = struct.unpack_from("<I", payload, 0x64)[0]
        self.download_requests.append((name, offset))
        cfg = self.cfg
        if cfg.sd_download_no_data or offset == cfg.sd_download_lose:
            return
        if cfg.sd_download_drop_first and (name, offset) not in self._dropped:
            self._dropped.add((name, offset))
            return
        listed = next((f[3] for f in self.sd_files if f[0] == name), 0)
        size = self.cfg.sd_data_sizes.get(name, listed) if listed else 0
        if size == 0:
            return
        if offset >= size:
            if cfg.sd_download_endless:
                data = bytes(896)
            elif cfg.sd_download_eof:
                data = b""
            else:
                return
        else:
            data = fake_file(name, size, cfg.sd_download_riff)[offset : offset + 896]
        reply = payload[:0x64] + struct.pack("<II", offset, len(data)) + data
        if cfg.sd_download_delay:
            asyncio.get_running_loop().call_later(cfg.sd_download_delay, self._send_control, proto, 0x0F, 7, reply)
        else:
            self._send_control(proto, 0x0F, 7, reply)

    async def _wipe(self) -> None:
        """Wipe the card after the configured delay (free = size, no recordings)."""
        await asyncio.sleep(self.cfg.sd_format_delay)
        self.sd_free, self.sd_files = self.sd_size, []

    async def _send_list(self, proto, datagram: bytes) -> None:
        """Send the datagram in fragments, repeated with a new message id until one frame is acknowledged."""
        frag = self.cfg.sd_fragment
        rng = random.Random(7)  # reproducible losses
        for rnd in range(60 if self.cfg.sd_lossy else 8):
            self._pktid += 1
            pktid = self._pktid & 0xFFFF
            frames = [
                reliable_frame(pktid, datagram, i, frag, session=self.cfg.session_id)
                for i in range(-(-len(datagram) // frag))
            ]
            lose = len(frames) > 1 and (self.cfg.sd_never_complete or (self.cfg.sd_drop_first and rnd == 0))
            if self.cfg.sd_lossy and len(frames) > 1:
                frames = [f for f in frames if rng.random() >= self.cfg.sd_loss]  # never complete: repetitions go on
            elif lose:
                frames = frames[:-1]  # a lost last fragment: the datagram stays incomplete
            else:
                self.list_ids.add(pktid)
            for frame in frames:
                for _ in range(2 if self.cfg.sd_dup else 1):
                    if self.client is not None:
                        proto.transport.sendto(frame, self.client)
            await asyncio.sleep(0.15)
            if pktid in self.acked_ids and pktid in self.list_ids:
                return

    def _on_ir_write(self, proto, rec) -> None:
        """Class 0x13 / sub 2: apply the 40 byte schedule record, acknowledge it and push the settings."""
        self.sd_commands.append((rec.cls, rec.sub, rec.payload))
        if self.cfg.sd_no_ack:
            return
        if len(rec.payload) == 40 and not self.cfg.sd_revert:
            self.ir_mode, *words = struct.unpack_from("<4I", rec.payload, 0x14)
            self.ir_words = tuple(words)
        self._send_control(proto, 0x13, 0, b"", RECORD_CONTROL_RESPONSE)
        if not self.cfg.no_push:
            self._send_control(proto, 0x13, 1, settings_record(self.ir, self.led_off, self.ir_mode, self.ir_words))

    async def _push_status(self, proto) -> None:
        """Push device info, Wi-Fi list and battery after login, then the battery repeatedly."""
        for cls, sub in ((0x1A, 0), (0xE, 2)):
            self._send_control(proto, cls, sub, self._status_payload(cls, sub))
        while True:
            self._send_control(proto, 0xD, 9, self._status_payload(0xD, 9))
            await asyncio.sleep(self.cfg.push_period)

    async def _stream(self, proto) -> None:
        """Send FAKE_JPEG frames, fragmented like the real camera."""
        payload = self.cfg.jpeg + b"\x00" + struct.pack("<I", len(self.cfg.jpeg))  # 5-byte trailer
        chunk = self.cfg.chunk
        parts = [payload[i : i + chunk] for i in range(0, len(payload), chunk)]
        while True:
            self.frame_id = (self.frame_id + 1) & 0xFFFF
            for idx, part in enumerate(parts):
                body = struct.pack("<IHHHHI", 1, 1, 0, self.frame_id, idx, len(part))
                if idx == 0:
                    stamp = 1000 + self.frame_id * 20  # camera ms: 20 ms per frame
                    body += struct.pack("<IIHHI", len(payload), len(parts), 640, 480, stamp)
                proto.transport.sendto(build_record(RECORD_MEDIA, body + part), self.client)
            await asyncio.sleep(self.cfg.frame_period)

    async def _stream_audio(self, proto) -> None:
        """Send one ADPCM block (516 bytes) every ``audio_period`` seconds."""
        counter = 0
        while True:
            counter += 1
            data = build_adpcm_block(counter)
            stamp = 1000 + int(counter * self.cfg.audio_period * 1000)  # camera ms
            body = struct.pack("<IHHIII", 1, 0, 1, counter, len(data), stamp)
            proto.transport.sendto(build_record(RECORD_MEDIA, body + data), self.client)
            await asyncio.sleep(self.cfg.audio_period)
