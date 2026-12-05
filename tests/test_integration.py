"""Home Assistant tests: config flow, setup, entities, service, diagnostics."""

from __future__ import annotations

from functools import partial
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iwfcam.const import CONF_MAC, CONF_UID, DOMAIN
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics
from custom_components.iwfcam.protocol import CameraInfo, IWFCamClient
from custom_components.iwfcam.protocol.info import async_query_device_info

from .fakecam import FAKE_JPEG, FakeCam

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
    fake = FakeCam()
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
        assert response["records"][0]["payload_text"] == "OK"
        assert fake.raw_commands == [(0x40, 1, b"\x01\x02")]

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["entry"]["data"][CONF_PASSWORD] == "**REDACTED**"
        assert diag["control_log"][-1]["payload_hex"] == "4f 4b"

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
