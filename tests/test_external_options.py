"""The external go2rtc stream in Home Assistant: options flow, lifecycle, shared session, secrets."""

from __future__ import annotations

import asyncio
import logging
import socket

import pytest
from homeassistant.components.camera import async_get_stream_source
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.iwfcam.const import (
    AUTH_NONE,
    CONF_BUILTIN_STREAM,
    CONF_EXTERNAL_ALLOWED,
    CONF_EXTERNAL_AUTH,
    CONF_EXTERNAL_ENABLED,
    CONF_EXTERNAL_LISTEN,
    CONF_EXTERNAL_PASSWORD,
    CONF_EXTERNAL_PORT,
    CONF_EXTERNAL_REGENERATE,
    CONF_EXTERNAL_SECRET_PATH,
    CONF_EXTERNAL_TOKEN,
    CONF_EXTERNAL_USERNAME,
    CONF_IDLE_TIMEOUT,
    CONF_STREAM_SOURCE,
    CONF_STREAM_TOKEN,
    DOMAIN,
)
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics
from custom_components.iwfcam.stream import access
from custom_components.iwfcam.stream.manager import external_issue_id

from .fakecam import FakeCam
from .test_external_rtsp import AuthClient, _connect
from .test_integration import _entry, _patched, _setup
from .test_rtsp import RtspClient, _eventually

ENTITY = "camera.iwfcam_bh1_fake_0001"


@pytest.fixture
async def fake():
    cam = FakeCam()
    await cam.start()
    yield cam
    await cam.stop()


def _free_port() -> int:
    """A currently unused TCP port on loopback (the listener binds it a moment later)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _external(port: int | None = None, **kw) -> dict:
    """Entry options with the external stream on (loopback, Digest) plus overrides."""
    return {CONF_EXTERNAL_ENABLED: True, CONF_EXTERNAL_PORT: port or _free_port(), **kw}


def _entry_with_options(hass: HomeAssistant, options: dict, uid: str = "BH1-FAKE-0001"):
    entry = _entry(uid)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    return entry


async def _unload(hass: HomeAssistant, entry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _form(**kw) -> dict:
    """Complete input of the options form (the UI always submits every field)."""
    base = {
        CONF_BUILTIN_STREAM: True, CONF_IDLE_TIMEOUT: 30, CONF_EXTERNAL_ENABLED: True,
        CONF_EXTERNAL_LISTEN: "127.0.0.1", CONF_EXTERNAL_PORT: 8560, CONF_EXTERNAL_ALLOWED: "127.0.0.1",
        CONF_EXTERNAL_AUTH: "digest", CONF_EXTERNAL_USERNAME: "iwfcam", CONF_EXTERNAL_SECRET_PATH: True,
        CONF_EXTERNAL_REGENERATE: False,
    }
    return {**base, **kw}


async def _open_settings(hass: HomeAssistant, entry_id: str):
    """Start the options flow and pick "settings" in its menu."""
    menu = await hass.config_entries.options.async_init(entry_id)
    assert menu["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "settings"})


async def _configure(hass: HomeAssistant, entry, user_input: dict):
    result = await _open_settings(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "settings"
    return result, await hass.config_entries.options.async_configure(result["flow_id"], user_input)


# ------------------------------------------------------------ options flow


async def test_flow_shows_the_source_line_and_saves(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    result, step = await _configure(hass, entry, _form(external_port=8570))
    assert step["type"] is FlowResultType.FORM and step["step_id"] == "go2rtc_line"
    line = step["description_placeholders"]["line"]
    done = await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    options = entry.options
    assert options[CONF_EXTERNAL_PORT] == 8570 and options[CONF_EXTERNAL_ENABLED] is True
    assert len(options[CONF_EXTERNAL_PASSWORD]) >= 24 and len(options[CONF_EXTERNAL_TOKEN]) == 32
    assert CONF_EXTERNAL_REGENERATE not in options
    assert line == f"rtsp://iwfcam:{options[CONF_EXTERNAL_PASSWORD]}@127.0.0.1:8570/{options[CONF_EXTERNAL_TOKEN]}"


async def test_flow_disabled_saves_without_secrets(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    _, done = await _configure(hass, entry, _form(external_enabled=False))
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_EXTERNAL_PASSWORD not in entry.options and CONF_EXTERNAL_TOKEN not in entry.options


async def test_flow_form_shows_the_line_only_while_enabled(hass: HomeAssistant) -> None:
    off = _entry()
    off.add_to_hass(hass)
    result = await _open_settings(hass, off.entry_id)
    assert result["description_placeholders"]["line"] == "-"
    on = _entry("BH1-FAKE-0002")
    on.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        on, options=_external(
            8571, **{CONF_EXTERNAL_PASSWORD: "pw", CONF_EXTERNAL_TOKEN: "t" * 32, CONF_EXTERNAL_LISTEN: "127.0.0.1"}
        )
    )
    result = await _open_settings(hass, on.entry_id)
    assert result["description_placeholders"]["line"] == f"rtsp://iwfcam:pw@127.0.0.1:8571/{'t' * 32}"


@pytest.mark.parametrize(
    ("changes", "field", "key"),
    [
        ({CONF_EXTERNAL_LISTEN: "camera.example"}, CONF_EXTERNAL_LISTEN, "invalid_listen"),
        ({CONF_EXTERNAL_ALLOWED: "nonsense"}, CONF_EXTERNAL_ALLOWED, "invalid_network"),
        ({CONF_EXTERNAL_ALLOWED: "0.0.0.0/0"}, CONF_EXTERNAL_ALLOWED, "invalid_network"),
        ({CONF_EXTERNAL_USERNAME: "bad name"}, CONF_EXTERNAL_USERNAME, "invalid_username"),
        ({CONF_EXTERNAL_PASSWORD: "short"}, CONF_EXTERNAL_PASSWORD, "password_too_short"),
        (
            {CONF_EXTERNAL_AUTH: AUTH_NONE, CONF_EXTERNAL_LISTEN: "0.0.0.0", CONF_EXTERNAL_ALLOWED: "10.0.0.0/8"},
            CONF_EXTERNAL_AUTH,
            "open_without_auth",
        ),
    ],
)
async def test_flow_validation_errors(hass: HomeAssistant, changes: dict, field: str, key: str) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    _, result = await _configure(hass, entry, _form(**changes))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "settings"
    assert result["errors"] == {field: key}
    assert CONF_EXTERNAL_ENABLED not in entry.options  # nothing was saved


async def test_flow_auth_none_is_fine_for_a_narrow_network(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    narrow = _form(external_auth=AUTH_NONE, external_listen="0.0.0.0", external_allowed="192.0.2.0/24")
    _, step = await _configure(hass, entry, narrow)
    assert step["step_id"] == "go2rtc_line"
    assert "@" not in step["description_placeholders"]["line"]  # no login in the line


async def test_flow_reports_a_port_used_by_another_camera(hass: HomeAssistant) -> None:
    _entry_with_options(hass, _external(8580), "BH1-FAKE-0001")
    second = _entry("BH1-FAKE-0002")
    second.add_to_hass(hass)
    _, result = await _configure(hass, second, _form(external_port=8580))
    assert result["errors"] == {CONF_EXTERNAL_PORT: "port_in_use"}
    # The form suggests the first free port for a camera that never used the option.
    fresh = await _open_settings(hass, second.entry_id)
    assert fresh["data_schema"]({CONF_EXTERNAL_ALLOWED: "127.0.0.1"})[CONF_EXTERNAL_PORT] == 8560


async def test_flow_keeps_secrets_and_regenerate_replaces_them(hass: HomeAssistant) -> None:
    entry = _entry_with_options(
        hass, _external(8581, **{CONF_EXTERNAL_PASSWORD: "old-password-123", CONF_EXTERNAL_TOKEN: "o" * 32})
    )
    _, step = await _configure(hass, entry, _form(external_port=8581))
    await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert (entry.options[CONF_EXTERNAL_PASSWORD], entry.options[CONF_EXTERNAL_TOKEN]) == ("old-password-123", "o" * 32)
    _, step = await _configure(hass, entry, _form(external_port=8581, external_regenerate=True))
    await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert entry.options[CONF_EXTERNAL_PASSWORD] != "old-password-123"
    assert entry.options[CONF_EXTERNAL_TOKEN] != "o" * 32
    _, step = await _configure(hass, entry, _form(external_port=8581, external_password="my own long password"))
    await hass.config_entries.options.async_configure(step["flow_id"], {})
    assert entry.options[CONF_EXTERNAL_PASSWORD] == "my own long password"


# --------------------------------------------------------------- lifecycle


async def test_050_options_load_unchanged_and_open_no_socket(hass: HomeAssistant, fake: FakeCam) -> None:
    options = {CONF_BUILTIN_STREAM: True, CONF_IDLE_TIMEOUT: 30, CONF_STREAM_SOURCE: ""}
    entry = _entry_with_options(hass, dict(options))
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert entry.runtime_data.external_server is None
        assert dict(entry.options) == options  # no password or token was generated
        await _unload(hass, entry)


async def test_enabled_entry_generates_secrets_opens_and_closes_the_port(hass: HomeAssistant, fake: FakeCam) -> None:
    port = _free_port()
    entry = _entry_with_options(hass, {CONF_EXTERNAL_ENABLED: True, CONF_EXTERNAL_PORT: port})
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        server = entry.runtime_data.external_server
        assert server is not None and server.running and server.port == port
        assert len(entry.options[CONF_EXTERNAL_PASSWORD]) >= 24 and len(entry.options[CONF_EXTERNAL_TOKEN]) == 32
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await _unload(hass, entry)
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


async def test_bind_failure_is_a_repair_issue_and_the_entry_still_loads(hass: HomeAssistant, fake: FakeCam) -> None:
    hass.config.components.add("go2rtc")
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        entry = _entry_with_options(hass, {CONF_EXTERNAL_ENABLED: True, CONF_EXTERNAL_PORT: port})
        with _patched({"BH1-FAKE-0001": fake}):
            await _setup(hass, entry)
            assert entry.state.name == "LOADED" and entry.runtime_data.external_server is None
            issue = ir.async_get(hass).async_get_issue(DOMAIN, external_issue_id(entry.entry_id))
            assert issue is not None and issue.translation_placeholders["port"] == str(port)
            assert entry.options[CONF_EXTERNAL_PASSWORD] not in str(issue.translation_placeholders)
            assert await async_get_stream_source(hass, ENTITY)  # the built-in stream is unaffected
            await _unload(hass, entry)
            assert ir.async_get(hass).async_get_issue(DOMAIN, external_issue_id(entry.entry_id)) is None


async def test_two_cameras_two_ports_and_the_stream_source_is_untouched(hass: HomeAssistant) -> None:
    hass.config.components.add("go2rtc")
    one, two = FakeCam(), FakeCam()
    await one.start()
    await two.start()
    first = _entry_with_options(hass, _external(), "BH1-FAKE-0001")
    second = _entry_with_options(hass, _external(), "BH1-FAKE-0002")
    try:
        with _patched({"BH1-FAKE-0001": one, "BH1-FAKE-0002": two}):
            await _setup(hass, first)  # Home Assistant sets up every entry of the domain
            assert second.state.name == "LOADED"
            a, b = first.runtime_data.external_server, second.runtime_data.external_server
            assert a.running and b.running and a.port != b.port
            assert first.options[CONF_EXTERNAL_TOKEN] != second.options[CONF_EXTERNAL_TOKEN]
            source = await async_get_stream_source(hass, ENTITY)
            assert source.startswith("ffmpeg:rtsp://127.0.0.1:") and first.options[CONF_EXTERNAL_TOKEN] not in source
            await _unload(hass, first)
            assert b.running  # the other camera keeps its listener
            await _unload(hass, second)
    finally:
        await one.stop()
        await two.stop()


async def test_option_change_reloads_with_the_new_port(hass: HomeAssistant, fake: FakeCam) -> None:
    first, second = _free_port(), _free_port()
    entry = _entry_with_options(hass, {CONF_EXTERNAL_ENABLED: True, CONF_EXTERNAL_PORT: first})
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_EXTERNAL_PORT: second})
        await hass.async_block_till_done()
        assert entry.runtime_data.external_server.port == second
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", first)
        await _unload(hass, entry)


# ------------------------------------------------------------ shared session


async def test_internal_and_external_viewers_share_one_camera_session(hass: HomeAssistant, fake: FakeCam) -> None:
    port = _free_port()
    options = {CONF_EXTERNAL_ENABLED: True, CONF_EXTERNAL_PORT: port, CONF_IDLE_TIMEOUT: 1}
    entry = _entry_with_options(hass, options)
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        data = entry.runtime_data
        await _eventually(lambda: not data.client.connected, timeout=6)  # the setup polls are done
        logins_before = fake.logins
        path = entry.options[CONF_EXTERNAL_TOKEN]
        external = await _connect(data.external_server, AuthClient)
        external.password = entry.options[CONF_EXTERNAL_PASSWORD]
        await external.play(path)
        internal = await RtspClient.connect(data.stream_server.port)
        await internal.play(entry.data[CONF_STREAM_TOKEN])
        await _eventually(lambda: data.client.streaming)
        await data.client.async_read_status()  # status poll and a control command join the same session
        await data.client.async_sync_time()
        assert (await external.frame())[0] in (0, 2) and (await internal.frame())[0] in (0, 2)
        assert fake.logins - logins_before == 1  # exactly one camera login for all of them
        await external.close()
        await internal.close()
        await _eventually(lambda: not data.client.connected, timeout=6)  # the session ends after the idle timeout
        await _unload(hass, entry)


# ------------------------------------------------------------------ secrets


async def test_secrets_never_in_logs_or_diagnostics(
    hass: HomeAssistant, fake: FakeCam, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = _entry_with_options(hass, _external(**{CONF_EXTERNAL_ALLOWED: "127.0.0.1"}))
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        password, token = entry.options[CONF_EXTERNAL_PASSWORD], entry.options[CONF_EXTERNAL_TOKEN]
        line = access.build_source_line(entry.options, "127.0.0.1")
        client = await _connect(entry.runtime_data.external_server, AuthClient)
        client.password = "wrong-password-xyz"
        await client.request("DESCRIBE", client.url(token))  # a failed login is logged without secrets
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["entry"]["options"][CONF_EXTERNAL_PASSWORD] == "**REDACTED**"
        assert diag["entry"]["options"][CONF_EXTERNAL_TOKEN] == "**REDACTED**"
        external = diag["external_stream"]
        assert external["enabled"] and external["bound"] and external["auth"] == "digest"
        assert external["port"] == entry.options[CONF_EXTERNAL_PORT]
        for secret in (password, token, line, "wrong-password-xyz"):
            assert secret not in str(diag)
        await _unload(hass, entry)
    for secret in (password, token, line, "wrong-password-xyz"):
        assert secret not in caplog.text


async def test_diagnostics_without_external_stream(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["external_stream"]["enabled"] is False and diag["external_stream"]["clients"] == 0
        await _unload(hass, entry)


