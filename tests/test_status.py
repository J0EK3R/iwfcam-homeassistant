"""Unit tests of the status record parsers (no network).

All payloads are synthetic: network names are ``TestNet-*``, addresses are
documentation addresses. Hex strings document the exact byte layout.
"""

from __future__ import annotations

import pytest

from custom_components.iwfcam.protocol.packet import ShortPacketError
from custom_components.iwfcam.protocol.status import (
    STATUS_READS,
    CameraStatus,
    build_status_request,
    decode_status_record,
    is_blocked_command,
    parse_battery_push,
    parse_device_info,
    parse_power_config,
    parse_wifi_status,
)

from .fakecam import battery_push, device_info_record, power_config, wifi_record

# version 0, type 0, report 16, value 0x164 (100 %, charging), 4712 mV.
BATTERY_HEX = "00000000 00000000 10000000 64010000 68120000"


def test_battery_push_golden() -> None:
    push = parse_battery_push(bytes.fromhex(BATTERY_HEX.replace(" ", "")))
    assert push is not None
    assert (push.percent, push.charging, push.millivolt) == (100, True, 4712)
    assert battery_push(100, True, 4712) == bytes.fromhex(BATTERY_HEX.replace(" ", ""))


def test_battery_push_not_charging() -> None:
    push = parse_battery_push(battery_push(80, False, 4300))
    assert push is not None
    assert (push.percent, push.charging, push.millivolt) == (80, False, 4300)


def test_battery_push_percent_out_of_range() -> None:
    push = parse_battery_push(battery_push(0xFF, False))
    assert push is not None and push.percent is None


def test_battery_push_other_report_type_is_ignored() -> None:
    assert parse_battery_push(battery_push(report=3)) is None


def test_battery_push_too_short() -> None:
    with pytest.raises(ShortPacketError):
        parse_battery_push(battery_push()[:19])


@pytest.mark.parametrize(("sleep", "expected"), [(False, False), (True, True)])
def test_power_config(sleep: bool, expected: bool) -> None:
    power = parse_power_config(power_config(100, 4712, 15, sleep))
    assert power.percent == 100
    assert power.millivolt == 4712
    assert power.idle_seconds == 15
    assert power.sleep_enabled is expected


def test_power_config_flags_golden() -> None:
    # Flags 4 (bit 2 only) = sleep disabled, 5 (bits 0 and 2) = sleep enabled.
    assert len(power_config()) == 88
    assert power_config(sleep=False)[8:12] == bytes.fromhex("04000000")
    assert power_config(sleep=True)[8:12] == bytes.fromhex("05000000")


def test_power_config_too_short() -> None:
    with pytest.raises(ShortPacketError):
        parse_power_config(bytes(15))


def test_wifi_declared_count_larger_than_payload() -> None:
    payload = wifi_record(declared=7)
    assert len(payload) == 12 + 6 * 36 == 228
    wifi = parse_wifi_status(payload)
    assert wifi.entries == 6  # the payload length wins, nothing is read beyond it
    assert wifi.connected is True
    assert wifi.ip == "192.0.2.10"
    assert wifi.signal == 95  # best of the three flagged entries 95 / 46 / 42


def test_wifi_no_connected_entry() -> None:
    wifi = parse_wifi_status(wifi_record([("TestNet-B", 80, False)]))
    assert wifi.signal is None and wifi.entries == 1


def test_wifi_header_only() -> None:
    wifi = parse_wifi_status(wifi_record([], declared=3))
    assert wifi.entries == 0 and wifi.signal is None


def test_wifi_too_short() -> None:
    with pytest.raises(ShortPacketError):
        parse_wifi_status(bytes(11))


def test_device_info_versions() -> None:
    versions = parse_device_info(device_info_record())
    assert (versions.hardware, versions.firmware) == ("1.2.0.0", "1.5.12.0")
    assert len(device_info_record()) == 132


def test_device_info_too_short() -> None:
    with pytest.raises(ShortPacketError):
        parse_device_info(bytes(0x43))


def test_decode_status_record_dispatch() -> None:
    assert decode_status_record(0x40, 1, b"") is None  # not a status record
    assert decode_status_record(0xD, 9, battery_push(report=3)) is None
    status = decode_status_record(0x22, 0, power_config(sleep=True))
    assert status is not None and status.sleep_enabled is True and status.charging is None


def test_merge_keeps_earlier_values() -> None:
    status = CameraStatus()
    assert status.merge(CameraStatus(percent=90, charging=True, millivolt=4500))
    # A later partial update (only the sleep flag) must not erase the battery values.
    assert status.merge(CameraStatus(sleep_enabled=False))
    assert (status.percent, status.charging, status.millivolt, status.sleep_enabled) == (90, True, 4500, False)
    assert not status.merge(CameraStatus(percent=90))  # same value: no change reported


def test_status_never_holds_network_names() -> None:
    status = CameraStatus()
    update = decode_status_record(0xE, 2, wifi_record())
    assert update is not None
    status.merge(update)
    assert "TestNet" not in repr(status)
    assert status.wifi_signal == 95 and status.wifi_entries == 6


def test_build_status_request_allow_list() -> None:
    for cls, sub in STATUS_READS:
        assert build_status_request(1, cls, sub)  # accepted
    assert STATUS_READS == ((0x0F, 0), (0x22, 0), (0xE, 2), (0x1A, 0), (0x13, 1))
    for cls, sub in [(0x22, 5), (0x22, 1), (0xE, 3), (0x15, 2), (0x22, 4)]:
        with pytest.raises(ValueError):
            build_status_request(1, cls, sub)


def test_blocked_commands() -> None:
    assert is_blocked_command(0x22, 5)
    assert not is_blocked_command(0x22, 0)
    assert not is_blocked_command(0x40, 1)
