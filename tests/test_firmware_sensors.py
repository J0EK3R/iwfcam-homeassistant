"""Always-visible firmware version sensors (installed, latest, model, variant).

They reuse the firmware coordinator data: stock vs custom middle token (also a
multi-character one), up to date vs offer, and an unreachable vendor server.
Only the local fake camera and the mock vendor server are contacted.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.iwfcam.protocol.firmware import model_token

from .test_firmware import FW_PREFIX, Vendor, firmware_setup, make_image

INSTALLED = f"sensor.{FW_PREFIX}_firmware_version"
LATEST = f"sensor.{FW_PREFIX}_latest_official_firmware_version"
MODEL = f"sensor.{FW_PREFIX}_firmware_model"
VARIANT = f"sensor.{FW_PREFIX}_firmware_variant"


@pytest.mark.parametrize(
    ("model", "token"),
    [
        ("1.5.12 A BH&C", "A"),
        ("1.5.12 C01 BH&C,", "C01"),  # multi-character token is returned whole
        ("1.5.12", None),  # malformed: no middle token
        ("1.5.12 BH&C", None),
        ("", None),
    ],
)
def test_model_token(model: str, token: str | None) -> None:
    assert model_token(model) == token


async def test_sensors_stock_with_offer(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image())):
        assert hass.states.get(INSTALLED).state == "1.5.12"
        assert hass.states.get(LATEST).state == "1.5.14"  # newer official version offered
        assert hass.states.get(MODEL).state == "1.5.12 A BH&C"
        assert hass.states.get(VARIANT).state == "stock"  # stock token A is shown as "stock"


async def test_sensors_up_to_date(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image(), offer=None)):
        # The numbers stay visible although the update entity hides them when up to date.
        assert hass.states.get(INSTALLED).state == hass.states.get(LATEST).state == "1.5.12"


@pytest.mark.parametrize(("model", "variant"), [(b"1.5.12 B BH&C,", "B"), (b"1.5.12 C01 BH&C,", "C01")])
async def test_variant_shows_custom_token(hass: HomeAssistant, tmp_path: Path, model: bytes, variant: str) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image()), model=model):
        assert hass.states.get(VARIANT).state == variant
        assert hass.states.get(MODEL).state == model.decode().rstrip(",")


async def test_vendor_unreachable_keeps_installed(hass: HomeAssistant, tmp_path: Path) -> None:
    async with firmware_setup(hass, tmp_path, Vendor(make_image(), status=500)):
        assert hass.states.get(LATEST).state == "unavailable"  # unknown, not an error
        assert hass.states.get(INSTALLED).state == "1.5.12"
        assert hass.states.get(MODEL).state == "1.5.12 A BH&C"
        assert hass.states.get(VARIANT).state == "stock"
