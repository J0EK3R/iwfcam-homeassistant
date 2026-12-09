"""Read-only status records of the camera and the allow-list for requesting them.

The camera reports its state in a few control records (see
``docs/reverse-engineering.md``, section "Status records"):

* class ``0xd`` / sub ``9``   - battery push, sent unprompted about every 2 s,
* class ``0x22`` / sub ``0``  - power and sleep configuration (answer to a read),
* class ``0xe`` / sub ``2``   - Wi-Fi status and scan list,
* class ``0x1a`` / sub ``0``  - device information (versions),
* class ``0x13`` / sub ``1``  - settings record (night vision, status LED),
* class ``0`` / sub ``8..0xb`` - stream parameters (brightness, contrast).

All parsers are pure functions on the payload (little endian) and raise
:class:`ShortPacketError` for a payload that is too short. They only read the
numeric fields they need: the WLAN names inside the Wi-Fi record are never
read, so they cannot leak into logs or diagnostics.

Safety rule: the integration reads freely and writes only the allow-listed
settings commands of :mod:`.settings`. Requests for status go through
:func:`build_status_request`, which accepts nothing outside
:data:`STATUS_READS`. The raw command service stays available, but class
``0x22`` / sub ``5`` (request sleep) is blocked everywhere
(:func:`is_blocked_command`): a camera in sleep mode stops answering on the LAN
and cannot be woken from here.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass, fields

from .control import build_control
from .packet import ShortPacketError
from .sdcard import CLASS_SD, SUB_SD_READ, SdConfig, parse_ir_schedule, parse_sd_config
from .settings import (
    CLASS_SETTINGS,
    SUB_SETTINGS_READ,
    is_stream_params,
    parse_settings_record,
    parse_stream_params,
)

# Class / sub pairs of the records handled here.
CLASS_BATTERY = 0x0D
SUB_BATTERY = 9
CLASS_WIFI = 0x0E
SUB_WIFI = 2
CLASS_DEVICE_INFO = 0x1A
SUB_DEVICE_INFO = 0
CLASS_POWER = 0x22
SUB_POWER_READ = 0

# The status requests the integration sends on its own (all of them reads).
STATUS_READS: tuple[tuple[int, int], ...] = (
    (CLASS_SD, SUB_SD_READ),
    (CLASS_POWER, SUB_POWER_READ),
    (CLASS_WIFI, SUB_WIFI),
    (CLASS_DEVICE_INFO, SUB_DEVICE_INFO),
    (CLASS_SETTINGS, SUB_SETTINGS_READ),
)

# Commands that must never be sent, not even through the raw command service:
# 0x22 / 5 puts the camera to sleep, after which it no longer answers on the LAN.
BLOCKED_COMMANDS: frozenset[tuple[int, int]] = frozenset({(CLASS_POWER, 5)})

# Report type of a battery push that carries percent and voltage.
BATTERY_REPORT_TYPE = 16

# Layout of the Wi-Fi record: 12 byte header, then 36 byte entries.
_WIFI_HEADER_LEN = 12
_WIFI_ENTRY_LEN = 36
_WIFI_ENTRY_SIGNAL = 0x22  # signal quality, percent
_WIFI_ENTRY_CONNECTED = 0x23  # 1 = the entry is the connected network


def is_blocked_command(cls: int, sub: int) -> bool:
    """True for commands that are never sent (currently only 0x22 / 5)."""
    return (cls, sub) in BLOCKED_COMMANDS


def build_status_request(session: int, cls: int, sub: int) -> bytes:
    """Return a status read request; ``ValueError`` for anything not on the allow-list.

    The record has no payload. This is the only way the status poll builds a
    request, so it cannot send a write command by mistake.
    """
    if (cls, sub) not in STATUS_READS:
        raise ValueError(f"class 0x{cls:x} / sub 0x{sub:x} is not an allowed status read")
    return build_control(session, cls, sub)


@dataclass(slots=True)
class CameraStatus:
    """Merged view of everything the camera told us. ``None`` = not seen yet.

    The Wi-Fi part holds numbers only (no network names).
    """

    percent: int | None = None  # battery level, 0..100
    charging: bool | None = None  # charging / external power (from the battery push only)
    millivolt: int | None = None  # battery voltage
    sleep_enabled: bool | None = None  # sleep mode switched on in the camera
    idle_seconds: int | None = None  # idle time before the camera sleeps
    wifi_connected: bool | None = None  # station is connected
    wifi_signal: int | None = None  # best signal quality of the connected network, percent
    wifi_entries: int | None = None  # number of entries in the scan list
    hardware: str | None = None  # hardware version, dotted
    firmware: str | None = None  # firmware version, dotted
    night_vision: bool | None = None  # IR LEDs on (settings record)
    status_led: bool | None = None  # status LEDs lit (settings record)
    brightness: int | None = None  # image brightness 0..100 (stream parameters)
    contrast: int | None = None  # image contrast 0..100 (stream parameters)
    # SD card and record settings (class 0x0f / sub 0). Capacity and free space are MiB; a camera
    # without a card reports 0 / 0 (known, not None).
    sd_total_mib: int | None = None
    sd_free_mib: int | None = None
    sd_recording: bool | None = None  # a recording is in progress
    rec_mode: int | None = None  # 0 off, 1 event, 2 schedule
    rec_width: int | None = None
    rec_height: int | None = None
    rec_clip_minutes: int | None = None
    rec_audio: bool | None = None
    rec_loop: bool | None = None  # overwrite the oldest recordings when full
    rec_schedule: tuple[tuple[int, int, int], ...] | None = None  # record schedule, 7 days x 3 words
    # Night-vision schedule (class 0x13 / sub 1, 40 byte record): mode and the three mask words.
    ir_mode: int | None = None
    ir_words: tuple[int, int, int] | None = None

    def merge(self, update: CameraStatus) -> bool:
        """Copy every known (not None) value of ``update`` over this status.

        A partial update (for example only the battery push) therefore never
        erases values learned earlier. Returns True when something changed.
        """
        changed = False
        for f in fields(self):
            value = getattr(update, f.name)
            if value is not None and value != getattr(self, f.name):
                setattr(self, f.name, value)
                changed = True
        return changed


@dataclass(slots=True, frozen=True)
class BatteryPush:
    """Decoded battery push (class 0xd / sub 9)."""

    percent: int | None  # None when the byte is out of range (> 100)
    charging: bool  # bit 8 of the value word: likely charging / external power
    millivolt: int


@dataclass(slots=True, frozen=True)
class PowerConfig:
    """Decoded power / sleep configuration (class 0x22 / sub 0)."""

    percent: int | None
    millivolt: int
    idle_seconds: int
    sleep_enabled: bool


@dataclass(slots=True, frozen=True)
class WifiStatus:
    """Decoded Wi-Fi record (class 0xe / sub 2), without any network name."""

    connected: bool
    ip: str  # station IPv4 address
    signal: int | None  # best signal of the entries flagged as connected
    entries: int  # entries actually present in the payload


@dataclass(slots=True, frozen=True)
class DeviceVersions:
    """Decoded device information (class 0x1a / sub 0), versions only."""

    hardware: str
    firmware: str


def _percent(value: int) -> int | None:
    """Battery percent, or None when the value cannot be a percentage."""
    return value if 0 <= value <= 100 else None


def _need(payload: bytes, minimum: int, what: str) -> None:
    """Raise ShortPacketError when the payload is shorter than ``minimum``."""
    if len(payload) < minimum:
        raise ShortPacketError(f"{what} too short: {len(payload)} < {minimum} bytes")


def parse_battery_push(payload: bytes) -> BatteryPush | None:
    """Decode the 20-byte battery push; None for other report types.

    Layout: u32 version, u32 device type, u32 report type (16 = battery),
    u32 value (bits 0-7 percent, bit 8 charging), u32 millivolt.
    """
    _need(payload, 20, "battery push")
    report_type, value, millivolt = struct.unpack_from("<III", payload, 0x08)
    if report_type != BATTERY_REPORT_TYPE:
        return None
    return BatteryPush(_percent(value & 0xFF), bool(value & 0x100), millivolt)


def parse_power_config(payload: bytes) -> PowerConfig:
    """Decode the power / sleep configuration (first 12 bytes are used).

    Layout: u8 version, u8 wake reason, u8 percent, u8 PIR level, u16 millivolt,
    u16 idle seconds, u32 flags (bit 0 = sleep mode enabled).
    """
    _need(payload, 16, "power configuration")
    percent = payload[2]
    millivolt, idle = struct.unpack_from("<HH", payload, 0x04)
    (flags,) = struct.unpack_from("<I", payload, 0x08)
    return PowerConfig(_percent(percent), millivolt, idle, bool(flags & 1))


def parse_wifi_status(payload: bytes) -> WifiStatus:
    """Decode the Wi-Fi record: status bits, station IP and the scan list.

    The declared entry count is not trusted (a camera was seen declaring 7
    entries with only 6 present): the payload length decides. Only signal and
    connected flag of each entry are read, never the 32-byte network name.
    """
    _need(payload, _WIFI_HEADER_LEN, "Wi-Fi record")
    bits, declared = struct.unpack_from("<II", payload, 0x00)
    ip = str(ipaddress.IPv4Address(payload[0x04:0x08]))
    entries = min(declared, (len(payload) - _WIFI_HEADER_LEN) // _WIFI_ENTRY_LEN)
    signals = []
    for k in range(entries):
        base = _WIFI_HEADER_LEN + k * _WIFI_ENTRY_LEN
        if payload[base + _WIFI_ENTRY_CONNECTED] == 1:
            signals.append(payload[base + _WIFI_ENTRY_SIGNAL])
    return WifiStatus(bool(bits & 1), ip, max(signals) if signals else None, entries)


def _dotted(raw: bytes) -> str:
    """Four version bytes as dotted text, e.g. ``1.5.12.0``."""
    return ".".join(str(b) for b in raw)


def parse_device_info(payload: bytes) -> DeviceVersions:
    """Decode hardware (offset 0x3c) and firmware (offset 0x40) version bytes."""
    _need(payload, 0x44, "device information")
    return DeviceVersions(_dotted(payload[0x3C:0x40]), _dotted(payload[0x40:0x44]))


# The settings record carries the IR schedule from offset 0x14 to 0x23.
_IR_RECORD_MIN = 0x24


def _sd_status(cfg: SdConfig) -> CameraStatus:
    """The status fields of a decoded SD card record."""
    return CameraStatus(
        sd_total_mib=cfg.total_mib,
        sd_free_mib=cfg.free_mib,
        sd_recording=cfg.recording,
        rec_mode=cfg.rec_mode,
        rec_width=cfg.width,
        rec_height=cfg.height,
        rec_clip_minutes=cfg.rec_long,
        rec_audio=cfg.voice,
        rec_loop=cfg.loop,
        rec_schedule=cfg.schedule,
    )


def decode_status_record(cls: int, sub: int, payload: bytes) -> CameraStatus | None:
    """Turn a control record into a partial :class:`CameraStatus`.

    Returns None for records that carry no status. Raises
    :class:`ShortPacketError` for a recognised but truncated record.
    """
    if (cls, sub) == (CLASS_BATTERY, SUB_BATTERY):
        push = parse_battery_push(payload)
        if push is None:
            return None
        return CameraStatus(percent=push.percent, charging=push.charging, millivolt=push.millivolt)
    if (cls, sub) == (CLASS_POWER, SUB_POWER_READ):
        power = parse_power_config(payload)
        return CameraStatus(
            percent=power.percent,
            millivolt=power.millivolt,
            idle_seconds=power.idle_seconds,
            sleep_enabled=power.sleep_enabled,
        )
    if (cls, sub) == (CLASS_WIFI, SUB_WIFI):
        wifi = parse_wifi_status(payload)
        return CameraStatus(
            wifi_connected=wifi.connected, wifi_signal=wifi.signal, wifi_entries=wifi.entries
        )
    if (cls, sub) == (CLASS_DEVICE_INFO, SUB_DEVICE_INFO):
        versions = parse_device_info(payload)
        return CameraStatus(hardware=versions.hardware, firmware=versions.firmware)
    if (cls, sub) == (CLASS_SD, SUB_SD_READ):
        if not payload:
            return None  # the camera also sends an EMPTY acknowledgement: it carries no data
        return _sd_status(parse_sd_config(payload))
    if (cls, sub) == (CLASS_SETTINGS, SUB_SETTINGS_READ):
        settings = parse_settings_record(payload)
        status = CameraStatus(night_vision=settings.night_vision, status_led=settings.status_led)
        if len(payload) >= _IR_RECORD_MIN:  # the schedule fields exist in the 40 byte record only
            schedule = parse_ir_schedule(payload)
            status.ir_mode, status.ir_words = schedule.mode, schedule.words
        return status
    if is_stream_params(cls, sub):
        params = parse_stream_params(payload)
        return CameraStatus(brightness=params.brightness, contrast=params.contrast)
    return None
