"""The device registry lookups of the camera device work on old and new Home Assistant versions."""

from __future__ import annotations

from custom_components.iwfcam.coordinator import _device_by_connections, _device_by_identifiers


class _OldRegistry:
    """A registry that only has the classic lookup (Home Assistant up to 2025)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def async_get_device(self, identifiers=None, connections=None):
        self.calls.append({"identifiers": identifiers, "connections": connections})
        return "old-device"


class _NewRegistry(_OldRegistry):
    """A registry with the newer single-key lookups (Home Assistant 2026.x)."""

    def async_get_device_by_identifier(self, identifier):
        self.calls.append({"identifier": identifier})
        return "new-device" if identifier == ("iwfcam", "uid1") else None

    def async_get_device_by_connection(self, connection):
        self.calls.append({"connection": connection})
        return "new-device" if connection == ("mac", "aa") else None


def test_classic_lookup_is_used_when_the_registry_has_no_new_methods() -> None:
    reg = _OldRegistry()
    assert _device_by_identifiers(reg, {("iwfcam", "uid1")}) == "old-device"
    assert _device_by_connections(reg, {("mac", "aa")}) == "old-device"
    assert reg.calls == [
        {"identifiers": {("iwfcam", "uid1")}, "connections": None},
        {"identifiers": None, "connections": {("mac", "aa")}},
    ]


def test_new_lookups_are_used_when_available_and_try_every_key() -> None:
    reg = _NewRegistry()
    assert _device_by_identifiers(reg, {("iwfcam", "other"), ("iwfcam", "uid1")}) == "new-device"
    assert _device_by_identifiers(reg, {("iwfcam", "nobody")}) is None
    assert _device_by_connections(reg, {("mac", "aa")}) == "new-device"
    assert _device_by_connections(reg, {("mac", "zz")}) is None
    assert not [c for c in reg.calls if "identifiers" in c or "connections" in c]  # the deprecated call is not made


def test_a_different_signature_falls_back_to_the_classic_lookup() -> None:
    class Odd(_OldRegistry):
        def async_get_device_by_identifier(self, a, b):  # not the assumed one-argument form
            raise AssertionError("never reached")

    reg = Odd()
    assert _device_by_identifiers(reg, {("iwfcam", "uid1")}) == "old-device"
