"""Password encodings accepted by the camera in the login request.

The 16-byte password field holds either the plain text password (at most 15
bytes, NUL padded) or its hashed form: a TAB (0x09) followed by the lower-case
hex of ``((RSHash & 0xFFFF) << 32) | JSHash``. The empty password is ``"\\t0"``.
All arithmetic is 32 bit with wrap-around. Port of ``internal/protocol/password.go``.
"""

from __future__ import annotations

# Size of the password field in the login request.
PASSWORD_FIELD_LEN = 16

# Longest password that fits the field as plain text (one byte for the NUL).
MAX_PASSWORD_LEN = PASSWORD_FIELD_LEN - 1

# Factory password of the cameras.
DEFAULT_CAMERA_PASSWORD = "8888"

# Mask for 32 bit wrap-around arithmetic.
_U32 = 0xFFFFFFFF


class PasswordTooLongError(ValueError):
    """Raised for passwords that do not fit the 16-byte login field."""


def rs_hash(data: bytes) -> int:
    """First string hash: multiplier starts at 0xF8C9, times 0x5C6B7 per byte."""
    a = 0xF8C9
    h = 0
    for c in data:
        h = (h * a + c) & _U32
        a = (a * 0x5C6B7) & _U32
    return h


def js_hash(data: bytes) -> int:
    """Second string hash: seed 0x4E67C6A7, ``h ^= (h << 5) + c + (h >> 2)``."""
    h = 0x4E67C6A7
    for c in data:
        h ^= (((h << 5) & _U32) + c + (h >> 2)) & _U32
    return h


def hashed_password(password: str) -> str:
    """Return the hashed login string for ``password`` (TAB + hex)."""
    if password == "":
        return "\t0"
    raw = password.encode("utf-8")
    value = ((rs_hash(raw) & 0xFFFF) << 32) | js_hash(raw)
    return f"\t{value:x}"


def password_field(password: str, hashed: bool) -> bytes:
    """Return the 16-byte, NUL padded password field for the login request.

    With ``hashed`` the hashed form is used, otherwise the plain text. Passwords
    longer than 15 bytes are rejected because the camera cannot store them.
    """
    raw = password.encode("utf-8")
    if len(raw) > MAX_PASSWORD_LEN:
        raise PasswordTooLongError("password longer than 15 bytes")
    text = hashed_password(password).encode("ascii") if hashed else raw
    return text.ljust(PASSWORD_FIELD_LEN, b"\x00")


# Printable ASCII range allowed in a camera password (space .. tilde).
_PRINTABLE_FIRST = 0x20
_PRINTABLE_LAST = 0x7E


def is_printable_ascii(text: str) -> bool:
    """True when every character is printable ASCII (0x20..0x7e)."""
    return all(_PRINTABLE_FIRST <= ord(c) <= _PRINTABLE_LAST for c in text)


def validate_new_password(new: str, current: str | None) -> str | None:
    """Check a new camera password; return an error key or None when it is fine.

    The result is a translation key, never a message: the password itself must
    not end up in an exception text or a log line. Rules: not empty, printable
    ASCII without leading / trailing space (front ends strip them), at most
    15 characters (== bytes), different from the ``current`` password.
    """
    if not new:
        return "password_empty"
    if not is_printable_ascii(new) or new != new.strip(" "):
        return "password_not_ascii"
    if len(new) > MAX_PASSWORD_LEN:
        return "password_too_long"
    if new == current:
        return "password_unchanged"
    return None
