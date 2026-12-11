"""Home Assistant tests of the SD card / night-vision entities, services and the format safety model."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.iwfcam.const import DOMAIN, FORMAT_ARM_SECONDS
from custom_components.iwfcam.diagnostics import async_get_config_entry_diagnostics
from custom_components.iwfcam.protocol import client as client_mod
from custom_components.iwfcam.protocol.sdcard import encode_ir_window, encode_rec_window

from .fakecam import SAMPLE_FILES, FakeCam, FakeCamConfig
from .test_integration import _entry, _patched, _setup

UID = "BH1-FAKE-0001"
SAMPLE_IR = (0x001FFFFF, 0, 0xFFFFE000)  # ON 19:15 -> OFF 05:15


# Raw commands that must be refused: every class 0x0f sub except the reads 0 and 2, and 0x13 / 2.
REFUSED_RAW = [(0x0F, sub) for sub in (1, 3, 4, 5, 6, 7, 8, 9)] + [(0x13, 2)]


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short waits so the negative tests do not take seconds."""
    monkeypatch.setattr(client_mod, "ACK_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "RESEND_AFTER", 0.3)
    monkeypatch.setattr(client_mod, "SD_READ_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "SD_VERIFY_WAIT", 0.4)
    monkeypatch.setattr(client_mod, "SD_SETTLE", 0.05)
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)
    monkeypatch.setattr(client_mod, "FORMAT_POLL_INTERVAL", 0.1)
    monkeypatch.setattr(client_mod, "FORMAT_POLL_TIMEOUT", 3.0)


@asynccontextmanager
async def _camera(hass: HomeAssistant, **cfg) -> AsyncIterator[tuple[FakeCam, MockConfigEntry]]:
    """A set up config entry against a fake camera with SD support (``sd_enabled=False`` to switch it off)."""
    cfg.setdefault("sd_enabled", True)
    fake = FakeCam(FakeCamConfig(push_period=0.1, **cfg))
    await fake.start()
    entry = _entry()
    try:
        with _patched({UID: fake}):
            await _setup(hass, entry)
            yield fake, entry
            await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


def _eid(hass: HomeAssistant, domain: str, key: str) -> str:
    """Entity id of an entity of the test camera, found by its unique id."""
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UID}_{key}")
    assert entity_id is not None, f"{domain} {key} does not exist"
    return entity_id


def _state(hass: HomeAssistant, domain: str, key: str):
    return hass.states.get(_eid(hass, domain, key))


async def _call(hass: HomeAssistant, domain: str, service: str, key: str, **data) -> None:
    await hass.services.async_call(domain, service, {"entity_id": _eid(hass, domain, key), **data}, blocking=True)
    await hass.async_block_till_done()


# --------------------------------------------------------------------------- states


async def test_sd_entities_with_a_card(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_recording=True, ir_mode=2, ir_words=SAMPLE_IR) as (fake, _entry_):
        total = _state(hass, "sensor", "sd_total")
        assert (total.state, total.attributes["unit_of_measurement"]) == ("30434", "MiB")
        assert total.attributes["device_class"] == "data_size"
        assert _state(hass, "sensor", "sd_free").state == "29315"
        assert _state(hass, "sensor", "sd_used_percent").state == "3.7"
        assert _state(hass, "sensor", "sd_resolution").state == "640x480"
        assert _state(hass, "binary_sensor", "sd_card_present").state == "on"
        assert _state(hass, "binary_sensor", "recording").state == "on"
        assert _state(hass, "select", "record_mode").state == "schedule"
        assert _state(hass, "switch", "record_audio").state == "on"
        assert _state(hass, "switch", "record_loop").state == "on"
        assert _state(hass, "number", "record_clip_minutes").state == "3"
        assert _state(hass, "switch", "sd_format_armed").state == "off"  # off by default

        recordings = _state(hass, "sensor", "recordings")
        assert recordings.state == "6"
        newest = recordings.attributes["recordings"][0]
        assert newest == {
            "name": "2026-12-09_08-35-15.avi",
            "start": "2026-12-09T08:35:19",  # camera local wall clock, naive ISO, not converted
            "end": "2026-12-09T08:38:19",
            "duration_s": 180,
            "size_bytes": 45220 * 1024,  # the list gives KiB
        }
        assert recordings.attributes["oldest_start"] == "2026-12-09T08:20:14"
        assert recordings.attributes["total_size_bytes"] == sum(f[3] for f in SAMPLE_FILES) * 1024
        assert recordings.attributes["truncated"] is False

        assert not fake.forbidden


async def test_write_entities_are_marked_unverified(hass: HomeAssistant) -> None:
    async with _camera(hass):
        for domain, key in (
            ("select", "record_mode"),
            ("switch", "record_audio"),
            ("switch", "record_loop"),
            ("number", "record_clip_minutes"),
        ):
            assert _state(hass, domain, key).attributes["verification"] == "unverified"


async def test_no_card(hass: HomeAssistant) -> None:
    async with _camera(hass, no_card=True):
        assert _state(hass, "sensor", "sd_total").state == "unavailable"  # unavailable, not 0
        assert _state(hass, "sensor", "sd_free").state == "unavailable"
        assert _state(hass, "sensor", "sd_used_percent").state == "unavailable"
        assert _state(hass, "binary_sensor", "sd_card_present").state == "off"
        assert _state(hass, "sensor", "recordings").state == "0"
        assert _state(hass, "sensor", "sd_resolution").state == "640x480"


async def test_camera_without_sd_support(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_enabled=False) as (fake, _entry_):
        assert _state(hass, "sensor", "sd_total").state == "unavailable"
        assert _state(hass, "binary_sensor", "sd_card_present").state == "unavailable"
        assert _state(hass, "sensor", "recordings").state == "unavailable"
        assert _state(hass, "sensor", "battery").state == "100"  # the rest of the poll is unaffected
        assert _state(hass, "switch", "ir_schedule").state == "off"
        assert not [c for c in fake.sd_commands if c[1] == 2]  # the list was never requested


async def test_recordings_attribute_is_capped_and_the_service_returns_all(hass: HomeAssistant) -> None:
    files = [
        (f"2026-12-09_08-{i:02d}-00.avi", 1796800000 + 200 * i, 1796800000 + 200 * i + 180, 1000 + i)
        for i in range(25)
    ]
    async with _camera(hass, sd_files=files) as (_fake, entry):
        recordings = _state(hass, "sensor", "recordings")
        assert recordings.state == "25"
        assert len(recordings.attributes["recordings"]) == 20 and recordings.attributes["truncated"] is True
        assert recordings.attributes["recordings"][0]["name"] == files[-1][0]  # newest first
        response = await hass.services.async_call(
            DOMAIN, "list_recordings", {"config_entry_id": entry.entry_id}, blocking=True, return_response=True
        )
        assert response["count"] == 25 and len(response["recordings"]) == 25
        assert response["recordings"][-1]["start"] == "2026-12-09T07:06:40"
        assert response["total_size_bytes"] == sum(f[3] for f in files) * 1024


async def test_refresh_button_rereads_the_list(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        fake.sd_files = fake.sd_files[:2]
        await _call(hass, "button", "press", "refresh_recordings")
        assert _state(hass, "sensor", "recordings").state == "2"


# --------------------------------------------------------------------- writes


async def test_write_entities_change_the_camera(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "select", "select_option", "record_mode", option="event")
        assert fake.sd_mode == 1 and _state(hass, "select", "record_mode").state == "event"
        await _call(hass, "switch", "turn_off", "record_audio")
        assert fake.sd_voice is False and _state(hass, "switch", "record_audio").state == "off"
        await _call(hass, "switch", "turn_off", "record_loop")
        assert fake.sd_loop is False
        await _call(hass, "number", "set_value", "record_clip_minutes", value=12)
        assert fake.sd_clip == 12 and _state(hass, "number", "record_clip_minutes").state == "12"
        assert fake.sd_schedule == (0xFFFFFFFF,) * 21  # untouched by every write
        assert fake.sd_mode == 1 and fake.sd_voice is False  # read-modify-write kept earlier changes


async def test_write_is_not_confirmed_when_the_camera_reverts(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_revert=True) as (fake, _entry_):
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, "switch", "turn_off", "record_audio")
        assert err.value.translation_key == "setting_not_confirmed"
        assert _state(hass, "switch", "record_audio").state == "on"
        assert fake.sd_voice is True


async def test_clip_length_out_of_range_is_refused_by_home_assistant(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        with pytest.raises(ServiceValidationError):
            await _call(hass, "number", "set_value", "record_clip_minutes", value=31)
        assert [c for c in fake.sd_commands if c[1] == 1] == []


# ------------------------------------------------------------ night-vision schedule


def _t(hass: HomeAssistant, key: str) -> str:
    return _state(hass, "time", key).state


async def _set_time(hass: HomeAssistant, key: str, value: str) -> None:
    await _call(hass, "time", "set_value", key, time=value)


async def test_ir_schedule_entities_show_the_camera_schedule(hass: HomeAssistant) -> None:
    async with _camera(hass, ir_mode=2, ir_words=SAMPLE_IR):
        assert _state(hass, "switch", "ir_schedule").state == "on"
        assert _t(hass, "ir_schedule_start") == "19:15:00" and _t(hass, "ir_schedule_end") == "05:15:00"
        for domain, key in (("switch", "ir_schedule"), ("time", "ir_schedule_start"), ("time", "ir_schedule_end")):
            assert _state(hass, domain, key).attributes["verification"] == "unverified"


async def test_setting_a_time_rewrites_the_mask_and_keeps_the_mode(hass: HomeAssistant) -> None:
    async with _camera(hass, ir_mode=2, ir_words=SAMPLE_IR) as (fake, _entry_):
        # 22:07 is rounded to the 15 minute grid: 22:00; the end stays 05:15.
        await _set_time(hass, "ir_schedule_start", "22:07:00")
        assert _t(hass, "ir_schedule_start") == "22:00:00" and _t(hass, "ir_schedule_end") == "05:15:00"
        assert fake.ir_mode == 2
        await _set_time(hass, "ir_schedule_end", "06:30:00")
        assert (_t(hass, "ir_schedule_start"), _t(hass, "ir_schedule_end")) == ("22:00:00", "06:30:00")
        assert fake.ir_words == encode_ir_window(22 * 60, 6 * 60 + 30)


async def test_switch_keeps_the_window_and_times_survive_mode_off(hass: HomeAssistant) -> None:
    async with _camera(hass, ir_mode=2, ir_words=SAMPLE_IR) as (fake, _entry_):
        await _call(hass, "switch", "turn_off", "ir_schedule")
        assert fake.ir_mode == 0 and fake.ir_words == SAMPLE_IR  # only the mode changed
        assert _state(hass, "switch", "ir_schedule").state == "off"
        assert _t(hass, "ir_schedule_start") == "19:15:00"
        await _set_time(hass, "ir_schedule_end", "04:00:00")  # setting a time keeps the mode (off)
        assert fake.ir_mode == 0
        await _call(hass, "switch", "turn_on", "ir_schedule")
        assert fake.ir_mode == 2 and fake.ir_words == encode_ir_window(19 * 60 + 15, 4 * 60)


async def test_switch_on_without_a_window_writes_the_default(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):  # mode 0, empty mask
        assert _state(hass, "switch", "ir_schedule").state == "off"
        assert _t(hass, "ir_schedule_start") == "unknown"  # no window: not a made-up time
        await _call(hass, "switch", "turn_on", "ir_schedule")
        assert fake.ir_mode == 2 and fake.ir_words == SAMPLE_IR
        assert _t(hass, "ir_schedule_end") == "05:15:00"


async def test_time_entities_remember_the_last_window(hass: HomeAssistant, ) -> None:
    async with _camera(hass, ir_mode=2, ir_words=SAMPLE_IR) as (fake, entry):
        fake.ir_words = (0, 0, 0)  # the camera clears the mask behind our back
        await entry.runtime_data.status_coordinator.async_refresh()
        await hass.async_block_till_done()
        assert _t(hass, "ir_schedule_start") == "19:15:00"  # the last window seen
        assert _t(hass, "ir_schedule_end") == "05:15:00"


async def test_equal_times_after_rounding_are_refused(hass: HomeAssistant) -> None:
    async with _camera(hass, ir_mode=2, ir_words=SAMPLE_IR) as (fake, _entry_):
        with pytest.raises(ServiceValidationError) as err:
            await _set_time(hass, "ir_schedule_end", "19:20:00")  # rounds to 19:15 = the start
        assert err.value.translation_key == "ir_times_equal"
        assert [c for c in fake.sd_commands if (c[0], c[1]) == (0x13, 2)] == []


async def test_ir_writes_not_confirmed_when_the_camera_reverts(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_revert=True, ir_mode=2, ir_words=SAMPLE_IR):
        with pytest.raises(HomeAssistantError) as err:
            await _set_time(hass, "ir_schedule_start", "20:00:00")
        assert err.value.translation_key == "setting_not_confirmed"
        with pytest.raises(HomeAssistantError):
            await _call(hass, "switch", "turn_off", "ir_schedule")
        assert _state(hass, "switch", "ir_schedule").state == "on"


# ------------------------------------------------------------------------ format


async def test_format_button_refused_unless_armed(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, "button", "press", "format_sd_card")
        assert err.value.translation_key == "sd_format_not_armed"
        assert fake.format_count == 0 and [c for c in fake.sd_commands if c[1] == 4] == []


async def test_format_one_shot_after_arming(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "switch", "turn_on", "sd_format_armed")
        assert _state(hass, "switch", "sd_format_armed").state == "on"
        await _call(hass, "button", "press", "format_sd_card")
        assert fake.format_count == 2 and fake.sd_files == []
        assert _state(hass, "switch", "sd_format_armed").state == "off"  # one confirmation per format
        assert _state(hass, "sensor", "sd_free").state == "30434"
        assert _state(hass, "sensor", "recordings").state == "0"
        with pytest.raises(HomeAssistantError):  # a second press needs a new arming
            await _call(hass, "button", "press", "format_sd_card")
        assert fake.format_count == 2


async def test_format_without_card_is_refused_and_disarms(hass: HomeAssistant) -> None:
    async with _camera(hass, no_card=True) as (fake, _entry_):
        await _call(hass, "switch", "turn_on", "sd_format_armed")
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, "button", "press", "format_sd_card")
        assert err.value.translation_key == "sd_no_card"
        assert fake.format_count == 0
        assert _state(hass, "switch", "sd_format_armed").state == "off"


async def test_format_busy_is_refused_and_disarms(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        guard = entry.runtime_data.recordings.format_guard
        await _call(hass, "switch", "turn_on", "sd_format_armed")
        async with guard.lock:  # another format is running
            with pytest.raises(HomeAssistantError) as err:
                await _call(hass, "button", "press", "format_sd_card")
        assert err.value.translation_key == "sd_format_busy"
        assert fake.format_count == 0 and not guard.armed


async def test_failed_format_still_disarms(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_format_delay=60) as (fake, _entry_):
        await _call(hass, "switch", "turn_on", "sd_format_armed")
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, "button", "press", "format_sd_card")
        assert err.value.translation_key == "sd_format_not_verified"
        assert fake.format_count == 2 and _state(hass, "switch", "sd_format_armed").state == "off"


async def test_arming_expires_after_60_seconds(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "switch", "turn_on", "sd_format_armed")
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=FORMAT_ARM_SECONDS - 5))
        await hass.async_block_till_done()
        assert _state(hass, "switch", "sd_format_armed").state == "on"
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=FORMAT_ARM_SECONDS + 5))
        await hass.async_block_till_done()
        assert _state(hass, "switch", "sd_format_armed").state == "off"
        with pytest.raises(HomeAssistantError):
            await _call(hass, "button", "press", "format_sd_card")
        assert fake.format_count == 0


async def test_there_is_no_format_service(hass: HomeAssistant) -> None:
    async with _camera(hass):
        assert set(hass.services.async_services_for_domain(DOMAIN)) == {
            "send_raw_command",
            "list_recordings",
            "download_recording",
        }


# --------------------------------------------------------------------- raw guard


@pytest.mark.parametrize("cls_sub", REFUSED_RAW)
async def test_raw_service_refuses_guarded_commands(hass: HomeAssistant, cls_sub: tuple[int, int]) -> None:
    async with _camera(hass) as (fake, entry):
        logins, sent = fake.logins, list(fake.sd_commands)
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "send_raw_command",
                {"config_entry_id": entry.entry_id, "command_class": cls_sub[0], "sub_command": cls_sub[1]},
                blocking=True,
            )
        assert err.value.translation_key == "guarded_command"
        assert fake.logins == logins and fake.sd_commands == sent  # the camera saw nothing


async def test_raw_service_still_reads_the_card(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        response = await hass.services.async_call(
            DOMAIN,
            "send_raw_command",
            {"config_entry_id": entry.entry_id, "command_class": 0x0F, "sub_command": 0, "wait": 0.3},
            blocking=True,
            return_response=True,
        )
        assert any(len(bytes.fromhex(r["payload_hex"].replace(" ", ""))) == 120 for r in response["records"])


# ------------------------------------------------------------------- diagnostics


async def test_diagnostics_hold_numbers_but_no_file_names(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        data = await async_get_config_entry_diagnostics(hass, entry)
        assert data["status"]["sd_total_mib"] == 30434 and data["status"]["rec_clip_minutes"] == 3
        assert data["recordings"]["count"] == 6
        assert "2026-12-09_08" not in repr(data["status"]) + repr(data["recordings"])
        assert not [e for e in data["control_log"] if e["class"] == "0xf" and e["sub"] == "0x2" and e["payload_hex"]]


async def test_lost_list_leaves_the_recordings_sensor_unavailable_and_setup_is_not_held_up(hass: HomeAssistant) -> None:
    fake = FakeCam(FakeCamConfig(push_period=0.1, sd_enabled=True, sd_list_no_data=True))
    await fake.start()
    entry = _entry()
    try:
        with _patched({UID: fake}):
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            # The first list read runs in the background: the entry is loaded before it ended.
            assert entry.state is ConfigEntryState.LOADED
            await hass.async_block_till_done()
            assert _state(hass, "sensor", "recordings").state == "unavailable"  # not "0"
            assert _state(hass, "sensor", "sd_total").state == "30434"
            await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_recordings_sensor_shows_every_announced_entry(hass: HomeAssistant) -> None:
    files = [
        (f"2026-12-09_08-{i:02d}-{i:02d}.avi", 1796804414 + 181 * i, 1796804414 + 181 * i + 180, 1000 + i)
        for i in range(21)
    ]
    async with _camera(hass, sd_files=files):
        recordings = _state(hass, "sensor", "recordings")
        assert recordings.state == "21"  # the announced count, not the first pack
        assert len(recordings.attributes["recordings"]) == 20 and recordings.attributes["truncated"] is True


# ------------------------------------------------------- recording mode and schedule


def _rec_times(hass: HomeAssistant) -> tuple[str, str]:
    return _state(hass, "time", "record_schedule_start").state, _state(hass, "time", "record_schedule_end").state


async def test_record_mode_has_clear_labels_and_help(hass: HomeAssistant) -> None:
    async with _camera(hass):
        mode = _state(hass, "select", "record_mode")
        assert mode.attributes["options"] == ["off", "event", "schedule"] and mode.state == "schedule"
        assert mode.attributes["help"] == "schedule" and mode.attributes["verification"] == "unverified"
        await _call(hass, "select", "select_option", "record_mode", option="event")
        assert _state(hass, "select", "record_mode").attributes["help"] == "event"


async def test_record_schedule_all_on_is_continuous_recording(hass: HomeAssistant) -> None:
    async with _camera(hass):  # the camera's default: every slot of every day set
        assert _rec_times(hass) == ("00:00:00", "00:00:00")
        for key in ("record_schedule_start", "record_schedule_end"):
            assert _state(hass, "time", key).attributes["verification"] == "unverified"


async def test_setting_the_record_window_writes_all_seven_days(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "time", "set_value", "record_schedule_start", time="19:07:00")  # rounds to 19:00
        assert _rec_times(hass) == ("19:00:00", "00:00:00")  # the end stayed at midnight: 19:00 to 24:00
        await _call(hass, "time", "set_value", "record_schedule_end", time="07:00:00")
        assert _rec_times(hass) == ("19:00:00", "07:00:00")
        day = encode_rec_window(19 * 60, 7 * 60)
        assert fake.sd_schedule == day * 7
        assert (fake.sd_mode, fake.sd_clip, fake.sd_voice, fake.sd_loop) == (2, 3, True, True)
        # Back to continuous recording: 00:00 - 00:00.
        await _call(hass, "time", "set_value", "record_schedule_start", time="00:00:00")
        await _call(hass, "time", "set_value", "record_schedule_end", time="00:00:00")
        assert fake.sd_schedule == (0xFFFFFFFF,) * 21 and _rec_times(hass) == ("00:00:00", "00:00:00")


async def test_record_window_with_differing_days_keeps_the_last_times(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        await _call(hass, "time", "set_value", "record_schedule_start", time="08:00:00")
        await _call(hass, "time", "set_value", "record_schedule_end", time="17:00:00")
        fake.sd_schedule = fake.sd_schedule[:18] + (0, 0, 0)  # the last day was changed in the app
        await entry.runtime_data.status_coordinator.async_refresh()
        await hass.async_block_till_done()
        assert _rec_times(hass) == ("08:00:00", "17:00:00")  # the last window seen, not made up


async def test_record_window_equal_times_and_revert(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "time", "set_value", "record_schedule_start", time="08:00:00")
        before = [c for c in fake.sd_commands if c[1] == 1]
        with pytest.raises(ServiceValidationError):
            await _call(hass, "time", "set_value", "record_schedule_end", time="08:05:00")  # rounds to 08:00
        assert [c for c in fake.sd_commands if c[1] == 1] == before  # nothing was sent
    async with _camera(hass, sd_revert=True):
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, "time", "set_value", "record_schedule_start", time="08:00:00")
        assert err.value.translation_key == "setting_not_confirmed"


# ---------------------------------------------------------------------- reboot


async def test_reboot_button_sends_class_0x50_twice(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, _entry_):
        await _call(hass, "button", "press", "reboot")
        assert fake.reboots == 2
        assert _state(hass, "button", "reboot").attributes["device_class"] == "restart"


async def test_the_raw_service_refuses_the_reboot_class(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        for sub in (0, 1):
            with pytest.raises(ServiceValidationError) as err:
                await hass.services.async_call(
                    DOMAIN,
                    "send_raw_command",
                    {"config_entry_id": entry.entry_id, "command_class": 0x50, "sub_command": sub},
                    blocking=True,
                )
            assert err.value.translation_key == "guarded_command"
        assert fake.reboots == 0
