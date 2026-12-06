"""The camera entity's stream source: user override, built-in go2rtc source, token handling."""

from __future__ import annotations

import logging
import re

import pytest
from homeassistant.components.camera import CameraEntityFeature, async_get_stream_source
from homeassistant.core import HomeAssistant

from custom_components.iwfcam.const import (
    CONF_BUILTIN_STREAM,
    CONF_STREAM_SOURCE,
    CONF_STREAM_TOKEN,
)
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics
from custom_components.iwfcam.stream.manager import redact_url

from .fakecam import FakeCam
from .test_integration import _entry, _patched, _setup

ENTITY = "camera.iwfcam_bh1_fake_0001"
BUILTIN = re.compile(r"^ffmpeg:rtsp://127\.0\.0\.1:\d+/[0-9a-f]{32}#video=h264#audio=opus$")


@pytest.fixture
async def fake():
    cam = FakeCam()
    await cam.start()
    yield cam
    await cam.stop()


def _entry_with_options(hass: HomeAssistant, options: dict):
    """Config entry of the fake camera with the given options (set before the setup)."""
    entry = _entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    return entry


def _features(hass: HomeAssistant) -> int:
    return hass.states.get(ENTITY).attributes["supported_features"]


async def test_builtin_source_needs_go2rtc(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert await async_get_stream_source(hass, ENTITY) is None  # go2rtc not loaded
        assert not _features(hass) & CameraEntityFeature.STREAM
        hass.config.components.add("go2rtc")
        source = await async_get_stream_source(hass, ENTITY)
        assert BUILTIN.match(source)
        assert source.split("/")[-1].split("#")[0] == entry.data[CONF_STREAM_TOKEN]
        assert hass.config_entries.async_get_entry(entry.entry_id).runtime_data.stream_server.running
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_stream_feature_follows_go2rtc(hass: HomeAssistant, fake: FakeCam) -> None:
    hass.config.components.add("go2rtc")
    entry = _entry()
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert _features(hass) & CameraEntityFeature.STREAM
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_user_source_wins(hass: HomeAssistant, fake: FakeCam) -> None:
    hass.config.components.add("go2rtc")
    entry = _entry_with_options(hass, {CONF_STREAM_SOURCE: "rtsp://192.0.2.10:8554/cam1_h264"})
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert await async_get_stream_source(hass, ENTITY) == "rtsp://192.0.2.10:8554/cam1_h264"
        assert _features(hass) & CameraEntityFeature.STREAM
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_user_source_works_without_go2rtc(hass: HomeAssistant, fake: FakeCam) -> None:
    """As in 0.4.0: a configured source is reported even when go2rtc is not loaded."""
    options = {CONF_STREAM_SOURCE: "rtsp://192.0.2.10:8554/cam1_h264", CONF_BUILTIN_STREAM: False}
    entry = _entry_with_options(hass, options)
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert await async_get_stream_source(hass, ENTITY) == "rtsp://192.0.2.10:8554/cam1_h264"
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_option_off_disables_the_builtin_source(hass: HomeAssistant, fake: FakeCam) -> None:
    hass.config.components.add("go2rtc")
    entry = _entry_with_options(hass, {CONF_BUILTIN_STREAM: False})
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        assert await async_get_stream_source(hass, ENTITY) is None
        assert not _features(hass) & CameraEntityFeature.STREAM
        assert entry.runtime_data.stream_server is None
        assert CONF_STREAM_TOKEN not in entry.data  # nothing is created while the option is off
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_cameras_get_different_tokens_and_share_one_server(hass: HomeAssistant) -> None:
    hass.config.components.add("go2rtc")
    one, two = FakeCam(), FakeCam()
    await one.start()
    await two.start()
    first = _entry("BH1-FAKE-0001")
    second = _entry("BH1-FAKE-0002")
    try:
        with _patched({"BH1-FAKE-0001": one, "BH1-FAKE-0002": two}):
            await _setup(hass, first)
            await _setup(hass, second)
            assert first.data[CONF_STREAM_TOKEN] != second.data[CONF_STREAM_TOKEN]
            assert first.runtime_data.stream_server is second.runtime_data.stream_server
            server = first.runtime_data.stream_server
            await hass.config_entries.async_unload(first.entry_id)
            await hass.async_block_till_done()
            assert server.running  # the second camera still needs it
            await hass.config_entries.async_unload(second.entry_id)
            await hass.async_block_till_done()
            assert not server.running  # the last one stops it
    finally:
        await one.stop()
        await two.stop()


async def test_token_is_kept_across_reloads(hass: HomeAssistant, fake: FakeCam) -> None:
    entry = _entry()
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        token = entry.data[CONF_STREAM_TOKEN]
        assert len(token) == 32
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data[CONF_STREAM_TOKEN] == token
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_token_never_in_logs_or_diagnostics(
    hass: HomeAssistant, fake: FakeCam, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    hass.config.components.add("go2rtc")
    entry = _entry()
    with _patched({"BH1-FAKE-0001": fake}):
        await _setup(hass, entry)
        await async_get_stream_source(hass, ENTITY)
        token = entry.data[CONF_STREAM_TOKEN]
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert token not in str(diag)
        assert diag["builtin_stream"]["enabled"] and diag["builtin_stream"]["port"]
        assert diag["entry"]["data"][CONF_STREAM_TOKEN] == "**REDACTED**"
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert token not in caplog.text
    assert "stream source of" in caplog.text  # the source was logged, with the token masked


def test_redact_url() -> None:
    assert redact_url("ffmpeg:rtsp://127.0.0.1:1234/abcdef#video=h264") == "ffmpeg:rtsp://127.0.0.1:1234/<token>#video=h264"
    assert redact_url("no url") == "no url"


def test_redact_url_hides_login_even_with_a_raw_at_sign() -> None:
    assert redact_url("rtsp://user:p@ss@192.0.2.1:8560/abc123") == "rtsp://192.0.2.1:8560/<token>"
    assert redact_url("rtsp://u:pw@192.0.2.1:8560/abc123") == "rtsp://192.0.2.1:8560/<token>"
