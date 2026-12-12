"""Translation files: hassfest rejects HTML, so no string may contain angle brackets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import custom_components.iwfcam  # noqa: F401  (the autouse fixtures of conftest.py need it loaded)

_DIR = Path(__file__).parent.parent / "custom_components" / "iwfcam"
_FILES = [_DIR / "strings.json", *sorted((_DIR / "translations").glob("*.json"))]


def _strings(node):
    """Yield every string value of a nested JSON structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
def test_no_html_in_strings(path: Path) -> None:
    bad = [s for s in _strings(json.loads(path.read_text(encoding="utf-8"))) if "<" in s or ">" in s]
    assert not bad


def _keys(node, prefix: str = ""):
    """Yield the dotted path of every leaf of a nested JSON structure."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _keys(value, f"{prefix}{key}.")
    else:
        yield prefix.rstrip(".")


def test_german_and_english_have_the_same_keys() -> None:
    load = lambda p: json.loads(p.read_text(encoding="utf-8"))  # noqa: E731
    english, german = load(_DIR / "translations" / "en.json"), load(_DIR / "translations" / "de.json")
    assert set(_keys(english)) == set(_keys(german))
    assert load(_DIR / "strings.json") == english  # strings.json is the source of translations/en.json


# Entities, exceptions and services of the SD card / night-vision feature that must be translated.
_SD_ENTITIES = {
    "button": ["format_sd_card", "refresh_recordings", "reboot"],
    "sensor": ["sd_total", "sd_free", "sd_used_percent", "sd_resolution", "recordings"],
    "binary_sensor": ["sd_card_present", "recording"],
    "select": ["record_mode"],
    "switch": ["record_audio", "record_loop", "sd_format_armed", "ir_schedule"],
    "time": ["ir_schedule_start", "ir_schedule_end", "record_schedule_start", "record_schedule_end"],
    "number": ["record_clip_minutes"],
}
_SD_EXCEPTIONS = [
    "sd_format_not_armed",
    "sd_format_busy",
    "sd_no_card",
    "sd_format_not_verified",
    "sd_list_failed",
    "guarded_command",
    "ir_times_equal",
    "sd_busy",
    "sd_download_busy",
    "sd_playback_timeout",
    "sd_playback_unavailable",
    "sd_playback_failed",
    "sd_playback_ffmpeg_missing",
    "sd_sessions_full",
    "sd_recording_unknown",
    "sd_download_no_data",
    "sd_download_incomplete",
    "sd_download_invalid",
    "sd_cache_full",
    "sd_download_too_large",
]


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
def test_sd_card_strings_are_complete(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    for platform, keys in _SD_ENTITIES.items():
        for key in keys:
            assert data["entity"][platform][key]["name"], f"{platform}.{key}"
    assert set(data["entity"]["select"]["record_mode"]["state"]) == {"off", "event", "schedule"}
    mode = data["entity"]["select"]["record_mode"]
    assert set(mode["state_attributes"]["help"]["state"]) == {"off", "event", "schedule"}
    for key in _SD_EXCEPTIONS:
        assert data["exceptions"][key]["message"], key
    assert "set_ir_schedule" not in data["services"] and "ir_schedule" not in data["entity"]["sensor"]
    for service, fields in {
        "list_recordings": ["config_entry_id"],
        "download_recording": ["config_entry_id", "name"],
    }.items():
        assert data["services"][service]["name"] and data["services"][service]["description"]
        assert all(data["services"][service]["fields"][f]["description"] for f in fields)


@pytest.mark.parametrize(
    ("path", "notice"),
    [("en.json", "not verified on hardware"), ("de.json", "nicht auf Hardware verifiziert")],
)
def test_unverified_writes_say_so(path: str, notice: str) -> None:
    data = json.loads((_DIR / "translations" / path).read_text(encoding="utf-8"))
    writes = (
        ("select", "record_mode"),
        ("switch", "record_audio"),
        ("switch", "record_loop"),
        ("number", "record_clip_minutes"),
        ("switch", "ir_schedule"),
        ("time", "ir_schedule_start"),
        ("time", "ir_schedule_end"),
        ("time", "record_schedule_start"),
        ("time", "record_schedule_end"),
    )
    for platform, key in writes:
        assert notice in data["entity"][platform][key]["state_attributes"]["verification"]["state"]["unverified"]
