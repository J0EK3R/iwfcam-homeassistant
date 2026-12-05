"""Shared fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/iwfcam in every test."""
    yield


@pytest.fixture(autouse=True)
def allow_sockets(socket_enabled):
    """The tests talk UDP to the fake camera on 127.0.0.1 only."""
    yield
