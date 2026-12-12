"""Playback of a recording from the SD card (class 0x0f / sub 3): request builder and frame decoding.

Pure protocol code, no I/O. The camera streams a recording as Motion-JPEG like the live stream
(about 12-15 frames per second). Every JPEG frame is ONE message of the reliable layer (type 3,
subtype 0x00030001, fragments of at most 0x408 bytes, the same framing as the recordings list), and every
frame has to be acknowledged (the session does that). This is NOT the download (class 0x0f / sub 6): the
two paths are separate.

The request is class 0x0f sub 3 with a 120 byte payload ``{u32 op, u32 arg, u32 0, name[0x24]}``. Only four
operations can be built here: 3 play, 4 goto, 5 stop and 7 speed (4 and 7 are not used yet). Operation 2
(delete) cannot be built, and the raw command service still refuses 0x0f/3 (see
:func:`.sdcard.is_guarded_command`), so this module is the only way to send class 0x0f / sub 3.

The reassembler is per message id, NOT the one of the recordings list: that one merges equally sized
messages across repetitions, which would mix up consecutive frames of the same size.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .control import build_control
from .sdcard import (
    _RELIABLE_HEADER_LEN,
    CLASS_SD,
    MAX_RELIABLE_DATAGRAM,
    RELIABLE_MAX_FRAGMENTS,
    SdNotAllowedError,
    is_reliable_control,
    valid_recording_name,
)

SUB_SD_PLAY = 3  # playback control: play / goto / stop / speed
PLAY_OP_PLAY = 3  # arg = start position (unit not verified, 0 = from the beginning)
PLAY_OP_GOTO = 4  # arg = position (not used yet)
PLAY_OP_STOP = 5
PLAY_OP_SPEED = 7  # arg = speed (not used yet)
PLAY_OPS = (PLAY_OP_PLAY, PLAY_OP_GOTO, PLAY_OP_STOP, PLAY_OP_SPEED)  # NOT 2 (delete)
PLAY_REQUEST_LEN = 120
_PLAY_NAME_OFFSET = 0x0C
_PLAY_NAME_LEN = 0x24

_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_SOI_WINDOW = 64  # the JPEG starts within the first bytes of a message (a frame header may precede it)

STREAM_EXPIRY = 5.0  # seconds after which an incomplete frame is dropped (live video: old frames are of no use)
STREAM_MAX_PENDING = 16  # incomplete frames kept at the same time
STREAM_DONE_MEMORY = 256  # finished message ids remembered (a repeated fragment of one is ignored)


class PlaybackNoDataError(ConnectionError):
    """The camera did not start streaming the recording (not every firmware build supports it)."""


class PlaybackBusyError(ConnectionError):
    """A download or another playback holds the transfer lock of the camera."""


class PlaybackFrameError(ValueError):
    """A playback message did not contain a JPEG (for example a control payload)."""


def build_sd_play(session: int, op: int, arg: int = 0, name: str = "") -> bytes:
    """The play request for ``op`` (3 play, 4 goto, 5 stop, 7 speed); ``SdNotAllowedError`` for any other op.

    ``name`` is required for the play op only and must be a valid recording name (``SdNotAllowedError``
    otherwise). The record is built here and not through the guarded allow-list of the raw service, which
    stays closed for class 0x0f / sub 3.
    """
    if op not in PLAY_OPS:
        raise SdNotAllowedError(f"playback operation {op} cannot be built")
    if not 0 <= arg <= 0xFFFFFFFF:
        raise SdNotAllowedError("playback argument out of range")
    payload = bytearray(PLAY_REQUEST_LEN)
    struct.pack_into("<II", payload, 0, op, arg)
    if op == PLAY_OP_PLAY:
        if not valid_recording_name(name) or len(name) >= _PLAY_NAME_LEN:
            raise SdNotAllowedError("invalid recording name")
        payload[_PLAY_NAME_OFFSET : _PLAY_NAME_OFFSET + len(name)] = name.encode("ascii")
    return build_control(session, CLASS_SD, SUB_SD_PLAY, bytes(payload))


def extract_jpeg(message: bytes) -> bytes:
    """The JPEG inside a playback message: SOI within the first 64 bytes up to the last EOI.

    A trailer behind the EOI is cut off. ``PlaybackFrameError`` when the message holds no JPEG.
    """
    start = message.find(_JPEG_SOI, 0, _SOI_WINDOW)
    end = message.rfind(_JPEG_EOI)
    if start < 0 or end < start + 2:
        raise PlaybackFrameError("playback message without a JPEG")
    return bytes(message[start : end + 2])


@dataclass(slots=True)
class _Message:
    """The fragments of one frame (one message id)."""

    updated: float
    count: int
    total: int
    frags: dict[int, bytes] = field(default_factory=dict)  # fragment index -> payload


class StreamReassembler:
    """Reassembles playback frames per message id (the low 16 bits of the pktid).

    Frame layout as for the recordings list (offsets from ``2TEG``): ``+0x08`` session id, ``+0x10`` pktid
    (low 16 bits message id, high 16 bits fragment index), ``+0x14`` length of this fragment, ``+0x18``
    fragment count, ``+0x20`` total length, ``+0x24`` payload. A message is complete when every index is
    there and the lengths add up. The ids of the last finished messages are remembered, so a repeated
    fragment of a finished frame is ignored (the session still acknowledges it). Incomplete frames expire
    after :data:`STREAM_EXPIRY` seconds and their number is bounded.
    """

    def __init__(self, session: int) -> None:
        self.session = session
        self._pending: dict[int, _Message] = {}
        self._done: dict[int, None] = {}  # insertion ordered set of finished ids

    def add(self, raw: bytes, now: float) -> bytes | None:
        """Feed one type 3 record; return the message it completed, if any."""
        if not is_reliable_control(raw) or len(raw) < _RELIABLE_HEADER_LEN:
            return None
        session, _subtype, pktid, fraglen, count = struct.unpack_from("<IIIII", raw, 0x08)
        (total,) = struct.unpack_from("<I", raw, 0x20)
        if session != self.session:
            return None
        msg_id, index = pktid & 0xFFFF, pktid >> 16
        if (
            fraglen == 0
            or not 0 < count <= RELIABLE_MAX_FRAGMENTS
            or index >= count
            or not 0 < total <= MAX_RELIABLE_DATAGRAM
            or len(raw) - _RELIABLE_HEADER_LEN < fraglen
            or msg_id in self._done
        ):
            return None
        for key in [k for k, m in self._pending.items() if now - m.updated > STREAM_EXPIRY]:
            del self._pending[key]
        message = self._pending.get(msg_id)
        if message is None or (message.count, message.total) != (count, total):
            while len(self._pending) >= STREAM_MAX_PENDING:  # bound what a flood can use
                del self._pending[min(self._pending, key=lambda k: self._pending[k].updated)]
            message = self._pending[msg_id] = _Message(now, count, total)
        message.updated = now
        message.frags.setdefault(index, bytes(raw[_RELIABLE_HEADER_LEN : _RELIABLE_HEADER_LEN + fraglen]))
        if len(message.frags) < count:
            return None
        del self._pending[msg_id]
        self._remember(msg_id)
        data = b"".join(message.frags[i] for i in range(count))
        return data if len(data) == total else None

    def _remember(self, msg_id: int) -> None:
        """Note a finished message id (the oldest ones are forgotten)."""
        self._done[msg_id] = None
        while len(self._done) > STREAM_DONE_MEMORY:
            del self._done[next(iter(self._done))]
