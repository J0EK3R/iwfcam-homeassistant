"""Settings commands (writes) and the records that report their state.

The camera is configured with small control commands (see
``docs/reverse-engineering.md``, section "Settings commands"):

* class ``0x13`` / sub ``3`` and ``4`` - night vision (IR) on / off, no payload,
* class ``0x13`` / sub ``5``           - status LED, 12 byte payload,
* class ``0x8``  / sub ``1`` and ``2`` - flip vertical / mirror horizontal,
  both are **toggles** (the same command twice restores the picture),
* class ``0x6`` / ``0x7``, sub ``0..100`` - brightness / contrast, the value
  is the sub command,
* class ``0x12`` / sub ``1``           - change the camera password, 68 byte plain
  text payload ``char[32] old | char[32] new | u32 0`` (a credential command:
  never logged, see :func:`is_credential_command`).

State comes back in two records:

* class ``0x13`` / sub ``1`` - settings record, pushed after every ``0x13``
  command and answered to a plain read,
* class ``0`` / sub ``8..0xb`` - stream parameters (answer to a live request;
  the sub is ``8 | live mask``).

Safety rule: :func:`build_setting_command` is the only way the integration's
entities build a write. It accepts exactly the commands above and raises
``ValueError`` for everything else, in particular for class ``0x22`` / sub ``5``
(request sleep), which is blocked everywhere.

All parsers are pure functions on the payload (little endian) and raise
:class:`ShortPacketError` for a payload that is too short.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .control import CLASS_LIVE, build_control
from .packet import ShortPacketError
from .password import MAX_PASSWORD_LEN, PasswordTooLongError, is_printable_ascii

# --- command classes and sub commands ---------------------------------------
CLASS_SETTINGS = 0x13
SUB_SETTINGS_READ = 1  # read request / pushed settings record
SUB_IR_ON = 3
SUB_IR_OFF = 4
SUB_STATUS_LED = 5

CLASS_IMAGE_FLIP = 0x08
SUB_FLIP_VERTICAL = 1
SUB_MIRROR_HORIZONTAL = 2

CLASS_BRIGHTNESS = 0x06
CLASS_CONTRAST = 0x07
VALUE_MIN = 0
VALUE_MAX = 100

# Password change: class 0x12 / sub 1, payload char[32] old | char[32] new | u32 0.
CLASS_PASSWORD = 0x12
SUB_PASSWORD_CHANGE = 1
_PASSWORD_FIELD = 32  # size of the old and of the new password field
_PASSWORD_PAYLOAD_LEN = 2 * _PASSWORD_FIELD + 4

# Sub commands of the stream parameter record (class 0): 8 | live mask.
STREAM_PARAMS_SUBS = range(0x08, 0x0C)

# Settings record (0x13 / 1) layout and the status LED bit.
_SETTINGS_MIN_LEN = 0x10
_SETTINGS_IR_LED = 0x08  # u16: 1 = IR LEDs on
_SETTINGS_FLAGS = 0x0C  # u32 flag word
_LED_OFF_BIT = 0x10  # set in the flag word = status LEDs off

# Stream parameter record layout.
_STREAM_MIN_LEN = 0x24
_STREAM_BRIGHTNESS = 0x1C  # u32, 0..100
_STREAM_CONTRAST = 0x20  # u32, 0..100

# Payload of the status LED command: ff00 VV00 ff000000 00000000 (VV = 1: off).
_LED_PAYLOAD_HEAD = bytes.fromhex("ff00")
_LED_PAYLOAD_TAIL = bytes.fromhex("00ff000000" "00000000")
_LED_PAYLOADS = frozenset({_LED_PAYLOAD_HEAD + bytes([vv]) + _LED_PAYLOAD_TAIL for vv in (0, 1)})


@dataclass(slots=True, frozen=True)
class SettingCommand:
    """A validated settings command: class, sub command and payload."""

    cls: int
    sub: int
    # repr=False: a password change carries secrets, they must not reach a log via repr().
    payload: bytes = field(default=b"", repr=False)


@dataclass(slots=True, frozen=True)
class SettingsRecord:
    """Decoded settings record (class 0x13 / sub 1)."""

    night_vision: bool  # IR LEDs are on
    status_led: bool  # status LEDs are lit


@dataclass(slots=True, frozen=True)
class StreamParams:
    """Image values of the stream parameter record; None when out of range."""

    brightness: int | None
    contrast: int | None


def _need(payload: bytes, minimum: int, what: str) -> None:
    """Raise ShortPacketError when the payload is shorter than ``minimum``."""
    if len(payload) < minimum:
        raise ShortPacketError(f"{what} too short: {len(payload)} < {minimum} bytes")


def parse_settings_record(payload: bytes) -> SettingsRecord:
    """Decode the settings record: IR LED word @0x08 and LED flag bit in @0x0c."""
    _need(payload, _SETTINGS_MIN_LEN, "settings record")
    (ir_led,) = struct.unpack_from("<H", payload, _SETTINGS_IR_LED)
    (flags,) = struct.unpack_from("<I", payload, _SETTINGS_FLAGS)
    return SettingsRecord(night_vision=ir_led != 0, status_led=not flags & _LED_OFF_BIT)


def is_stream_params(cls: int, sub: int) -> bool:
    """True for the stream parameter record (class 0, sub ``8 | live mask``)."""
    return cls == CLASS_LIVE and sub in STREAM_PARAMS_SUBS


def _percent(value: int) -> int | None:
    """A 0..100 value, or None when it cannot be a brightness / contrast."""
    return value if VALUE_MIN <= value <= VALUE_MAX else None


def parse_stream_params(payload: bytes) -> StreamParams:
    """Decode brightness (@0x1c) and contrast (@0x20) of the stream parameters."""
    _need(payload, _STREAM_MIN_LEN, "stream parameters")
    brightness, contrast = struct.unpack_from("<II", payload, _STREAM_BRIGHTNESS)
    return StreamParams(_percent(brightness), _percent(contrast))


def status_led_payload(on: bool) -> bytes:
    """The 12 byte payload of the status LED command (VV = 0: LEDs on, 1: off)."""
    return _LED_PAYLOAD_HEAD + bytes([0 if on else 1]) + _LED_PAYLOAD_TAIL


def is_toggle_command(cls: int, sub: int) -> bool:
    """True for commands that toggle (flip / mirror) and must never be resent."""
    return cls == CLASS_IMAGE_FLIP


def is_credential_command(cls: int, sub: int) -> bool:
    """True for commands whose payload holds a password (class 0x12, any sub)."""
    return cls == CLASS_PASSWORD


def change_password_payload(old: str, new: str) -> bytes:
    """The 68 byte payload of the password change.

    ``old`` may be empty (camera without password); ``new`` must be 1..15
    printable ASCII characters. Raises ``ValueError`` / ``PasswordTooLongError``
    with generic messages: the values are never part of the text.
    """
    if not new:
        raise ValueError("the new password must not be empty")
    if not (is_printable_ascii(old) and is_printable_ascii(new)):
        raise ValueError("passwords must be printable ASCII")
    if len(old) > MAX_PASSWORD_LEN or len(new) > MAX_PASSWORD_LEN:
        raise PasswordTooLongError("password longer than 15 characters")
    pad = bytes(_PASSWORD_FIELD)
    return (old.encode("ascii") + pad)[:_PASSWORD_FIELD] + (new.encode("ascii") + pad)[:_PASSWORD_FIELD] + bytes(4)


def _valid_password_field(raw: bytes, minimum: int) -> bool:
    """A field is ``minimum..15`` printable ASCII bytes followed only by NUL bytes."""
    text = raw.rstrip(b"\x00")
    return (
        minimum <= len(text) <= MAX_PASSWORD_LEN
        and all(0x20 <= b <= 0x7E for b in text)
    )


def _is_password_payload(payload: bytes) -> bool:
    """Structural check of the 68 byte password change payload."""
    if len(payload) != _PASSWORD_PAYLOAD_LEN or payload[-4:] != bytes(4):
        return False
    old, new = payload[:_PASSWORD_FIELD], payload[_PASSWORD_FIELD : 2 * _PASSWORD_FIELD]
    return _valid_password_field(old, 0) and _valid_password_field(new, 1)


def is_allowed_setting(cls: int, sub: int, payload: bytes = b"") -> bool:
    """True when (class, sub, payload) is one of the allow-listed writes."""
    if cls == CLASS_SETTINGS:
        if sub in (SUB_IR_ON, SUB_IR_OFF):
            return payload == b""
        return sub == SUB_STATUS_LED and payload in _LED_PAYLOADS
    if cls == CLASS_IMAGE_FLIP:
        return sub in (SUB_FLIP_VERTICAL, SUB_MIRROR_HORIZONTAL) and payload == b""
    if cls in (CLASS_BRIGHTNESS, CLASS_CONTRAST):
        return VALUE_MIN <= sub <= VALUE_MAX and payload == b""
    if cls == CLASS_PASSWORD:
        return sub == SUB_PASSWORD_CHANGE and _is_password_payload(payload)
    return False


def build_setting_command(session: int, cls: int, sub: int, payload: bytes = b"") -> bytes:
    """Return a complete control record for an allow-listed write.

    ``ValueError`` for anything else (including class 0x22 / sub 5, an
    out-of-range brightness or a foreign payload).
    """
    if not is_allowed_setting(cls, sub, bytes(payload)):
        # Generic text only: for class 0x12 the payload holds passwords.
        raise ValueError(f"class 0x{cls:x} / sub 0x{sub:x} is not an allowed settings command")
    return build_control(session, cls, sub, bytes(payload))


def night_vision_command(on: bool) -> SettingCommand:
    """Night vision (IR) on or off."""
    return SettingCommand(CLASS_SETTINGS, SUB_IR_ON if on else SUB_IR_OFF)


def status_led_command(on: bool) -> SettingCommand:
    """Status LEDs lit (True) or off (False)."""
    return SettingCommand(CLASS_SETTINGS, SUB_STATUS_LED, status_led_payload(on))


def flip_command() -> SettingCommand:
    """Flip the picture vertically (a toggle)."""
    return SettingCommand(CLASS_IMAGE_FLIP, SUB_FLIP_VERTICAL)


def mirror_command() -> SettingCommand:
    """Mirror the picture horizontally (a toggle)."""
    return SettingCommand(CLASS_IMAGE_FLIP, SUB_MIRROR_HORIZONTAL)


def brightness_command(value: int) -> SettingCommand:
    """Set the brightness (0..100); the value travels in the sub command."""
    return SettingCommand(CLASS_BRIGHTNESS, int(value))


def contrast_command(value: int) -> SettingCommand:
    """Set the contrast (0..100); the value travels in the sub command."""
    return SettingCommand(CLASS_CONTRAST, int(value))


def change_password_command(old: str, new: str) -> SettingCommand:
    """Change the camera password from ``old`` to ``new`` (see :func:`change_password_payload`)."""
    return SettingCommand(CLASS_PASSWORD, SUB_PASSWORD_CHANGE, change_password_payload(old, new))
