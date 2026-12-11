"""SD card (control class 0x0f) and night-vision schedule (class 0x13 / sub 2) records.

Port of ``internal/protocol/sdcard.go``, ``irschedule.go`` and ``reliable.go`` of the Go
bridge; ``docs/sdcard.md`` of that repository describes the wire format. Everything here is a
pure function or a small value object, no I/O.

Facts, as observed on real cameras: the capacity and free space are **MiB** (binary megabytes),
a camera without a card reports ``0 / 0``, ``nRecLong`` is in **minutes**, ``nRecStatus`` is 0
(idle) or 1 (recording). ``RecStart`` / ``RecEnd`` are the camera's **local wall clock** as a
``time_t`` without a time zone: they are exposed as naive local ISO strings and never converted.

Safety rule of this module: :func:`build_guarded` is the only way the integration builds a record
that can change the camera beyond the plain settings writes. It builds exactly 0x0f/0 and 0x0f/2
(reads), 0x0f/1 (the 120 byte record), 0x0f/4 (format: empty payload **and** an explicit
``confirm_erase``), 0x13/2 (the 40 byte IR record) and the read-only download request 0x0f/6.
Playback / delete (0x0f/3) and thumbnail (0x0f/8) cannot be built (the camera tested does not
implement the thumbnail request at all). The two writes 0x0f/1 and 0x13/2 are derived
from static analysis and have not been verified on real hardware: they are only ever sent as a
read-modify-write of the record the camera just reported, with a read-back comparison.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .control import ControlRecord, build_control
from .packet import ShortPacketError

# --- class 0x0f -------------------------------------------------------------
CLASS_SD = 0x0F
SUB_SD_READ = 0  # status + record settings (120 bytes)
SUB_SD_WRITE = 1  # record settings (the same 120 bytes)
SUB_SD_LIST = 2  # recordings list
SUB_SD_FORMAT = 4  # format the card (empty payload)
SUB_SD_DOWNLOAD = 6  # download request: name[0x64] + u32 offset (read-only)
SUB_SD_CHUNK = 7  # the camera's answer: one chunk of the file

SD_CONFIG_LEN = 120
_FILE_HEADER_LEN = 12
_FILE_ENTRY_LEN = 108
MAX_SD_FILES = 5000  # upper bound on the entries accepted from one list
_NAME_FIELD = 0x24  # name field length inside an entry
_NAME_PRINTABLE = 0x22  # leading name bytes that must be printable

# Offsets inside the 120 byte config record.
_OFF_FORMAT = 0x00
_OFF_STATUS = 0x04
_OFF_MODE = 0x08
_OFF_SIZE_WH = 0x0C
_OFF_LONG = 0x10
_OFF_VOICE = 0x14
_OFF_LOOP = 0x15
_OFF_TAGS = 0x16
_OFF_PLAYER = 0x18
_OFF_SCHEDULE = 0x1C
_OFF_CAPACITY = 0x70
_OFF_FREE = 0x74

# Recording modes.
REC_MODE_OFF = 0
REC_MODE_EVENT = 1
REC_MODE_SCHEDULE = 2
REC_MODE_NAMES = ("off", "event", "schedule")

# Range of the clip length (minutes) the integration will write.
MIN_CLIP_MINUTES = 1
MAX_CLIP_MINUTES = 30

# --- class 0x13 / sub 2 (IR schedule) ---------------------------------------
CLASS_IR = 0x13
SUB_IR_SET = 2
IR_RECORD_LEN = 40
_IR_OFF_MODE = 0x14
_IR_OFF_WORDS = 0x18
IR_MODE_ACTIVE = 2
DEFAULT_IR_ON = 19 * 60 + 15  # window written when the camera holds none: 19:15 - 05:15
DEFAULT_IR_OFF = 5 * 60 + 15
IR_SLOTS = 96
IR_SLOT_MINUTES = 15
DAY_MINUTES = 24 * 60


class SdValueError(ValueError):
    """A setting value outside its allowed range (nothing was sent)."""


class SdNoCardError(ConnectionError):
    """The operation needs an SD card and none is present (or the state is not a plain size)."""


class SdNotAllowedError(ValueError):
    """A record outside the documented SD / IR commands was requested (nothing was built)."""


# ----------------------------------------------------------------- config record


def _need(payload: bytes, minimum: int, what: str) -> None:
    """Raise ShortPacketError when the payload is shorter than ``minimum``."""
    if len(payload) < minimum:
        raise ShortPacketError(f"{what} too short: {len(payload)} < {minimum} bytes")


@dataclass(slots=True, frozen=True)
class SdConfig:
    """Decoded 120 byte config + status record. ``raw`` is kept for the read-modify-write."""

    rec_status: int  # 0 idle, 1 recording
    rec_mode: int  # 0 off, 1 event, 2 schedule
    width: int
    height: int
    rec_long: int  # clip length in MINUTES
    voice: bool  # record audio
    loop: bool  # overwrite the oldest recordings when full
    size_raw: int  # capacity in MiB as a signed value; 0 = no card; negative = sentinel
    free_raw: int  # free space in MiB
    schedule: tuple[tuple[int, int, int], ...]  # record schedule: 7 days x 3 words of a 96 slot mask
    raw: bytes = field(repr=False)

    @property
    def card_present(self) -> bool:
        """True for a plain positive capacity; sentinels and 0 are never a usable card."""
        return self.size_raw > 0

    @property
    def total_mib(self) -> int:
        """Capacity in MiB (0 without a card or for a sentinel)."""
        return max(self.size_raw, 0)

    @property
    def free_mib(self) -> int:
        """Free space in MiB (0 without a card or for a sentinel)."""
        return max(self.free_raw, 0)

    @property
    def recording(self) -> bool:
        """True while a recording is in progress."""
        return self.rec_status == 1


def parse_sd_config(payload: bytes) -> SdConfig:
    """Decode the config record; ``ShortPacketError`` below 120 bytes, longer is tolerated."""
    _need(payload, SD_CONFIG_LEN, "SD card record")
    (status, mode) = struct.unpack_from("<II", payload, _OFF_STATUS)
    width, height = struct.unpack_from("<HH", payload, _OFF_SIZE_WH)
    (rec_long,) = struct.unpack_from("<I", payload, _OFF_LONG)
    size, free = struct.unpack_from("<ii", payload, _OFF_CAPACITY)
    words = struct.unpack_from("<21I", payload, _OFF_SCHEDULE)
    return SdConfig(
        rec_status=status,
        rec_mode=mode,
        width=width,
        height=height,
        rec_long=rec_long,
        voice=payload[_OFF_VOICE] != 0,
        loop=payload[_OFF_LOOP] != 0,
        size_raw=size,
        free_raw=free,
        schedule=tuple(tuple(words[d * 3 : d * 3 + 3]) for d in range(7)),
        raw=bytes(payload[:SD_CONFIG_LEN]),
    )


@dataclass(slots=True, frozen=True)
class SdMutation:
    """The record settings to change; ``None`` fields stay untouched."""

    rec_mode: int | None = None
    voice: bool | None = None
    loop: bool | None = None
    clip_minutes: int | None = None
    # The record schedule block (7 days x 3 words); the write is derived from static analysis and
    # unverified on real hardware.
    schedule: tuple[tuple[int, int, int], ...] | None = None

    @property
    def empty(self) -> bool:
        """True when nothing is to be changed."""
        return (
            self.rec_mode is None
            and self.voice is None
            and self.loop is None
            and self.clip_minutes is None
            and self.schedule is None
        )

    def validate(self) -> None:
        """Raise :class:`SdValueError` for a value outside mode 0..2 / clip 1..30 minutes."""
        if self.rec_mode is not None and not 0 <= self.rec_mode <= REC_MODE_SCHEDULE:
            raise SdValueError(f"recording mode {self.rec_mode} is not in 0..2")
        if self.clip_minutes is not None and not MIN_CLIP_MINUTES <= self.clip_minutes <= MAX_CLIP_MINUTES:
            raise SdValueError(f"clip length {self.clip_minutes} is not in {MIN_CLIP_MINUTES}..{MAX_CLIP_MINUTES}")
        if self.schedule is not None and (len(self.schedule) != 7 or any(len(day) != 3 for day in self.schedule)):
            raise SdValueError("the record schedule needs 7 days of 3 words")

    def matches(self, cfg: SdConfig) -> bool:
        """True when ``cfg`` (a read-back) carries every changed value."""
        return (
            (self.rec_mode is None or self.rec_mode == cfg.rec_mode)
            and (self.voice is None or self.voice == cfg.voice)
            and (self.loop is None or self.loop == cfg.loop)
            and (self.clip_minutes is None or self.clip_minutes == cfg.rec_long)
            and (self.schedule is None or self.schedule == cfg.schedule)
        )


def with_changes(cfg: SdConfig, change: SdMutation) -> bytes:
    """The 120 byte payload of a settings write.

    A copy of the record the camera reported with ONLY the settings fields named by ``change``
    (mode @0x08, clip @0x10, audio @0x14, loop @0x15, the schedule block @0x1c..0x6f) replaced;
    status fields and the resolution are echoed unchanged. A record whose capacity is a negative sentinel is
    refused (:class:`SdNoCardError`): the camera is not in a plain state.
    """
    change.validate()
    if cfg.size_raw < 0 or cfg.free_raw < 0:
        raise SdNoCardError(f"card state is not a plain size ({cfg.size_raw} / {cfg.free_raw})")
    out = bytearray(cfg.raw)
    if change.rec_mode is not None:
        struct.pack_into("<I", out, _OFF_MODE, change.rec_mode)
    if change.clip_minutes is not None:
        struct.pack_into("<I", out, _OFF_LONG, change.clip_minutes)
    if change.voice is not None:
        out[_OFF_VOICE] = int(change.voice)
    if change.loop is not None:
        out[_OFF_LOOP] = int(change.loop)
    if change.schedule is not None:
        struct.pack_into("<21I", out, _OFF_SCHEDULE, *(w for day in change.schedule for w in day))
    return bytes(out)


# ----------------------------------------------------------- record schedule window


def encode_rec_window(on_min: int, off_min: int) -> tuple[int, int, int]:
    """The mask of ONE day for a record window: like :func:`encode_ir_window`, except that 00:00 to
    00:00 means the whole day (continuous recording, every slot set). Other equal times are refused."""
    if on_min == 0 and off_min == 0:
        return 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF
    return encode_ir_window(on_min, off_min)


def rec_schedule_all_days(day: tuple[int, int, int]) -> tuple[tuple[int, int, int], ...]:
    """The record schedule block with the same day mask on all 7 days."""
    return (day,) * 7


def rec_window(schedule: tuple[tuple[int, int, int], ...]) -> IrWindow | None:
    """The window of a record schedule when all 7 days are the same single window (the whole day is
    00:00-00:00); None for a schedule that differs between days or is not one window."""
    if len(schedule) != 7 or any(day != schedule[0] for day in schedule):
        return None
    windows = decode_ir_windows(schedule[0])
    return windows[0] if len(windows) == 1 else None


# ------------------------------------------------------------------ recordings list


@dataclass(slots=True, frozen=True)
class SdFile:
    """One recording. ``start`` / ``end`` are the camera's local wall clock as ``time_t`` (no zone)."""

    name: str
    dbpath: str
    start: int
    end: int
    size_kib: int  # the list's Size field: KiB (1024 bytes), not bytes

    @property
    def size_bytes(self) -> int:
        """The size of the file in bytes (the list gives KiB; the exact length comes from the AVI header)."""
        return self.size_kib * 1024

    @staticmethod
    def _naive(value: int) -> str:
        """A camera-local ``time_t`` as a naive ISO string (no zone designator, never converted)."""
        return datetime.fromtimestamp(value, UTC).replace(tzinfo=None).isoformat()

    @property
    def start_local(self) -> str:
        """Start as naive local ISO text, e.g. ``2026-12-09T08:20:14``."""
        return self._naive(self.start)

    @property
    def end_local(self) -> str:
        """End as naive local ISO text."""
        return self._naive(self.end)

    @property
    def duration_s(self) -> int:
        """End minus start in seconds (0 when the end precedes the start)."""
        return max(self.end - self.start, 0)


def _c_string(data: bytes) -> str:
    """Text up to the first NUL; control characters and non-ASCII bytes become ``?``."""
    nul = data.find(b"\x00")
    if nul >= 0:
        data = data[:nul]
    return "".join(chr(b) if 0x20 <= b <= 0x7E else "?" for b in data)


def _printable_name(entry: bytes) -> bool:
    """True for a non-empty entry name whose leading bytes are printable (garbage names are padding)."""
    if entry[0] == 0:
        return False
    for b in entry[:_NAME_PRINTABLE]:
        if b == 0:
            return True
        if b < 0x20 or b > 0x7E:
            return False
    return True


def parse_sd_files(payload: bytes) -> tuple[list[SdFile], int]:
    """Decode the list payload: ``u32 count | u32 tag | u32 format`` then 108 byte entries.

    The count is recomputed from the length (the length is authoritative when the header
    disagrees), trailing entries with a non-printable name are dropped and at most 5000 entries
    are returned. Returns the files and the count announced by the header.
    """
    _need(payload, _FILE_HEADER_LEN, "recordings list")
    (declared,) = struct.unpack_from("<I", payload, 0)
    count = min((len(payload) - _FILE_HEADER_LEN) // _FILE_ENTRY_LEN, MAX_SD_FILES)
    while count > 0 and not _printable_name(payload[_FILE_HEADER_LEN + (count - 1) * _FILE_ENTRY_LEN :]):
        count -= 1
    files = []
    for i in range(count):
        base = _FILE_HEADER_LEN + i * _FILE_ENTRY_LEN
        entry = payload[base : base + _FILE_ENTRY_LEN]
        start, end, size = struct.unpack_from("<III", entry, 0x60)
        files.append(SdFile(_c_string(entry[:_NAME_FIELD]), _c_string(entry[0x48:0x60]), start, end, size))
    return files, declared


# -------------------------------------------------------- control over reliable frames

# A type 3 record whose u32 at 0x0c is this value belongs to the reliable layer (the list reply and the
# playback stream); its u32 at 0x08 is the session id of the connection.
RELIABLE_SUBTYPE = 0x00030001
_RELIABLE_CLASSIFY_LEN = 0x20  # enough to read the subtype
_RELIABLE_HEADER_LEN = 0x24  # up to the payload
RELIABLE_MAX_FRAGMENTS = 1024
# Firmware per-message cap (0xd1a0) plus slack for the datagram header.
MAX_RELIABLE_DATAGRAM = 0xD1A0 + 0x40
RELIABLE_EXPIRY = 60.0  # seconds without a new fragment after which an unfinished collection is dropped
RELIABLE_MAX_PENDING = 8  # concurrently incomplete collections (different lists)
_DATAGRAM_HEADER_LEN = 0x14


def is_reliable_control(raw: bytes) -> bool:
    """True for a type 3 record with the control-over-reliable subtype 0x00030001 (any channel)."""
    return len(raw) >= _RELIABLE_CLASSIFY_LEN and struct.unpack_from("<I", raw, 0x0C)[0] == RELIABLE_SUBTYPE


def reliable_ack_id(raw: bytes) -> int:
    """The id to acknowledge: the low 16 bits of the pktid (u32 at 0x10); all fragments share it."""
    return struct.unpack_from("<I", raw, 0x10)[0] & 0xFFFF


@dataclass(slots=True)
class _Pending:
    """The fragments of one list collected across its repetitions."""

    updated: float
    frags: dict[int, bytes] = field(default_factory=dict)  # fragment index -> payload


class ReliableControlReassembler:
    """Reassembles control datagrams carried by reliable frames, merging the camera's repetitions.

    ONE datagram is split into several frames of at most 0x408 payload bytes. Per frame (offsets
    from ``2TEG``): ``+0x08`` the session id of the connection (the id the camera gave at login, not a
    fixed channel: frames of another session are ignored), ``+0x10`` pktid (low 16
    bits = message id, the id to acknowledge; high 16 bits = fragment index), ``+0x14`` length of THIS
    fragment's payload, ``+0x18`` fragment count, ``+0x1c`` reserved, ``+0x20`` total payload length
    (repeated on every fragment), ``+0x24`` the payload. The camera sends all fragments up front and
    repeats the whole set, with a NEW message id each time, until it is acknowledged. Over UDP a few
    fragments are lost in every repetition, so the fragments are NOT collected per message id: they are
    merged by index across all repetitions that announce the same total and fragment count (the same
    list). The datagram is delivered when every index is there and the lengths add up to the total; a
    different total or count starts a new collection. Memory is bounded.
    """

    def __init__(self, session: int | None = None) -> None:
        self.session = session  # set after the login; None takes no frame
        self._pending: dict[tuple[int, int], _Pending] = {}
        self.stored = 0  # fragments stored so far (new indices only): the progress of a transfer

    def add(self, raw: bytes, now: float) -> bytes | None:
        """Feed one frame (a complete type 3 record); return the datagram it completed, if any."""
        if not is_reliable_control(raw) or len(raw) < _RELIABLE_HEADER_LEN:
            return None
        session, _subtype, pktid, fraglen, count = struct.unpack_from("<IIIII", raw, 0x08)
        (total,) = struct.unpack_from("<I", raw, 0x20)
        if session != self.session:
            return None  # a frame of another session
        for key in [k for k, item in self._pending.items() if now - item.updated > RELIABLE_EXPIRY]:
            del self._pending[key]
        index = pktid >> 16  # the low 16 bits are the message id: only needed for the ACK
        if (
            fraglen == 0
            or not 0 < count <= RELIABLE_MAX_FRAGMENTS
            or index >= count
            or not 0 < total <= MAX_RELIABLE_DATAGRAM
            or len(raw) - _RELIABLE_HEADER_LEN < fraglen
        ):
            return None
        key = (total, count)
        pending = self._pending.get(key)
        if pending is None:
            while len(self._pending) >= RELIABLE_MAX_PENDING:  # bound what a flood can use
                oldest = min(self._pending, key=lambda k: self._pending[k].updated)
                del self._pending[oldest]
            pending = self._pending[key] = _Pending(now)
        pending.updated = now
        if index not in pending.frags:
            pending.frags[index] = bytes(raw[_RELIABLE_HEADER_LEN : _RELIABLE_HEADER_LEN + fraglen])
            self.stored += 1
        if len(pending.frags) < count:
            return None
        del self._pending[key]
        datagram = b"".join(pending.frags[i] for i in range(count))
        return datagram if len(datagram) == total else None  # else start again with the next repetition


def parse_control_datagram(datagram: bytes) -> ControlRecord:
    """Decode a reassembled control datagram: ``u32 type | class | sub | plen | flag | payload``."""
    _need(datagram, _DATAGRAM_HEADER_LEN, "control datagram")
    rec_type, cls, sub, plen = struct.unpack_from("<IIII", datagram, 0)
    if rec_type not in (1, 2):  # a control record or its answer; a stray stream frame starts with a JPEG
        raise ShortPacketError("not a control datagram")
    payload = bytes(datagram[_DATAGRAM_HEADER_LEN : _DATAGRAM_HEADER_LEN + plen])
    return ControlRecord(rec_type, 0, cls, sub, payload, b"")


# --------------------------------------------------------------- night-vision schedule


@dataclass(slots=True, frozen=True)
class IrWindow:
    """One ON window in minutes of the day; ``on > off`` wraps past midnight."""

    on_min: int
    off_min: int

    @property
    def text(self) -> str:
        """``HH:MM-HH:MM``."""
        return f"{_clock(self.on_min)}-{_clock(self.off_min)}"


def _clock(minutes: int) -> str:
    """Minutes of the day as ``HH:MM``."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(slots=True, frozen=True)
class IrSchedule:
    """Decoded schedule of the 0x13/1 record; ``raw`` is kept for the read-modify-write."""

    mode: int  # 0 = not set, 2 = active
    words: tuple[int, int, int]  # 96 slots of 15 minutes, LSB first
    raw: bytes = field(repr=False, default=b"")

    @property
    def enabled(self) -> bool:
        """True when the schedule is switched on (mode non-zero)."""
        return self.mode != 0

    @property
    def windows(self) -> list[IrWindow]:
        """The ON windows of the mask."""
        return decode_ir_windows(self.words)

    @property
    def text(self) -> str:
        """``19:15-05:15`` (several windows separated by a comma) or ``off``."""
        windows = self.windows
        if not self.enabled or not windows:
            return "off"
        return ",".join(w.text for w in windows)


def parse_ir_schedule(payload: bytes) -> IrSchedule:
    """Decode mode (@0x14) and the three mask words (@0x18) of a 0x13/1 payload (>= 0x24 bytes)."""
    _need(payload, _IR_OFF_WORDS + 12, "settings record")
    (mode,) = struct.unpack_from("<I", payload, _IR_OFF_MODE)
    words = struct.unpack_from("<III", payload, _IR_OFF_WORDS)
    return IrSchedule(mode, words, bytes(payload))


def encode_ir_window(on_min: int, off_min: int) -> tuple[int, int, int]:
    """The three mask words for ON at ``on_min`` and OFF at ``off_min`` (minutes of the day).

    Both must be multiples of 15 in 0..1425 and different; ``on > off`` wraps past midnight.
    """
    for m in (on_min, off_min):
        if not 0 <= m < DAY_MINUTES or m % IR_SLOT_MINUTES:
            raise SdValueError(f"time {_clock(max(m, 0))} is not on the 15 minute grid 00:00..23:45")
    if on_min == off_min:
        raise SdValueError("the on and off time must differ")
    words = [0, 0, 0]
    for i in range(IR_SLOTS):
        m = i * IR_SLOT_MINUTES
        on = (m < off_min or m >= on_min) if on_min > off_min else on_min <= m < off_min
        if on:
            words[i // 32] |= 1 << (i % 32)
    return words[0], words[1], words[2]


def decode_ir_windows(words: tuple[int, int, int]) -> list[IrWindow]:
    """Turn the mask into ON windows.

    A run touching midnight on both ends is merged into one wrapping window (``on > off``); a
    window that ends at midnight is reported with ``off`` 0. A completely set mask is the single
    window 00:00-00:00 (always on); an empty mask yields no window.
    """
    bits = [bool(words[i // 32] >> (i % 32) & 1) for i in range(IR_SLOTS)]
    runs: list[tuple[int, int]] = []  # slots [start, end)
    i = 0
    while i < IR_SLOTS:
        if not bits[i]:
            i += 1
            continue
        j = i
        while j < IR_SLOTS and bits[j]:
            j += 1
        runs.append((i, j))
        i = j
    if not runs:
        return []
    if runs == [(0, IR_SLOTS)]:
        return [IrWindow(0, 0)]
    wraps = len(runs) > 1 and runs[0][0] == 0 and runs[-1][1] == IR_SLOTS
    out: list[IrWindow] = []
    for idx, (start, end) in enumerate(runs):
        if wraps and idx == 0:
            continue  # merged into the last run
        if wraps and idx == len(runs) - 1:
            out.append(IrWindow(start * IR_SLOT_MINUTES, runs[0][1] * IR_SLOT_MINUTES))
        else:
            off = end * IR_SLOT_MINUTES
            out.append(IrWindow(start * IR_SLOT_MINUTES, 0 if off == DAY_MINUTES else off))
    return out


@dataclass(slots=True, frozen=True)
class IrChange:
    """A schedule write: a new mode, a new ON window, or both.

    ``mode`` None keeps the camera's current mode; ``on_min`` / ``off_min`` None keep its current
    mask (both are given together). So switching the schedule on or off leaves the times untouched,
    and setting a time leaves the mode as it is.
    """

    mode: int | None = None
    on_min: int | None = None
    off_min: int | None = None

    def validate(self) -> None:
        """Raise :class:`SdValueError` for an invalid mode or window (before anything is sent)."""
        if self.mode is not None and self.mode not in (0, IR_MODE_ACTIVE):
            raise SdValueError(f"schedule mode {self.mode} is not 0 or {IR_MODE_ACTIVE}")
        if (self.on_min is None) != (self.off_min is None):
            raise SdValueError("the on and the off time must be given together")
        if self.on_min is not None:
            encode_ir_window(self.on_min, self.off_min)

    def target(self, current: IrSchedule) -> tuple[int, tuple[int, int, int]]:
        """The mode and mask to write: the requested parts, the camera's current values for the rest."""
        self.validate()
        mode = current.mode if self.mode is None else self.mode
        words = current.words if self.on_min is None else encode_ir_window(self.on_min, self.off_min)
        return mode, words

    def matches(self, schedule: IrSchedule) -> bool:
        """True when a read-back schedule carries every requested part."""
        if self.mode is not None and schedule.mode != self.mode:
            return False
        return self.on_min is None or schedule.words == encode_ir_window(self.on_min, self.off_min)


def current_ir_window(words: tuple[int, int, int]) -> IrWindow | None:
    """The single ON window of a mask, or None for an empty, full-day or multi-window mask."""
    windows = decode_ir_windows(words)
    if len(windows) == 1 and windows[0].on_min != windows[0].off_min:
        return windows[0]
    return None


def round_to_slot(minutes: int) -> int:
    """Minutes of the day rounded to the nearest 15 minute slot (24:00 wraps to 00:00)."""
    return (round(minutes / IR_SLOT_MINUTES) * IR_SLOT_MINUTES) % DAY_MINUTES


def ir_with_schedule(current: IrSchedule, mode: int, words: tuple[int, int, int]) -> bytes:
    """The 40 byte payload of the write: the record the camera reported, mode and words replaced."""
    if len(current.raw) < IR_RECORD_LEN:
        raise ShortPacketError(f"settings record has {len(current.raw)} bytes, {IR_RECORD_LEN} needed")
    out = bytearray(current.raw[:IR_RECORD_LEN])
    struct.pack_into("<I", out, _IR_OFF_MODE, mode)
    struct.pack_into("<III", out, _IR_OFF_WORDS, *words)
    return bytes(out)


# ------------------------------------------------------------------- the guarded gate

# The only class 0x0f commands the generic raw command path may send: the two plain reads.
RAW_SD_READS: frozenset[int] = frozenset({SUB_SD_READ, SUB_SD_LIST})


CLASS_REBOOT = 0x50  # device reboot: sub 0, empty payload (only the reboot button sends it)
SUB_REBOOT = 0


def is_guarded_command(cls: int, sub: int) -> bool:
    """True for commands the raw command path must refuse (an allow-list, not a deny-list).

    Of class 0x0f only the reads 0 (status) and 2 (list) pass; every other sub (settings write,
    playback / delete, format, download, thumbnail, frames and anything unknown) is refused, as is
    the IR schedule write 0x13/2 and the reboot class 0x50. The settings read 0x13/1 stays available.
    """
    return (
        (cls == CLASS_SD and sub not in RAW_SD_READS)
        or (cls, sub) == (CLASS_IR, SUB_IR_SET)
        or cls == CLASS_REBOOT
    )


# --- recording download (class 0x0f sub 6 -> sub 7) ------------------------------------------
DOWNLOAD_REQUEST_LEN = 104  # char name[0x64] + u32 offset
_NAME_FIELD_LEN = 0x64
_CHUNK_HEADER_LEN = 0x6C  # name[0x64] + u32 offset + u32 len, then the data
_RECORDING_NAME = re.compile(r"^[0-9A-Za-z_.-]+\.avi$")


def valid_recording_name(name: str) -> bool:
    """True for a plausible recording name: no path parts, ends in .avi, fits the name field."""
    return len(name) < 0x24 and bool(_RECORDING_NAME.match(name))


def build_sd_download(session: int, name: str, offset: int) -> bytes:
    """The download request for the chunk at ``offset`` (``SdValueError`` for an invalid name)."""
    if not valid_recording_name(name) or not 0 <= offset <= 0xFFFFFFFF:
        raise SdValueError("invalid recording name or offset")
    payload = name.encode("ascii").ljust(_NAME_FIELD_LEN, b"\x00") + struct.pack("<I", offset)
    return build_guarded(session, CLASS_SD, SUB_SD_DOWNLOAD, payload)


def parse_sd_chunk(payload: bytes, name: str) -> tuple[int, bytes] | None:
    """Decode a 0x0f/7 payload ``name[0x64], u32 offset, u32 len, data[len]``; None when it is
    malformed or belongs to another recording. Empty data (len 0) is the end of the file."""
    if len(payload) < _CHUNK_HEADER_LEN or _c_string(payload[:_NAME_FIELD_LEN]) != name:
        return None
    offset, length = struct.unpack_from("<II", payload, _NAME_FIELD_LEN)
    if length > len(payload) - _CHUNK_HEADER_LEN:  # length 0 is the end of the file
        return None
    return offset, bytes(payload[_CHUNK_HEADER_LEN : _CHUNK_HEADER_LEN + length])


def riff_total(first: bytes, max_bytes: int) -> int:
    """The length of the file announced by the AVI header at the start of its first chunk.

    The ``Size`` of the recordings list is NOT the file length (it is far too small); the real one is the
    RIFF size (u32 at file offset 4) plus 8. Returns 0 when the header is not usable: no ``RIFF`` / ``AVI ``,
    a size of 0, or one larger than ``max_bytes`` (for example while the clip is still being recorded).
    """
    if len(first) < 12 or first[:4] != b"RIFF" or first[8:12] != b"AVI ":
        return 0
    total = struct.unpack_from("<I", first, 4)[0] + 8
    return total if 12 <= total <= max_bytes else 0


def verify_avi(head: bytes) -> bool:
    """True when ``head`` starts like an AVI (``RIFF``, any size, ``AVI ``). The size field is a
    placeholder on this camera and is ignored."""
    return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI "


def build_guarded(session: int, cls: int, sub: int, payload: bytes = b"", *, confirm_erase: bool = False) -> bytes:
    """Build a record of the guarded commands; ``SdNotAllowedError`` for everything else.

    Builds only 0x0f/0 and 0x0f/2 (empty reads), 0x0f/6 (the 104 byte download request, a read),
    0x0f/1 (exactly 120 bytes), 0x0f/4 (empty AND ``confirm_erase``) and 0x13/2 (exactly 40 bytes).
    The format without ``confirm_erase`` is refused before any record exists.
    """
    payload = bytes(payload)
    allowed = False
    if cls == CLASS_SD and sub in (SUB_SD_READ, SUB_SD_LIST):
        allowed = not payload
    elif cls == CLASS_SD and sub == SUB_SD_WRITE:
        allowed = len(payload) == SD_CONFIG_LEN
    elif cls == CLASS_SD and sub == SUB_SD_FORMAT:
        if not payload and not confirm_erase:
            raise SdNotAllowedError("formatting needs an explicit confirmation")
        allowed = not payload
    elif cls == CLASS_REBOOT and sub == SUB_REBOOT:
        allowed = not payload
    elif cls == CLASS_SD and sub == SUB_SD_DOWNLOAD:
        allowed = len(payload) == DOWNLOAD_REQUEST_LEN
    elif cls == CLASS_IR and sub == SUB_IR_SET:
        allowed = len(payload) == IR_RECORD_LEN
    if not allowed:
        raise SdNotAllowedError(f"class 0x{cls:x} / sub 0x{sub:x} ({len(payload)} bytes) is not an allowed SD command")
    return build_control(session, cls, sub, payload)
