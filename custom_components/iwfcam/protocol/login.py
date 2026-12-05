"""Login request (cmd 0x000d) and response (cmd 0x000e).

There is no challenge and no encryption: the password travels in a 16-byte
field, either as plain text or in the hashed form of :mod:`.password`.
Port of ``internal/protocol/login.go``.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

from .packet import (
    CMD_CONNECT_REQUEST,
    CMD_CONNECT_RESPONSE,
    MAGIC_LOGIN,
    ShortPacketError,
    build_login_header,
)
from .password import PASSWORD_FIELD_LEN

# Login result codes (u32 at offset 0x14 of the response).
RESULT_OK = 0
RESULT_INVALID_ID = 1  # ids or addresses rejected
RESULT_FULL = 2  # all 8 session slots are in use
RESULT_WRONG_PASSWORD = 3

# Size of the login request (no user name field).
LOGIN_REQUEST_LEN = 48


class LoginError(Exception):
    """Base class of all login failures."""


class AuthError(LoginError):
    """The camera rejected the password (result 3)."""


class SessionsFullError(LoginError):
    """The camera has no free session slot (result 2)."""


class LoginRefusedError(LoginError):
    """Any other non-zero login result."""


class LoginTimeoutError(LoginError):
    """The camera did not answer the login request."""


@dataclass(slots=True, frozen=True)
class LoginResponse:
    """Decoded login response."""

    result: int  # RESULT_OK ... RESULT_WRONG_PASSWORD
    session: int  # session id (1..8): first field of every session record


def build_login_request(
    *,
    id1: int,
    id2: int,
    local_ip: str | None,
    local_port: int,
    password: bytes,
) -> bytes:
    """Return the 48-byte login request.

    Layout::

        0x00 "1TEG" | 0x04 u16 0x000d | 0x06 u16 40
        0x08 u32 id0 (0) | 0x0c u32 id1 | 0x10 u32 id2
        0x14 u32 public IP (0 on the LAN) | 0x18 u16 public port (0)
        0x1a u16 BE local UDP port | 0x1c u32 local IPv4 (network order)
        0x20 char[16] password
    """
    if len(password) != PASSWORD_FIELD_LEN:
        raise ValueError("password field must be 16 bytes")
    packet = build_login_header(CMD_CONNECT_REQUEST, LOGIN_REQUEST_LEN - 8)
    packet += struct.pack("<III", 0, id1, id2)  # id0 is only learned from a server
    packet += b"\x00" * 6  # public IP and public port: unused on the LAN
    packet += struct.pack(">H", local_port)  # where the camera sends the media
    # The camera sends media to this address; 0.0.0.0 when it is unknown.
    packet += ipaddress.IPv4Address(local_ip or "0.0.0.0").packed
    packet += password
    return bytes(packet)


def parse_login_response(datagram: bytes) -> LoginResponse:
    """Decode a login response: result at 0x14, session id at 0x18."""
    if (
        len(datagram) < 0x1C
        or datagram[:4] != MAGIC_LOGIN
        or struct.unpack_from("<H", datagram, 4)[0] != CMD_CONNECT_RESPONSE
    ):
        raise ShortPacketError("not a login response")
    result, session = struct.unpack_from("<II", datagram, 0x14)
    return LoginResponse(result, session)


def result_error(result: int) -> LoginError | None:
    """Map a login result code to the matching exception (None for success)."""
    if result == RESULT_OK:
        return None
    if result == RESULT_WRONG_PASSWORD:
        return AuthError("camera rejected the password")
    if result == RESULT_FULL:
        return SessionsFullError("camera has no free session slot")
    return LoginRefusedError(f"camera refused the login (result {result})")
