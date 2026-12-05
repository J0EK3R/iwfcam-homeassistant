"""Media records (type 3), ACK records (type 4) and the video frame reassembly.

Port of ``internal/protocol/media.go`` and ``reassembler.go``. Audio packets are
only parsed so that they can be acknowledged: Home Assistant shows the camera as
an MJPEG picture stream, audio stays the job of the go2rtc bridge.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .packet import RECORD_ACK, ShortPacketError, build_record

# Offsets inside a media record (absolute).
_OFF_FLAGS = 0x0C  # u16: 2 on audio records would mean Opus
_OFF_SUBTYPE = 0x0E  # u16: 0 video fragment, 1/2 audio packet
_OFF_VIDEO_FRAME_ID = 0x10  # u16
_OFF_VIDEO_INDEX = 0x12  # u16 fragment index
_OFF_VIDEO_CHUNK = 0x14  # u32 chunk length (without the frame header)
_OFF_VIDEO_HEADER = 0x18  # 16-byte frame header, fragment 0 only
_OFF_AUDIO_ID = 0x10  # u32
_OFF_AUDIO_LEN = 0x14  # u32
_OFF_AUDIO_TS = 0x18  # u32 camera timestamp in ms
_OFF_AUDIO_DATA = 0x1C
_FRAME_HEADER_LEN = 16
_MAX_CHUNK_LEN = 0x408  # largest chunk the camera sends (1032 bytes)

# Limits of the reassembly (same values as the Go bridge).
MAX_FRAME_LEN = 0x204000  # largest frame length the camera may announce
MAX_FRAGMENTS = 2048  # largest fragment count per frame
_MAX_IN_FLIGHT = 8  # frames being assembled at the same time
FRAME_TIMEOUT = 1.0  # seconds without a new fragment before a frame is dropped
_RECENT_DONE = 16  # remembered completed ids, to ignore late duplicates

# Largest number of items in one ACK record (u8 count field).
_MAX_ACK_ITEMS = 255


class OpusAudioError(ShortPacketError):
    """Audio packet carries Opus instead of IMA-ADPCM (not supported)."""


class BadJpegError(ValueError):
    """A frame payload is not a well-formed MJPEG frame."""


@dataclass(slots=True, frozen=True)
class FrameHeader:
    """16-byte header at the start of fragment 0 of every frame."""

    length: int  # frame length including the codec trailer
    count: int  # number of fragments of the frame
    width: int
    height: int
    timestamp_ms: int  # camera uptime in milliseconds


@dataclass(slots=True, frozen=True)
class VideoFragment:
    """One decoded video fragment record."""

    frame_id: int
    index: int
    header: FrameHeader | None  # only for fragment 0
    data: bytes


@dataclass(slots=True, frozen=True)
class AudioPacket:
    """One decoded audio packet (single record)."""

    frame_id: int
    timestamp_ms: int
    data: bytes


@dataclass(slots=True, frozen=True)
class Frame:
    """A completely reassembled video frame."""

    id: int
    header: FrameHeader
    payload: bytes  # frame bytes including the codec specific trailer


def parse_media(raw: bytes) -> VideoFragment | AudioPacket:
    """Decode a type 3 record.

    Layout (absolute offsets)::

        0x08 u32 session | 0x0c u16 flags | 0x0e u16 subtype
        video (subtype 0): 0x10 u16 frame id | 0x12 u16 fragment index |
          0x14 u32 chunk length | fragment 0: 0x18 frame header (16 bytes),
          data from 0x28; other fragments: data from 0x18
        audio (subtype 1): 0x10 u32 id | 0x14 u32 length | 0x18 u32 ms | 0x1c data

    Unknown subtypes and truncated records raise :class:`ShortPacketError`.
    """
    if len(raw) < _OFF_SUBTYPE + 2:
        raise ShortPacketError("media record too short")
    (subtype,) = struct.unpack_from("<H", raw, _OFF_SUBTYPE)
    if subtype == 0:
        return _parse_video(raw)
    if subtype in (1, 2):
        (flags,) = struct.unpack_from("<H", raw, _OFF_FLAGS)
        return _parse_audio(raw, opus=subtype == 2 or flags == 2)
    raise ShortPacketError(f"unknown media subtype {subtype}")


def _parse_video(raw: bytes) -> VideoFragment:
    """Decode a video fragment (subtype 0)."""
    if len(raw) < _OFF_VIDEO_HEADER:
        raise ShortPacketError("video fragment too short")
    frame_id, index, chunk = struct.unpack_from("<HHI", raw, _OFF_VIDEO_FRAME_ID)
    if chunk > _MAX_CHUNK_LEN:
        raise ShortPacketError("video chunk too long")
    start = _OFF_VIDEO_HEADER
    header = None
    if index == 0:
        if len(raw) < _OFF_VIDEO_HEADER + _FRAME_HEADER_LEN:
            raise ShortPacketError("frame header truncated")
        length, count, width, height, ts = struct.unpack_from("<IIHHI", raw, _OFF_VIDEO_HEADER)
        header = FrameHeader(length, count, width, height, ts)
        start += _FRAME_HEADER_LEN
    if start + chunk > len(raw):
        raise ShortPacketError("video chunk truncated")
    return VideoFragment(frame_id, index, header, bytes(raw[start : start + chunk]))


def _parse_audio(raw: bytes, opus: bool) -> AudioPacket:
    """Decode an audio packet (subtype 1/2); Opus raises :class:`OpusAudioError`."""
    if len(raw) < _OFF_AUDIO_DATA:
        raise ShortPacketError("audio packet too short")
    frame_id, length, ts = struct.unpack_from("<III", raw, _OFF_AUDIO_ID)
    if opus:
        # The id is still needed for the ACK, so it travels inside the error.
        err = OpusAudioError("opus audio not supported")
        err.frame_id = frame_id  # type: ignore[attr-defined]
        raise err
    if _OFF_AUDIO_DATA + length > len(raw):
        raise ShortPacketError("audio data truncated")
    return AudioPacket(frame_id, ts, bytes(raw[_OFF_AUDIO_DATA : _OFF_AUDIO_DATA + length]))


def build_acks(session: int, counter: int, ids: list[int]) -> tuple[list[bytes], int]:
    """Return ACK records for the completed frame ids and the new ACK counter.

    Layout after the record header::

        0x08 u32 session | 0x0c u8 counter | 0x0d,0x0e 0 | 0x0f u8 item count
        0x10 items of 8 bytes: 01 02 00 00 | u16 frame id | ff ff

    ``counter`` is the running ACK number; it is incremented per record.
    """
    out: list[bytes] = []
    pos = 0
    while pos < len(ids):
        chunk = ids[pos : pos + _MAX_ACK_ITEMS]
        pos += len(chunk)
        counter = (counter + 1) & 0xFF
        body = bytearray(struct.pack("<IBBBB", session, counter, 0, 0, len(chunk)))
        for frame_id in chunk:
            body += b"\x01\x02\x00\x00" + struct.pack("<H", frame_id & 0xFFFF) + b"\xff\xff"
        out.append(build_record(RECORD_ACK, bytes(body)))
    return out, counter


def strip_jpeg_trailer(payload: bytes) -> bytes:
    """Return the plain JPEG of an MJPEG frame payload.

    The camera appends a 5-byte trailer (one pad byte + JPEG length as u32 LE).
    Payloads that already end with the EOI marker are returned unchanged.
    """
    if len(payload) < 6 or payload[0] != 0xFF or payload[1] != 0xD8:
        raise BadJpegError("frame does not start with SOI")
    (jpeg_len,) = struct.unpack_from("<I", payload, len(payload) - 4)
    if 2 < jpeg_len <= len(payload) - 4 and payload[jpeg_len - 2 : jpeg_len] == b"\xff\xd9":
        return payload[:jpeg_len]
    if payload[-2:] == b"\xff\xd9":
        return payload  # no trailer present
    raise BadJpegError("frame does not end with EOI")


def _id_newer(a: int, b: int) -> bool:
    """True when 16-bit frame id ``a`` is newer than ``b`` (wrap-around aware)."""
    diff = (a - b) & 0xFFFF
    return 0 < diff < 0x8000


@dataclass(slots=True)
class _Pending:
    """A frame that is being assembled."""

    last: float  # arrival time of the last new fragment
    header: FrameHeader | None = None
    chunks: list[bytes | None] = field(default_factory=list)  # by fragment index
    received: int = 0


@dataclass(slots=True)
class ReassemblerStats:
    """Counters of the reassembly."""

    frames_ok: int = 0  # completed frames
    frames_dropped: int = 0  # frames discarded incomplete
    bad_fragments: int = 0  # fragments rejected (bad index, oversized header)


class Reassembler:
    """Collects video fragments until a frame is complete.

    Missing fragments are not requested again: an incomplete frame is dropped
    after :data:`FRAME_TIMEOUT` or as soon as a newer frame completes.
    """

    def __init__(self) -> None:
        self._frames: dict[int, _Pending] = {}
        self._done: list[int] = []  # ring of recently completed ids
        self.stats = ReassemblerStats()

    def add(self, frag: VideoFragment, now: float) -> Frame | None:
        """Store a fragment; return the frame when it became complete."""
        self.expire(now)
        if frag.frame_id in self._done:
            return None  # late duplicate of a frame that was already delivered
        hdr = frag.header
        if hdr is not None and (
            hdr.count == 0
            or hdr.count > MAX_FRAGMENTS
            or hdr.length == 0
            or hdr.length > MAX_FRAME_LEN
        ):
            self.stats.bad_fragments += 1
            return None
        pending = self._frames.get(frag.frame_id)
        if pending is None:
            if len(self._frames) >= _MAX_IN_FLIGHT:
                self._evict_oldest()
            pending = _Pending(last=now)
            self._frames[frag.frame_id] = pending
        if hdr is not None:
            pending.header = hdr
            if len(pending.chunks) > hdr.count:  # parked fragments exceed the count
                del self._frames[frag.frame_id]
                self.stats.bad_fragments += 1
                return None
            pending.chunks.extend([None] * (hdr.count - len(pending.chunks)))
        if not self._store(pending, frag):
            return None
        pending.last = now
        if pending.header is None or pending.received < len(pending.chunks):
            return None
        return self._complete(frag.frame_id, pending)

    def _store(self, pending: _Pending, frag: VideoFragment) -> bool:
        """Put a fragment into its slot; False for bad indexes and duplicates."""
        idx = frag.index
        if idx >= MAX_FRAGMENTS or (pending.header is not None and idx >= len(pending.chunks)):
            self.stats.bad_fragments += 1
            return False
        if idx >= len(pending.chunks):  # header not seen yet: grow on demand
            pending.chunks.extend([None] * (idx + 1 - len(pending.chunks)))
        if pending.chunks[idx] is not None:
            return False  # duplicate
        pending.chunks[idx] = frag.data
        pending.received += 1
        return True

    def _complete(self, frame_id: int, pending: _Pending) -> Frame | None:
        """Deliver a complete frame and drop older unfinished ones."""
        del self._frames[frame_id]
        self._remember(frame_id)
        for other in [i for i in self._frames if _id_newer(frame_id, i)]:
            del self._frames[other]
            self.stats.frames_dropped += 1
        assert pending.header is not None
        payload = b"".join(c for c in pending.chunks if c is not None)
        if len(payload) < pending.header.length:
            self.stats.frames_dropped += 1  # fragments shorter than announced
            return None
        self.stats.frames_ok += 1
        return Frame(frame_id, pending.header, payload[: pending.header.length])

    def expire(self, now: float) -> None:
        """Drop frames that did not get a new fragment for FRAME_TIMEOUT."""
        for frame_id in [i for i, p in self._frames.items() if now - p.last > FRAME_TIMEOUT]:
            del self._frames[frame_id]
            self.stats.frames_dropped += 1

    def _evict_oldest(self) -> None:
        """Drop the oldest frame in flight to make room for a new one."""
        oldest: int | None = None
        for frame_id in self._frames:
            if oldest is None or _id_newer(oldest, frame_id):
                oldest = frame_id
        if oldest is not None:
            del self._frames[oldest]
            self.stats.frames_dropped += 1

    def _remember(self, frame_id: int) -> None:
        """Remember a completed id so late duplicates are ignored."""
        self._done.append(frame_id)
        if len(self._done) > _RECENT_DONE:
            self._done.pop(0)
