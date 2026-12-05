"""Datagram framing of the iWFCam LAN protocol ("TEG").

Two layers exist:

* ``1TEG``: device search and login. Header = magic, u16 command, u16 payload length.
* ``2TEG``: records inside a logged-in session. Header = magic, u16 record type,
  u16 length of the rest. One datagram may carry several records back to back.

All integers are little endian unless a field is documented as big endian (BE).
The layouts are documented in ``docs/protocol.md`` of the iwfcam-bridge repository;
this module is a straight port of ``internal/protocol/packet.go``.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

# Datagram magics (first four bytes of every packet).
MAGIC_LOGIN = b"1TEG"  # search and login layer
MAGIC_SESSION = b"2TEG"  # session layer (control, media, ACK)

# UDP port the camera listens on for search requests.
DEFAULT_SEARCH_PORT = 10104

# Commands of the "1TEG" layer (u16 at offset 4).
CMD_SEARCH_REQUEST = 0x000B
CMD_SEARCH_REPLY = 0x000C
CMD_CONNECT_REQUEST = 0x000D
CMD_CONNECT_RESPONSE = 0x000E

# Record types of the "2TEG" layer (u16 at offset 4).
RECORD_CONTROL = 1  # control command (client -> camera, or camera originated)
RECORD_CONTROL_RESPONSE = 2  # answer to a control command
RECORD_MEDIA = 3  # video fragment or audio packet
RECORD_ACK = 4  # acknowledgement (client -> camera)

# Size of the "2TEG" header: magic, u16 type, u16 length.
RECORD_HEADER_LEN = 8


class ShortPacketError(ValueError):
    """Raised for datagrams that are too short or otherwise malformed."""


@dataclass(slots=True, frozen=True)
class Record:
    """One "2TEG" record.

    ``raw`` holds the complete record including its 8-byte header, so all offsets
    used in this package are absolute record offsets (byte 0 = first magic byte).
    """

    type: int
    raw: bytes


def split_records(datagram: bytes) -> list[Record]:
    """Split a datagram into its "2TEG" records.

    Splitting stops silently at the first truncated or foreign record, so the
    result only contains complete records (same behaviour as the Go bridge).
    """
    records: list[Record] = []
    view = memoryview(datagram)
    pos = 0
    end = len(datagram)
    while end - pos >= RECORD_HEADER_LEN and bytes(view[pos : pos + 4]) == MAGIC_SESSION:
        rec_type, length = struct.unpack_from("<HH", datagram, pos + 4)
        total = RECORD_HEADER_LEN + length  # the length field counts the rest only
        if pos + total > end:
            break  # truncated record: drop it and everything after it
        records.append(Record(rec_type, bytes(view[pos : pos + total])))
        pos += total
    return records


def build_login_header(cmd: int, payload_len: int) -> bytearray:
    """Return the 8-byte header of a "1TEG" packet."""
    header = bytearray(MAGIC_LOGIN)
    header += struct.pack("<HH", cmd, payload_len)
    return header


def build_record(rec_type: int, body: bytes) -> bytes:
    """Return a complete "2TEG" record whose body (after the header) is ``body``."""
    return MAGIC_SESSION + struct.pack("<HH", rec_type, len(body)) + bytes(body)


def c_string(data: bytes) -> str:
    """Return ``data`` up to the first NUL byte, decoded leniently as text."""
    nul = data.find(b"\x00")
    if nul >= 0:
        data = data[:nul]
    return data.decode("ascii", errors="replace")
