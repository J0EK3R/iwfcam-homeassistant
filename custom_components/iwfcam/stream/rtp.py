"""RTP packetisers: JPEG video (RFC 2435, payload type 26) and PCMU audio (type 0).

:func:`parse_jpeg` walks the header segments of a camera JPEG (the camera
inserts legal 0xFF fill bytes between them) and extracts what RTP/JPEG needs:
size, sampling type, restart interval, the quantisation tables and the entropy
coded scan data. Images that RTP/JPEG cannot carry (not baseline, not 8 bit, not
3 components, size not a multiple of 8 or 2040 and more, unknown sampling) raise
:class:`UnsupportedJpegError`. The packetiser sends the quantisation tables in
the first packet of every frame (Q = 255), so the receiver needs no table
negotiation; Huffman tables are the standard ones the camera uses too.

Port of ``internal/output/jpeg.go`` of the Go bridge plus the RFC 2435 payload
format that the bridge gets from its RTP library.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

RTP_VERSION_BYTE = 0x80  # version 2, no padding, no extension, no CSRC
PT_PCMU = 0
PT_JPEG = 26
VIDEO_CLOCK = 90_000  # Hz
AUDIO_CLOCK = 8_000  # Hz
MAX_PAYLOAD = 1300  # bytes of payload per RTP packet (header excluded)
PCMU_PACKET_SAMPLES = 160  # 20 ms

_JPEG_HEADER_LEN = 8
_RESTART_HEADER_LEN = 4
_Q_TABLE_HEADER_LEN = 4
_Q_WITH_TABLES = 255  # "tables follow in the first packet"
_TYPE_422 = 0  # RFC 2435 type for 4:2:2 (Y sampling 2x1)
_TYPE_420 = 1  # RFC 2435 type for 4:2:0 (Y sampling 2x2)
_TYPE_RESTART_FLAG = 64


class UnsupportedJpegError(ValueError):
    """The JPEG cannot be carried by RTP/JPEG."""


@dataclass(slots=True, frozen=True)
class ParsedJpeg:
    """The parts of a JPEG that RTP/JPEG transports."""

    width: int
    height: int
    type: int  # RFC 2435 type 0 (4:2:2) or 1 (4:2:0); +64 with restart markers
    restart_interval: int  # DRI value, 0 without restart markers
    tables: bytes  # 8-bit quantisation tables in the order of their ids (64 bytes each)
    scan: bytes  # entropy coded data after the SOS header, without the EOI marker


def parse_jpeg(src: bytes) -> ParsedJpeg:
    """Split a baseline JPEG into the pieces for RTP/JPEG."""
    if len(src) < 4 or src[0] != 0xFF or src[1] != 0xD8:
        raise UnsupportedJpegError("no SOI")
    pos = 2
    tables: dict[int, bytes] = {}
    restart = 0
    sof: tuple[int, int, int] | None = None  # width, height, type
    while True:
        while pos + 1 < len(src) and src[pos] == 0xFF and src[pos + 1] == 0xFF:
            pos += 1  # fill bytes: 0xFF may be repeated before a marker
        if pos + 4 > len(src) or src[pos] != 0xFF:
            raise UnsupportedJpegError("truncated header")
        marker = src[pos + 1]
        seg_len = (src[pos + 2] << 8) | src[pos + 3]  # includes the two length bytes
        if seg_len < 2 or pos + 2 + seg_len > len(src):
            raise UnsupportedJpegError("bad segment length")
        body = src[pos + 4 : pos + 2 + seg_len]
        pos += 2 + seg_len
        if marker in (0xC1, 0xC2):
            raise UnsupportedJpegError("not baseline")
        if marker == 0xC0:
            sof = _parse_sof(body)
        elif marker == 0xDB:
            _collect_tables(body, tables)
        elif marker == 0xDD and len(body) == 2:
            restart = (body[0] << 8) | body[1]
        elif marker == 0xDA:  # start of scan: the rest is entropy coded data
            break
    if sof is None or not tables:
        raise UnsupportedJpegError("missing SOF or quantisation table")
    scan = src[pos:]
    if scan.endswith(b"\xff\xd9"):
        scan = scan[:-2]  # receivers add the EOI marker themselves
    width, height, jtype = sof
    if restart:
        jtype |= _TYPE_RESTART_FLAG
    return ParsedJpeg(width, height, jtype, restart, b"".join(tables[i] for i in sorted(tables)), scan)


def _parse_sof(body: bytes) -> tuple[int, int, int]:
    """Validate a SOF0 payload and return width, height and the RFC 2435 type."""
    if len(body) != 15 or body[0] != 8 or body[5] != 3:
        raise UnsupportedJpegError("need 8-bit, 3 components")
    height = (body[1] << 8) | body[2]
    width = (body[3] << 8) | body[4]
    if width == 0 or height == 0 or width % 8 or height % 8 or width >= 2040 or height >= 2040:
        raise UnsupportedJpegError(f"size {width}x{height}")
    # Component 1 (Y) sampling factors; chroma must be 1x1 (components 2 and 3).
    y_sampling, cb_sampling, cr_sampling = body[7], body[10], body[13]
    if cb_sampling != 0x11 or cr_sampling != 0x11:
        raise UnsupportedJpegError("chroma sampling not 1x1")
    if y_sampling == 0x21:
        return width, height, _TYPE_422
    if y_sampling == 0x22:
        return width, height, _TYPE_420
    raise UnsupportedJpegError(f"sampling {y_sampling:#x}")


def _collect_tables(body: bytes, tables: dict[int, bytes]) -> None:
    """Add the 8-bit quantisation tables of one DQT segment (several may be inside)."""
    pos = 0
    while pos < len(body):
        precision, table_id = body[pos] >> 4, body[pos] & 0x0F
        if precision != 0 or pos + 65 > len(body):
            raise UnsupportedJpegError("only 8-bit quantisation tables")
        tables[table_id] = bytes(body[pos + 1 : pos + 65])
        pos += 65


class RtpJpegPacketizer:
    """Turns parsed JPEGs into RTP packets (RFC 2435)."""

    def __init__(self, ssrc: int, sequence: int, timestamp_offset: int) -> None:
        self._ssrc = ssrc
        self._sequence = sequence & 0xFFFF
        self._offset = timestamp_offset & 0xFFFFFFFF
        self.packets = 0  # sent packets, for RTCP and statistics

    def timestamp(self, pts_us: int) -> int:
        """RTP time stamp (90 kHz) of a timeline time."""
        return (self._offset + pts_us * VIDEO_CLOCK // 1_000_000) & 0xFFFFFFFF

    def packetize(self, jpeg: ParsedJpeg, pts_us: int) -> list[bytes]:
        """All RTP packets of one frame; the last one carries the marker bit."""
        timestamp = self.timestamp(pts_us)
        packets: list[bytes] = []
        offset = 0
        scan = jpeg.scan
        while True:
            head = bytearray(struct.pack(">B3sBBBB", 0, offset.to_bytes(3, "big"), jpeg.type, _Q_WITH_TABLES,
                                         jpeg.width // 8, jpeg.height // 8))
            if jpeg.type & _TYPE_RESTART_FLAG:
                head += struct.pack(">HH", jpeg.restart_interval, 0xFFFF)  # F=1, L=1, count 0x3FFF
            if offset == 0:
                head += struct.pack(">BBH", 0, 0, len(jpeg.tables)) + jpeg.tables
            chunk = scan[offset : offset + max(MAX_PAYLOAD - len(head), 1)]
            offset += len(chunk)
            last = offset >= len(scan)
            packets.append(self._rtp(PT_JPEG, last, timestamp, bytes(head) + chunk))
            if last:
                break
        return packets

    def _rtp(self, payload_type: int, marker: bool, timestamp: int, payload: bytes) -> bytes:
        """Prefix a payload with the 12-byte RTP header and advance the sequence number."""
        header = struct.pack(
            ">BBHII", RTP_VERSION_BYTE, (0x80 if marker else 0) | payload_type, self._sequence, timestamp, self._ssrc
        )
        self._sequence = (self._sequence + 1) & 0xFFFF
        self.packets += 1
        return header + payload


class PcmuPacketizer:
    """Cuts a PCMU byte stream into 20 ms RTP packets (160 samples)."""

    def __init__(self, ssrc: int, sequence: int, timestamp_offset: int) -> None:
        self._ssrc = ssrc
        self._sequence = sequence & 0xFFFF
        self._offset = timestamp_offset & 0xFFFFFFFF
        self._pending = b""  # samples that do not fill a packet yet
        self._next_sample = 0  # sample clock of the first byte in ``_pending``
        self.packets = 0

    def timestamp(self, pts_us: int) -> int:
        """RTP time stamp (8 kHz) of a timeline time."""
        return (self._offset + pts_us * AUDIO_CLOCK // 1_000_000) & 0xFFFFFFFF

    def packetize(self, pcmu: bytes, pts_us: int, resync: bool) -> list[bytes]:
        """Packets for one decoded block; ``resync`` restarts the clock at ``pts_us``."""
        if resync:
            self._pending = b""  # a gap or jump: the old remainder does not belong to the new position
            self._next_sample = pts_us * AUDIO_CLOCK // 1_000_000
        data = self._pending + pcmu
        out: list[bytes] = []
        pos = 0
        while len(data) - pos >= PCMU_PACKET_SAMPLES:
            header = struct.pack(
                ">BBHII", RTP_VERSION_BYTE, PT_PCMU, self._sequence,
                (self._offset + self._next_sample) & 0xFFFFFFFF, self._ssrc,
            )
            out.append(header + data[pos : pos + PCMU_PACKET_SAMPLES])
            pos += PCMU_PACKET_SAMPLES
            self._next_sample += PCMU_PACKET_SAMPLES
            self._sequence = (self._sequence + 1) & 0xFFFF
            self.packets += 1
        self._pending = data[pos:]
        return out
