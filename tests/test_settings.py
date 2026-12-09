"""Unit tests of the settings commands: allow-list, builders and the state decoders."""

from __future__ import annotations

import struct

import pytest

from custom_components.iwfcam.protocol.control import ControlRecord, parse_control
from custom_components.iwfcam.protocol.packet import RECORD_CONTROL, ShortPacketError
from custom_components.iwfcam.protocol.settings import (
    brightness_command,
    build_setting_command,
    contrast_command,
    flip_command,
    is_stream_params,
    is_toggle_command,
    mirror_command,
    night_vision_command,
    parse_settings_record,
    parse_stream_params,
    status_led_command,
    status_led_payload,
)
from custom_components.iwfcam.protocol.status import CameraStatus, decode_status_record

from .fakecam import settings_record, stream_params

LED_ON = bytes.fromhex("ff000000ff00000000000000")
LED_OFF = bytes.fromhex("ff000100ff00000000000000")


def _decode(raw: bytes) -> ControlRecord:
    """Parse a built command back into its fields."""
    return parse_control(RECORD_CONTROL, raw)


def _allowed() -> set[tuple[int, int, bytes]]:
    """Every (class, sub, payload) that the allow-list must accept: the documented set."""
    allowed = {(0x13, 3, b""), (0x13, 4, b""), (0x13, 5, LED_ON), (0x13, 5, LED_OFF), (8, 1, b""), (8, 2, b"")}
    allowed |= {(cls, value, b"") for cls in (6, 7) for value in range(101)}
    return allowed


def test_every_documented_command_builds() -> None:
    for cls, sub, payload in _allowed():
        rec = _decode(build_setting_command(3, cls, sub, payload))
        assert (rec.session, rec.cls, rec.sub, rec.payload) == (3, cls, sub, payload)


def test_allow_list_is_exhaustive() -> None:
    """Over classes 0..0x30 and subs 0..120 exactly the documented set builds."""
    built = set()
    for cls in range(0x31):
        for sub in range(121):
            for payload in (b"", LED_ON, LED_OFF):
                try:
                    build_setting_command(1, cls, sub, payload)
                except ValueError:
                    continue
                built.add((cls, sub, payload))
    assert built == {c for c in _allowed() if c[1] <= 120}


@pytest.mark.parametrize(
    ("cls", "sub", "payload"),
    [
        (0x22, 5, b""),  # request sleep
        (0x22, 5, LED_ON),
        (0x22, 0, b""),
        (6, 101, b""),
        (7, -1, b""),
        (0x13, 3, b"\x00"),  # payload on a no-payload command
        (0x13, 5, bytes.fromhex("ff000200ff00000000000000")),  # foreign LED payload
        (0x13, 5, b""),
        (0x13, 1, b""),  # the read is not a write
        (0x13, 6, b""),
        (8, 3, b""),
        (6, 50, b"\x01"),
        (0x4, (320 << 16) | 240, b""),  # resolution is deliberately not offered
        (0x99, 1, b""),
    ],
)
def test_forbidden_commands_raise(cls: int, sub: int, payload: bytes) -> None:
    with pytest.raises(ValueError):
        build_setting_command(1, cls, sub, payload)


def test_builders() -> None:
    assert (night_vision_command(True).cls, night_vision_command(True).sub) == (0x13, 3)
    assert (night_vision_command(False).cls, night_vision_command(False).sub) == (0x13, 4)
    assert status_led_command(True).payload == LED_ON  # VV = 0: LEDs on
    assert status_led_command(False).payload == LED_OFF  # VV = 1: LEDs off
    assert status_led_payload(True) == LED_ON
    assert (flip_command().cls, flip_command().sub) == (8, 1)
    assert (mirror_command().cls, mirror_command().sub) == (8, 2)
    assert (brightness_command(70).cls, brightness_command(70).sub) == (6, 70)
    assert (contrast_command(0).cls, contrast_command(0).sub) == (7, 0)
    for cmd in (night_vision_command(True), status_led_command(False), flip_command(), brightness_command(100)):
        assert build_setting_command(1, cmd.cls, cmd.sub, cmd.payload)  # every builder output is allowed
    with pytest.raises(ValueError):
        build_setting_command(1, brightness_command(101).cls, brightness_command(101).sub)


def test_toggle_detection() -> None:
    assert is_toggle_command(8, 1) and is_toggle_command(8, 2)
    assert not is_toggle_command(0x13, 3) and not is_toggle_command(6, 8)


@pytest.mark.parametrize(
    ("ir", "led_off"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_parse_settings_record(ir: bool, led_off: bool) -> None:
    rec = parse_settings_record(settings_record(ir, led_off))
    assert rec.night_vision is ir
    assert rec.status_led is (not led_off)


def test_settings_flag_words() -> None:
    """The documented flag values: 0x09 = LEDs on, 0x19 = LEDs off."""
    payload = bytearray(40)
    struct.pack_into("<I", payload, 0x0C, 0x09)
    assert parse_settings_record(bytes(payload)).status_led is True
    struct.pack_into("<I", payload, 0x0C, 0x19)
    assert parse_settings_record(bytes(payload)).status_led is False


def test_short_payloads_raise() -> None:
    with pytest.raises(ShortPacketError):
        parse_settings_record(bytes(0x0F))
    with pytest.raises(ShortPacketError):
        parse_stream_params(bytes(0x23))
    parse_settings_record(bytes(0x10))  # exactly the minimum is fine
    parse_stream_params(bytes(0x24))


def test_parse_stream_params() -> None:
    params = parse_stream_params(stream_params(30, 80))
    assert (params.brightness, params.contrast) == (30, 80)
    # Values that cannot be percentages are ignored, not stored.
    params = parse_stream_params(stream_params(101, 4_000_000_000))
    assert (params.brightness, params.contrast) == (None, None)
    params = parse_stream_params(stream_params(0, 100))
    assert (params.brightness, params.contrast) == (0, 100)


def test_stream_param_subs() -> None:
    assert all(is_stream_params(0, sub) for sub in (8, 9, 0xA, 0xB))
    assert not is_stream_params(0, 7) and not is_stream_params(0, 0xC)
    assert not is_stream_params(0x13, 8)


def test_decode_status_record_new_kinds() -> None:
    update = decode_status_record(0x13, 1, settings_record(ir=True, led_off=True))
    # The 40 byte record also carries the night-vision schedule (none set here).
    assert update == CameraStatus(night_vision=True, status_led=False, ir_mode=0, ir_words=(0, 0, 0))
    for sub in (8, 9, 0xA, 0xB):
        update = decode_status_record(0, sub, stream_params(12, 34))
        assert update == CameraStatus(brightness=12, contrast=34)
    assert decode_status_record(0, 7, stream_params()) is None
