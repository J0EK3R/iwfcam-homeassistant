"""Shared fixtures."""

from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/iwfcam in every test."""
    yield


@pytest.fixture(autouse=True)
def allow_sockets(socket_enabled):
    """The tests talk UDP to the fake camera on 127.0.0.1 only."""
    yield


@pytest.fixture(autouse=True)
def no_vendor_contact():
    """Never contact the real vendor update service: the default URL points at a closed local port.

    Tests of the firmware feature start their own mock service and patch the URL again.
    """
    with patch("custom_components.iwfcam.firmware.UPDATE_URL", "http://127.0.0.1:1"):
        yield


from .playback_fakes import ffmpeg_proc  # noqa: E402, F401  (fixture of the playback tests)
