"""Control records (type 1) and their answers (type 2).

Layout after the record header::

    0x08 u32 session | 0x0c u32 class | 0x10 u32 sub
    0x14 u32 n (payload length) | 0x18 u32 0 | 0x1c payload[n]

Only three commands are known so far (live, heartbeat, time sync). Everything
else the official app can do (IR light, password, sleep mode, ...) still has to
be decoded from captures; see ``docs/reverse-engineering.md``. Until then
:func:`build_control` together with the ``iwfcam.send_raw_command`` service lets
you try out candidate commands. Port of ``internal/protocol/control.go``.
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from datetime import datetime

from .packet import RECORD_CONTROL, ShortPacketError, build_record

# Media selection bits of the live request.
LIVE_VIDEO = 1 << 0
LIVE_AUDIO = 1 << 1

# Known control classes and sub commands.
CLASS_LIVE = 0x00
SUB_LIVE = 1
SUB_STREAM_PARAMS = 0x0B  # camera -> client answer to the live request
CLASS_HEARTBEAT = 0x02
SUB_HEARTBEAT = 0
CLASS_TIME_SYNC = 0x15
SUB_TIME_SYNC = 2
# Logout: the official app sends class 3 / sub 1 (no payload) twice before every
# new login and when it leaves the camera; the session port stays the same, so
# it is not a reboot. Seen in an app capture (PCAPdroid), answer not captured.
CLASS_LOGOUT = 0x03
SUB_LOGOUT = 1

# Offset of the payload inside a control record.
CONTROL_PAYLOAD_OFFSET = 0x1C


def build_control(session: int, cls: int, sub: int, payload: bytes = b"") -> bytes:
    """Return a complete control record (type 1)."""
    body = struct.pack("<IIIII", session, cls, sub, len(payload), 0) + bytes(payload)
    return build_record(RECORD_CONTROL, body)


def build_live(session: int, mask: int) -> bytes:
    """Live request: class 0, sub 1, payload ``u32 channel (0), u32 mask``.

    Mask bit 0 selects video, bit 1 audio; mask 0 stops the stream.
    """
    payload = struct.pack("<II", 0, mask & 3)  # channel 0 = main stream
    return build_control(session, CLASS_LIVE, SUB_LIVE, payload)


def build_heartbeat(session: int, counter: int) -> bytes:
    """Heartbeat: class 2, sub 0, payload ``u32 0, u16 counter, u16 0``."""
    payload = struct.pack("<IHH", 0, counter & 0xFFFF, 0)
    return build_control(session, CLASS_HEARTBEAT, SUB_HEARTBEAT, payload)


def build_logout(session: int) -> bytes:
    """Logout: class 3, sub 1, no payload. Frees the session slot at once."""
    return build_control(session, CLASS_LOGOUT, SUB_LOGOUT)


def build_time_sync(session: int, now: float | None = None) -> bytes:
    """Time sync: class 0x15, sub 2, eight u32.

    Fields: year, month, day, hour, minute, second (local time), unix time, 0.
    The camera has no clock source of its own when its internet access is blocked.
    """
    ts = time.time() if now is None else now
    lt = datetime.fromtimestamp(ts)  # local time of the Home Assistant host
    payload = struct.pack(
        "<8I", lt.year, lt.month, lt.day, lt.hour, lt.minute, lt.second, int(ts), 0
    )
    return build_control(session, CLASS_TIME_SYNC, SUB_TIME_SYNC, payload)


@dataclass(slots=True, frozen=True)
class ControlRecord:
    """A decoded control record (type 1) or control answer (type 2)."""

    type: int  # RECORD_CONTROL or RECORD_CONTROL_RESPONSE
    session: int
    cls: int
    sub: int
    payload: bytes  # payload as announced by the length field (clipped to the record)
    raw: bytes  # the complete record, header included


def parse_control(rec_type: int, raw: bytes) -> ControlRecord:
    """Decode the common fields and the payload of a type 1 or 2 record."""
    if len(raw) < CONTROL_PAYLOAD_OFFSET:
        raise ShortPacketError("control record too short")
    session, cls, sub, length = struct.unpack_from("<IIII", raw, 0x08)
    payload = raw[CONTROL_PAYLOAD_OFFSET : CONTROL_PAYLOAD_OFFSET + length]
    return ControlRecord(rec_type, session, cls, sub, bytes(payload), bytes(raw))
