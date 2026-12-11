"""Home Assistant tests: config flow, setup, entities, service, diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iwfcam.const import CONF_FIRMWARE, CONF_HW_VERSION, CONF_MAC, CONF_UID, DOMAIN
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics
from custom_components.iwfcam.protocol import CameraInfo, IWFCamClient
from custom_components.iwfcam.protocol import client as client_mod
from custom_components.iwfcam.protocol.info import async_query_device_info

from .fakecam import FAKE_JPEG, FakeCam, FakeCamConfig

INFO = CameraInfo(0x200, 0, 0, 32000, "192.168.1.50", "BH1-TEST", 0, 1)


async def test_flow_with_host(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch(
        "custom_components.iwfcam.config_flow._async_validate", return_value=(INFO, "8888")
    ), patch("custom_components.iwfcam.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.1.50"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_HOST: "192.168.1.50", CONF_PASSWORD: "8888", CONF_UID: "BH1-TEST"}


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect", "sessions_full"])
async def test_flow_errors(hass: HomeAssistant, error: str) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.iwfcam.config_flow._async_validate", side_effect=ValueError(error)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PASSWORD: "x"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_setup_with_fake_camera(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.2))
    await fake.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="iWFCam BH1-FAKE-0001",
        unique_id="BH1-FAKE-0001",
        data={CONF_HOST: "127.0.0.1", CONF_PASSWORD: "secret", CONF_UID: "BH1-FAKE-0001"},
    )
    entry.add_to_hass(hass)
    # The router integration (e.g. FRITZ!Box Tools) already knows the camera by MAC.
    router_entry = MockConfigEntry(domain="fritz", title="FRITZ!Box")
    router_entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    router_device = dev_reg.async_get_or_create(
        config_entry_id=router_entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "c8:47:8c:00:00:01")},
        name="iwfcam-wlan",
    )
    # Point the client at the fake camera's search and device info ports.
    client_cls = partial(IWFCamClient, search_port=fake.search_port, broadcast="127.0.0.1")
    info_fn = partial(async_query_device_info, port=fake.info_port)
    try:
        with (
            patch("custom_components.iwfcam.IWFCamClient", client_cls),
            patch("custom_components.iwfcam.coordinator.async_query_device_info", info_fn),
            patch("custom_components.iwfcam.async_query_device_info", info_fn),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # MAC and firmware were stored and the camera joined the router's device.
        assert entry.data[CONF_MAC] == "c8:47:8c:00:00:01"
        device = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
        assert device is not None and device.id == router_device.id
        assert device.sw_version == "1.5.12 A BH&C"
        assert entry.state is ConfigEntryState.LOADED  # storing MAC did not reload the entry

        assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_connectivity").state == "on"
        assert hass.states.get("sensor.iwfcam_bh1_fake_0001_session").state == "idle"

        # The IP address sensor is a diagnostic value of the camera device and shows the address of the last search.
        ip_state = hass.states.get("sensor.iwfcam_bh1_fake_0001_ip_address")
        assert ip_state is not None and ip_state.state == entry.runtime_data.client.address
        ip_entry = er.async_get(hass).async_get("sensor.iwfcam_bh1_fake_0001_ip_address")
        assert ip_entry is not None and ip_entry.entity_category is EntityCategory.DIAGNOSTIC

        image = await async_get_image(hass, "camera.iwfcam_bh1_fake_0001")
        assert image.content == FAKE_JPEG
        await hass.async_block_till_done()
        assert hass.states.get("sensor.iwfcam_bh1_fake_0001_session").state == "streaming"

        fake.cfg.replies[(0x40, 1)] = b"OK"
        response = await hass.services.async_call(
            DOMAIN,
            "send_raw_command",
            {
                "config_entry_id": entry.entry_id,
                "command_class": 0x40,
                "sub_command": 1,
                "payload": "01 02",
                "wait": 0.3,
            },
            blocking=True,
            return_response=True,
        )
        # Pushed status records may arrive in the same window: look for our answer.
        assert "OK" in [r["payload_text"] for r in response["records"]]
        assert fake.raw_commands == [(0x40, 1, b"\x01\x02")]

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["entry"]["data"][CONF_PASSWORD] == "**REDACTED**"
        assert diag["control_log"][-1]["payload_hex"] == "4f 4b"
        assert diag["status"]["percent"] == 100  # parsed status, numbers only
        assert "TestNet" not in str(diag)  # no network names anywhere in the diagnostics

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert fake.live_masks[-1] == 0  # stream switched off on unload
    finally:
        await fake.stop()


async def test_mac_learned_later_merges_device(hass: HomeAssistant) -> None:
    """Camera without 17900 answer at setup: once the MAC arrives, the entry reloads and merges."""
    fake = FakeCam()
    await fake.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="iWFCam BH1-FAKE-0001",
        unique_id="BH1-FAKE-0001",
        data={CONF_HOST: "127.0.0.1", CONF_PASSWORD: "secret", CONF_UID: "BH1-FAKE-0001"},
    )
    entry.add_to_hass(hass)
    router_entry = MockConfigEntry(domain="fritz", title="FRITZ!Box")
    router_entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    router_device = dev_reg.async_get_or_create(
        config_entry_id=router_entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "c8:47:8c:00:00:01")},
    )
    client_cls = partial(IWFCamClient, search_port=fake.search_port, broadcast="127.0.0.1")
    answer = {"on": False}

    async def info_fn(host: str, **kwargs):
        # Simulates a camera whose 17900 service does not answer at first.
        if not answer["on"]:
            raise TimeoutError
        return await async_query_device_info(host, port=fake.info_port, timeout=1)

    try:
        with (
            patch("custom_components.iwfcam.IWFCamClient", client_cls),
            patch("custom_components.iwfcam.coordinator.async_query_device_info", info_fn),
            patch("custom_components.iwfcam.async_query_device_info", info_fn),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            own = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
            assert own is not None and own.id != router_device.id

            answer["on"] = True
            await entry.runtime_data.coordinator.async_refresh()
            await hass.async_block_till_done()  # scheduled reload runs here

            device = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
            assert device is not None and device.id == router_device.id
            assert hass.states.get("camera.iwfcam_bh1_fake_0001") is not None
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await fake.stop()


# ----------------------------------------------------------- status entities


def _entry(uid: str = "BH1-FAKE-0001", host: str = "127.0.0.1", **extra) -> MockConfigEntry:
    """Config entry of one fake camera (no MAC, so no router device is involved)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"iWFCam {uid}",
        unique_id=uid,
        data={CONF_HOST: host, CONF_PASSWORD: "secret", CONF_UID: uid, **extra},
    )


class _QuickClient(IWFCamClient):
    """Client whose searches give up fast, so an offline camera does not slow the test."""

    async def async_search(self, timeout: float = 3.0):
        return await super().async_search(min(timeout, 0.6))


@contextmanager
def _patched(fakes: dict[str, FakeCam | None]) -> Iterator[None]:
    """Point the clients of the given UIDs to their fake camera.

    ``None`` stands for a camera that does not answer. The UDP 17900 service is
    switched off (it always times out), the MAC is not needed here.
    """

    def make_client(host, password=None, *, uid=None, **kwargs):
        fake = fakes[uid]
        port = fake.search_port if fake else 9  # port 9: nobody listens
        return _QuickClient(host, password, uid=uid, search_port=port, broadcast="127.0.0.1", **kwargs)

    async def no_info(host: str, **kwargs):
        raise TimeoutError

    with (
        patch("custom_components.iwfcam.IWFCamClient", make_client),
        patch("custom_components.iwfcam.coordinator.async_query_device_info", no_info),
        patch("custom_components.iwfcam.async_query_device_info", no_info),
    ):
        yield


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up an entry and wait for the first polls."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)  # tests may have added it already (to pre-fill the registry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_status_entities(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    # Enable the voltage sensor up front (it is disabled by default, see below).
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "BH1-FAKE-0001_battery_voltage", config_entry=entry,
        suggested_object_id="iwfcam_bh1_fake_0001_battery_voltage", disabled_by=None,
    )
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery").state == "100"
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_charging").state == "on"
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery_voltage").state == "4712"
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_wi_fi_signal").state == "95"
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_sleep_mode").state == "off"
            # The poll closed its session again.
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_session").state == "idle"
            assert fake.logouts >= 2 and fake.raw_commands == []
            assert (0x22, 5) not in fake.status_requests

            device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
            assert device.hw_version == "1.2.0.0"
            assert device.sw_version == "1.5.12.0"  # from the device info record (no 17900 answer here)
            assert entry.data[CONF_HW_VERSION] == "1.2.0.0"
            assert ir.async_get(hass).async_get_issue(DOMAIN, f"sleep_mode_enabled_{entry.entry_id}") is None

            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await fake.stop()


async def test_voltage_sensor_disabled_by_default(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            reg = er.async_get(hass).async_get("sensor.iwfcam_bh1_fake_0001_battery_voltage")
            assert reg is not None and reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert reg.entity_category is not None  # diagnostic
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_sleep_mode_repair_issue(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1, sleep_enabled=True))
    await fake.start()
    entry = _entry()
    issue_id = f"sleep_mode_enabled_{entry.entry_id}"
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_sleep_mode").state == "on"
            issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
            assert issue is not None
            assert issue.translation_key == "sleep_mode_enabled" and not issue.is_fixable
            assert issue.severity is ir.IssueSeverity.WARNING

            fake.cfg.sleep_enabled = False  # switched off in the camera app
            await entry.runtime_data.status_coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_sleep_mode").state == "off"
            assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

            fake.cfg.sleep_enabled = True
            await entry.runtime_data.status_coordinator.async_refresh()
            await hass.async_block_till_done()
            assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None  # unload removes it
            # Nothing but reads was ever sent.
            assert fake.raw_commands == [] and (0x22, 5) not in fake.status_requests
    finally:
        await fake.stop()


async def test_sessions_full_keeps_old_values(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            fake.cfg.sessions_full = True
            await entry.runtime_data.status_coordinator.async_refresh()
            await hass.async_block_till_done()
            assert entry.runtime_data.status_coordinator.last_update_success
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery").state == "100"
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_wrong_password_starts_reauth(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1, password="other"))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
            assert [f["context"]["source"] for f in flows] == [config_entries.SOURCE_REAUTH]
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_offline_camera_status_unavailable(hass: HomeAssistant) -> None:
    # Versions learned earlier stay in the entry and in the device registry.
    entry = _entry(**{CONF_HW_VERSION: "1.2.0.0", CONF_FIRMWARE: "1.5.12 A BH&C"})
    with _patched({"BH1-FAKE-0001": None}):
        await _setup(hass, entry)
        assert entry.state is ConfigEntryState.LOADED
        assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery").state == "unavailable"
        assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_sleep_mode").state == "unavailable"
        assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_connectivity").state == "off"
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
        assert device.hw_version == "1.2.0.0" and device.sw_version == "1.5.12 A BH&C"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_two_cameras_side_by_side(hass: HomeAssistant) -> None:
    fake1 = FakeCam(FakeCamConfig(uid="BH1-FAKE-0001", push_period=0.1, percent=100))
    fake2 = FakeCam(FakeCamConfig(uid="BH1-FAKE-0002", push_period=0.1, percent=55, charging=False))
    await fake1.start()
    await fake2.start()
    entry1, entry2 = _entry("BH1-FAKE-0001"), _entry("BH1-FAKE-0002")
    try:
        with _patched({"BH1-FAKE-0001": fake1, "BH1-FAKE-0002": fake2}):
            await _setup(hass, entry1)
            await _setup(hass, entry2)
            dev_reg = dr.async_get(hass)
            dev1 = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
            dev2 = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0002")})
            assert dev1 is not None and dev2 is not None and dev1.id != dev2.id
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery").state == "100"
            assert hass.states.get("sensor.iwfcam_bh1_fake_0002_battery").state == "55"
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_charging").state == "on"
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0002_charging").state == "off"

            # A poll of camera 1 does not touch camera 2.
            logins2, requests2 = fake2.logins, list(fake2.status_requests)
            await entry1.runtime_data.status_coordinator.async_refresh()
            assert fake2.logins == logins2 and fake2.status_requests == requests2

            assert await hass.config_entries.async_unload(entry1.entry_id)
            assert await hass.config_entries.async_unload(entry2.entry_id)
    finally:
        await fake1.stop()
        await fake2.stop()


async def test_host_name_as_host(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry(host="localhost")
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            assert hass.states.get("binary_sensor.iwfcam_bh1_fake_0001_connectivity").state == "on"
            assert hass.states.get("sensor.iwfcam_bh1_fake_0001_battery").state == "100"
            image = await async_get_image(hass, "camera.iwfcam_bh1_fake_0001")  # session via the name
            assert image.content == FAKE_JPEG
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_raw_service_refuses_sleep_request(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            logins = fake.logins
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(
                    DOMAIN,
                    "send_raw_command",
                    {"config_entry_id": entry.entry_id, "command_class": 0x22, "sub_command": 5},
                    blocking=True,
                )
            assert fake.logins == logins and fake.raw_commands == []  # the camera saw nothing
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_flow_with_host_name_titles_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(
        "custom_components.iwfcam.config_flow._async_validate", return_value=(INFO, "8888")
    ), patch("custom_components.iwfcam.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "camera1.local"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "iWFCam camera1"  # first label, tells several cameras apart
    assert result["data"][CONF_HOST] == "camera1.local"


# ------------------------------------------------------------ control entities

CONTROL_IDS = {
    "switch.iwfcam_bh1_fake_0001_night_vision",
    "switch.iwfcam_bh1_fake_0001_status_led",
    "button.iwfcam_bh1_fake_0001_flip_vertical",
    "button.iwfcam_bh1_fake_0001_mirror_horizontal",
    "number.iwfcam_bh1_fake_0001_brightness",
    "number.iwfcam_bh1_fake_0001_contrast",
}


async def _call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data) -> None:
    """Call an entity service and wait until the state machine is up to date."""
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


async def test_control_entities_exist(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            ent_reg = er.async_get(hass)
            dev_reg = dr.async_get(hass)
            device = dev_reg.async_get_device(identifiers={(DOMAIN, "BH1-FAKE-0001")})
            for entity_id in CONTROL_IDS:
                reg = ent_reg.async_get(entity_id)
                assert reg is not None and reg.device_id == device.id, entity_id
            unique_ids = {ent_reg.async_get(e).unique_id for e in CONTROL_IDS}
            assert len(unique_ids) == 6
            # The initial poll read the camera's values; nothing was written.
            assert hass.states.get("switch.iwfcam_bh1_fake_0001_night_vision").state == "off"
            assert hass.states.get("switch.iwfcam_bh1_fake_0001_status_led").state == "on"
            assert hass.states.get("number.iwfcam_bh1_fake_0001_brightness").state == "50"
            assert hass.states.get("number.iwfcam_bh1_fake_0001_contrast").state == "50"
            assert fake.received == []
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_switches_follow_the_pushed_state(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    night, led = "switch.iwfcam_bh1_fake_0001_night_vision", "switch.iwfcam_bh1_fake_0001_status_led"
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            await _call(hass, "switch", "turn_on", night)
            assert hass.states.get(night).state == "on" and fake.ir
            await _call(hass, "switch", "turn_off", led)  # LEDs off
            assert hass.states.get(led).state == "off" and fake.led_off
            await _call(hass, "switch", "turn_on", led)
            assert hass.states.get(led).state == "on" and not fake.led_off
            await _call(hass, "switch", "turn_off", night)
            assert hass.states.get(night).state == "off" and not fake.ir
            assert [(c, s) for c, s, _ in fake.received] == [(0x13, 3), (0x13, 5), (0x13, 5), (0x13, 4)]
            assert fake.forbidden == []
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_failing_write_keeps_state_and_raises(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "ACK_WAIT", 0.5)
    monkeypatch.setattr(client_mod, "RESEND_AFTER", 0.25)
    monkeypatch.setattr(client_mod, "CONFIRM_WAIT", 0.3)
    monkeypatch.setattr(client_mod, "CONFIRM_READ_WAIT", 0.3)
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    night = "switch.iwfcam_bh1_fake_0001_night_vision"
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            fake.cfg.no_ack = True  # the camera ignores the command
            with pytest.raises(HomeAssistantError):
                await _call(hass, "switch", "turn_on", night)
            assert hass.states.get(night).state == "off"  # unchanged
            fake.cfg.no_ack = False
            fake.cfg.no_push = True  # acknowledged, but the state never changes: the model ignores it
            fake.ir = False
            real_apply = fake._on_setting

            def ignore_ir(proto, rec, addr) -> None:
                real_apply(proto, rec, addr)
                fake.ir = False  # the camera does not really switch

            fake._on_setting = ignore_ir
            with pytest.raises(HomeAssistantError):
                await _call(hass, "switch", "turn_on", night)
            assert hass.states.get(night).state == "off"
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_buttons_send_one_toggle_each(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            await _call(hass, "button", "press", "button.iwfcam_bh1_fake_0001_flip_vertical")
            assert (fake.flip_count, fake.mirror_count) == (1, 0)
            await _call(hass, "button", "press", "button.iwfcam_bh1_fake_0001_mirror_horizontal")
            assert (fake.flip_count, fake.mirror_count) == (1, 1)
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_button_without_ack_raises_and_is_not_resent(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_mod, "ACK_WAIT", 0.5)
    monkeypatch.setattr(client_mod, "RESEND_AFTER", 0.25)
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            fake.cfg.no_ack = True
            with pytest.raises(HomeAssistantError):
                await _call(hass, "button", "press", "button.iwfcam_bh1_fake_0001_flip_vertical")
            assert fake.flip_count == 1  # never resent
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_number_is_optimistic_and_next_poll_corrects(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    bright = "number.iwfcam_bh1_fake_0001_brightness"
    contrast = "number.iwfcam_bh1_fake_0001_contrast"
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            await _call(hass, "number", "set_value", bright, value=80)
            await _call(hass, "number", "set_value", contrast, value=0)
            assert (fake.brightness, fake.contrast) == (80, 0)
            assert hass.states.get(bright).state == "80"  # optimistic after the ack
            assert hass.states.get(contrast).state == "0"
            # Changed behind our back (camera app): the next poll shows the real value.
            fake.brightness = 35
            await entry.runtime_data.status_coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(bright).state == "35"
            assert hass.states.get(contrast).state == "0"
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_number_latest_value_wins(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1, ack_delay=0.1))
    await fake.start()
    entry = _entry()
    bright = "number.iwfcam_bh1_fake_0001_brightness"
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            # A slider drag: many values arrive while the first command is on its way.
            calls = [
                hass.services.async_call("number", "set_value", {"entity_id": bright, "value": v}, blocking=True)
                for v in (10, 20, 30, 40, 50, 60)
            ]
            await asyncio.gather(*calls)
            await hass.async_block_till_done()
            values = [sub for cls, sub, _ in fake.received if cls == 6]
            assert values[0] == 10 and values[-1] == 60
            assert len(values) < 6  # intermediate values were dropped
            assert fake.brightness == 60 and hass.states.get(bright).state == "60"
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_control_entities_unavailable_when_offline(hass: HomeAssistant) -> None:
    entry = _entry()
    with _patched({"BH1-FAKE-0001": None}):
        await _setup(hass, entry)
        for entity_id in CONTROL_IDS:
            assert hass.states.get(entity_id).state == "unavailable", entity_id
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_two_cameras_have_independent_controls(hass: HomeAssistant) -> None:
    fake1 = FakeCam(FakeCamConfig(uid="BH1-FAKE-0001", push_period=0.1))
    fake2 = FakeCam(FakeCamConfig(uid="BH1-FAKE-0002", push_period=0.1))
    await fake1.start()
    await fake2.start()
    entry1, entry2 = _entry("BH1-FAKE-0001"), _entry("BH1-FAKE-0002")
    try:
        with _patched({"BH1-FAKE-0001": fake1, "BH1-FAKE-0002": fake2}):
            await _setup(hass, entry1)
            await _setup(hass, entry2)
            await _call(hass, "switch", "turn_on", "switch.iwfcam_bh1_fake_0001_night_vision")
            await _call(hass, "number", "set_value", "number.iwfcam_bh1_fake_0002_contrast", value=70)
            assert fake1.ir and not fake2.ir
            assert fake2.contrast == 70 and fake1.contrast == 50
            assert hass.states.get("switch.iwfcam_bh1_fake_0002_night_vision").state == "off"
            assert hass.states.get("number.iwfcam_bh1_fake_0001_contrast").state == "50"
            assert await hass.config_entries.async_unload(entry1.entry_id)
            assert await hass.config_entries.async_unload(entry2.entry_id)
    finally:
        await fake1.stop()
        await fake2.stop()


async def test_raw_service_never_delivers_sleep_to_the_fake(hass: HomeAssistant) -> None:
    """Raw service and entities share the guard: 0x22 / 5 never leaves the integration."""
    fake = FakeCam(FakeCamConfig(push_period=0.1))
    await fake.start()
    entry = _entry()
    try:
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(
                    DOMAIN,
                    "send_raw_command",
                    {"config_entry_id": entry.entry_id, "command_class": 0x22, "sub_command": 5},
                    blocking=True,
                )
            assert fake.forbidden == []
            assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()
