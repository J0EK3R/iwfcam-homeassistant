"""Tests of tools/probe_commands.py against the fake camera."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from functools import partial
from pathlib import Path

from custom_components.iwfcam.protocol import IWFCamClient
from custom_components.iwfcam.protocol.info import async_query_device_info

from .fakecam import FakeCam

_SPEC = importlib.util.spec_from_file_location(
    "probe_commands", Path(__file__).resolve().parent.parent / "tools" / "probe_commands.py"
)
probe_commands = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_commands"] = probe_commands
_SPEC.loader.exec_module(probe_commands)


async def test_probe(monkeypatch) -> None:
    fake = FakeCam()
    await fake.start()
    fake.cfg.replies[(0x0E, 2)] = b"wifi"
    monkeypatch.setattr(
        probe_commands,
        "IWFCamClient",
        partial(IWFCamClient, search_port=fake.search_port, broadcast="127.0.0.1"),
    )
    try:
        result = await probe_commands.probe("127.0.0.1", "secret", wait=0.1, info_port=fake.info_port)
        await asyncio.sleep(0.1)  # let the fake camera receive the logout
    finally:
        await fake.stop()
    assert len(result["requests"]) == len(probe_commands.GET_REQUESTS)
    answers = {r["class"] + "/" + r["sub"]: r["answers"] for r in result["requests"]}
    assert answers["0xe/0x2"][0]["text"] == "wifi"
    assert fake.logouts == 2
    assert result["device_info"]["firmware"] == "1.5.12 A BH&C"


async def test_device_info() -> None:
    fake = FakeCam()
    await fake.start()
    try:
        info = await async_query_device_info("127.0.0.1", port=fake.info_port, timeout=1)
    finally:
        await fake.stop()
    assert info.mac == "c8:47:8c:00:00:01"
    assert info.firmware == "1.5.12 A BH&C"
    assert info.uid == "BH1-FAKE-0001"
    assert info.ip == "127.0.0.1"
