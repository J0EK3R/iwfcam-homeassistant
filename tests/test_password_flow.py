"""Options flow "Change camera password": menu, validation, orchestration and secret hygiene.

Runs against the in-process fake camera; only made-up passwords are used.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.iwfcam import config_flow
from custom_components.iwfcam.config_flow import CONF_NEW_PASSWORD, CONF_NEW_PASSWORD_REPEAT
from custom_components.iwfcam.const import DOMAIN
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics

from .fakecam import FakeCam, FakeCamConfig
from .test_integration import _entry, _QuickClient, _setup

OLD, NEW = "secret", "n3w-Passw0rd"
UID = "BH1-FAKE-0001"


@contextmanager
def _camera(fake: FakeCam) -> Iterator[None]:
    """Point the integration client and the flow's throw-away clients to the fake camera."""

    def make_client(host, password=None, *, uid=None, **kwargs):
        return _QuickClient(host, password, uid=uid, search_port=fake.search_port, broadcast="127.0.0.1", **kwargs)

    async def no_info(host: str, **kwargs):
        raise TimeoutError

    with (
        patch("custom_components.iwfcam.IWFCamClient", make_client),
        patch("custom_components.iwfcam.config_flow.IWFCamClient", make_client),
        patch("custom_components.iwfcam.coordinator.async_query_device_info", no_info),
        patch("custom_components.iwfcam.async_query_device_info", no_info),
    ):
        yield


@pytest.fixture
async def fake():
    cam = FakeCam(FakeCamConfig(push_period=0.1))
    await cam.start()
    yield cam
    await cam.stop()


async def _open_password_form(hass: HomeAssistant, entry) -> dict:
    """Start the options flow and pick the password entry of the menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "password"})


async def _submit(hass: HomeAssistant, form: dict, new: str, repeat: str | None = None) -> dict:
    return await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_NEW_PASSWORD: new, CONF_NEW_PASSWORD_REPEAT: new if repeat is None else repeat}
    )


async def test_menu_offers_settings_and_password(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.MENU
        assert result["menu_options"] == ["settings", "firmware", "password"]
        form = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
        assert form["type"] is FlowResultType.FORM and form["step_id"] == "settings"
        done = await hass.config_entries.options.async_configure(
            form["flow_id"], {"builtin_stream": True, "stream_source": "", "idle_timeout": 30}
        )
        assert done["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()  # the option change reloads the entry
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("new", "repeat", "key"),
    [
        ("", "", "password_empty"),
        ("a" * 16, "a" * 16, "password_too_long"),
        ("hällo", "hällo", "password_not_ascii"),
        (OLD, OLD, "password_unchanged"),
        (NEW, "other", "password_mismatch"),
    ],
)
async def test_validation_errors(hass: HomeAssistant, fake: FakeCam, new: str, repeat: str, key: str) -> None:
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, new, repeat)
        assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": key}
        assert fake.received == [] and fake.password == OLD  # nothing was sent
        await hass.config_entries.async_unload(entry.entry_id)


async def test_change_succeeds(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        client = entry.runtime_data.client
        options_before = dict(entry.options)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)

        assert result["type"] is FlowResultType.ABORT and result["reason"] == "password_changed"
        assert fake.password == NEW and fake.password_changes == [(OLD, NEW)]
        assert entry.data[CONF_PASSWORD] == NEW and dict(entry.options) == options_before
        assert entry.state is ConfigEntryState.LOADED and entry.runtime_data.client is client  # no reload
        assert client.accepted_password == NEW
        # The shared client's next login uses the new password.
        await client.async_close()
        await client.async_sync_time()
        assert client.accepted_password == NEW
        await hass.config_entries.async_unload(entry.entry_id)


async def test_camera_ignores_the_change_rolls_back(hass: HomeAssistant, fake: FakeCam) -> None:
    fake.cfg.ignore_password_change = True
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "password_not_applied"
        assert entry.data[CONF_PASSWORD] == OLD and entry.runtime_data.client.accepted_password == OLD
        assert fake.password == OLD
        await hass.config_entries.async_unload(entry.entry_id)


async def test_lost_ack_but_applied_counts_as_changed(hass: HomeAssistant, fake: FakeCam) -> None:
    fake.cfg.no_password_ack = True
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["reason"] == "password_changed"
        assert entry.data[CONF_PASSWORD] == NEW and fake.password == NEW
        await hass.config_entries.async_unload(entry.entry_id)


async def test_lost_ack_and_not_applied_stores_nothing(hass: HomeAssistant, fake: FakeCam) -> None:
    fake.cfg.no_password_ack = True
    fake.cfg.ignore_password_change = True
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["reason"] == "password_not_applied"
        assert entry.data[CONF_PASSWORD] == OLD and entry.runtime_data.client.accepted_password == OLD
        await hass.config_entries.async_unload(entry.entry_id)


async def test_unverifiable_keeps_the_new_password(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()

    async def unreachable(host: str, password: str, uid: str | None) -> str:
        return "unreachable"

    with _camera(fake), patch.object(config_flow, "_async_probe", unreachable):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["reason"] == "password_unverified"
        assert entry.data[CONF_PASSWORD] == NEW and entry.runtime_data.client.accepted_password == NEW
        await hass.config_entries.async_unload(entry.entry_id)


async def test_both_passwords_rejected_keeps_the_new_one(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()

    async def rejected(host: str, password: str, uid: str | None) -> str:
        return "rejected"

    with _camera(fake), patch.object(config_flow, "_async_probe", rejected):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["reason"] == "password_unverified"
        assert entry.data[CONF_PASSWORD] == NEW  # reauth repairs it on the next poll
        await hass.config_entries.async_unload(entry.entry_id)


async def test_full_camera_frees_the_shared_session_for_the_verification(
    hass: HomeAssistant, fake: FakeCam
) -> None:
    fake.cfg.max_sessions = 1  # the shared session holds the only slot
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        assert result["reason"] == "password_changed"
        assert entry.data[CONF_PASSWORD] == NEW and fake.logouts >= 2  # shared session was closed
        await hass.config_entries.async_unload(entry.entry_id)


async def test_not_loaded_entry_aborts(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    entry.add_to_hass(hass)  # never set up
    result = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "password"})
    assert form["type"] is FlowResultType.ABORT and form["reason"] == "entry_not_loaded"


async def test_offline_camera_is_a_form_error_and_sends_nothing(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        await fake.stop()  # the camera disappears
        result = await _submit(hass, form, NEW)
        assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "cannot_connect"}
        assert entry.data[CONF_PASSWORD] == OLD and fake.password_changes == []
        await hass.config_entries.async_unload(entry.entry_id)


async def test_secret_hygiene(hass: HomeAssistant, fake: FakeCam, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.iwfcam")
    entry = _entry()
    with _camera(fake):
        await _setup(hass, entry)
        form = await _open_password_form(hass, entry)
        result = await _submit(hass, form, NEW)
        diag = await async_get_config_entry_diagnostics(hass, entry)

        # No service can change the password: only the raw command (which refuses the credential
        # class) and the SD card / schedule services exist.
        assert set(hass.services.async_services_for_domain(DOMAIN)) == {
            "send_raw_command",
            "list_recordings",
            "download_recording",
        }
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "send_raw_command",
                {"config_entry_id": entry.entry_id, "command_class": 0x12, "sub_command": 1, "payload": "00"},
                blocking=True,
            )
        await hass.config_entries.async_unload(entry.entry_id)

    secrets = [OLD, NEW]
    secrets += [s.encode().hex() for s in secrets] + [repr(s.encode()) for s in secrets]
    log_text = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    # The stored password is the only place the new one may live; everything else is clean.
    dumps = {
        "logs": log_text,
        "result": json.dumps(result, default=str),
        "options": json.dumps(dict(entry.options)),
        "diagnostics": json.dumps(diag, default=str),
    }
    for name, text in dumps.items():
        for secret in secrets:
            assert secret not in text, f"password found in {name}"
    sent = [e for e in diag["control_log"] if e["direction"] == "tx" and e["class"] == "0x12"]
    assert len(sent) == 1 and sent[0]["length"] == 68 and sent[0]["payload_hex"] == ""
