"""The device registry lookups of the camera device: the new API when the registry has it, else the classic call."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from custom_components.iwfcam import coordinator as coordinator_mod
from custom_components.iwfcam.coordinator import _device_by_identifiers, _other_device_by_connections

ENTRY = "entry1"


class _OldRegistry:
    """A registry that only has the classic lookup (Home Assistant up to 2025)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def async_get_device(self, identifiers=None, connections=None):
        self.calls.append({"identifiers": identifiers, "connections": connections})
        return "old-device"


class _NewRegistry(_OldRegistry):
    """A registry with the lookups of Home Assistant 2026.x, in their exact signatures."""

    def __init__(self) -> None:
        super().__init__()
        self.devices = [
            SimpleNamespace(id="own", identifiers={("iwfcam", "uid1")}, connections={("mac", "aa")}, entry=ENTRY),
            SimpleNamespace(id="router", identifiers={("fritz", "1")}, connections={("mac", "aa")}, entry="fritz"),
        ]

    def async_get_device_by_identifier(self, identifier, config_entry_id):  # config_entry_id is required
        self.calls.append({"identifier": identifier, "config_entry_id": config_entry_id})
        return next((d for d in self.devices if identifier in d.identifiers and d.entry == config_entry_id), None)

    def async_get_devices(self, *, identifiers=None, connections=None, config_entry_id=None):  # keyword only
        self.calls.append({"get_devices": connections, "config_entry_id": config_entry_id})
        return [d for d in self.devices if connections and d.connections & connections]


@pytest.fixture(autouse=True)
def reset_log_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coordinator_mod, "_fallback_logged", False)


def test_classic_lookup_is_used_when_the_registry_has_no_new_methods(caplog: pytest.LogCaptureFixture) -> None:
    reg = _OldRegistry()
    with caplog.at_level(logging.DEBUG, logger=coordinator_mod._LOGGER.name):
        assert _device_by_identifiers(reg, {("iwfcam", "uid1")}, ENTRY) == "old-device"
        assert _other_device_by_connections(reg, {("mac", "aa")}, "own") == "old-device"
    assert reg.calls == [
        {"identifiers": {("iwfcam", "uid1")}, "connections": None},
        {"identifiers": None, "connections": {("mac", "aa")}},
    ]
    reasons = [r for r in caplog.records if "classic async_get_device" in r.getMessage()]
    assert len(reasons) == 1  # the reason is logged once, not on every lookup


def test_new_lookups_are_used_with_the_exact_signatures_and_the_deprecated_call_is_not_made() -> None:
    reg = _NewRegistry()
    own = _device_by_identifiers(reg, {("iwfcam", "nobody"), ("iwfcam", "uid1")}, ENTRY)
    assert own is not None and own.id == "own"
    assert _device_by_identifiers(reg, {("iwfcam", "nobody")}, ENTRY) is None
    assert _device_by_identifiers(reg, {("iwfcam", "uid1")}, "another-entry") is None  # only this entry is searched
    other = _other_device_by_connections(reg, {("mac", "aa")}, own.id)
    assert other is not None and other.id == "router"  # the router's device of the other entry, not our own
    assert _other_device_by_connections(reg, {("mac", "zz")}, own.id) is None
    assert not [c for c in reg.calls if "identifiers" in c or "connections" in c]  # async_get_device never called
    # Global search for the connection: no config entry is given.
    assert all(c["config_entry_id"] is None for c in reg.calls if "get_devices" in c)


def test_without_an_own_device_the_first_connection_match_is_returned() -> None:
    reg = _NewRegistry()
    found = _other_device_by_connections(reg, {("mac", "aa")}, None)
    assert found is not None and found.id == "own"
