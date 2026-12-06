"""Password change: payload, allow-list, validation, client behaviour and secret hygiene.

Only made-up passwords are used (``secret``, ``n3w-Passw0rd``).
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from custom_components.iwfcam.protocol import (
    AuthError,
    IWFCamClient,
    PasswordTooLongError,
    SettingNotAcknowledged,
    build_setting_command,
    is_credential_command,
    validate_new_password,
)
from custom_components.iwfcam.protocol.control import ControlRecord, parse_control
from custom_components.iwfcam.protocol.packet import RECORD_CONTROL
from custom_components.iwfcam.protocol.settings import (
    SettingCommand,
    change_password_command,
    change_password_payload,
    is_allowed_setting,
    is_toggle_command,
)

from .fakecam import FakeCam

OLD, NEW = "secret", "n3w-Passw0rd"


def _payload(old: bytes, new: bytes, tail: bytes = bytes(4)) -> bytes:
    """Hand-built 68 byte payload (independent of change_password_payload)."""
    return old.ljust(32, b"\0") + new.ljust(32, b"\0") + tail


@pytest.fixture
async def cam():
    fake = FakeCam()
    await fake.start()
    yield fake
    await fake.stop()


def _client(fake: FakeCam, password: str | None = OLD, **kw) -> IWFCamClient:
    return IWFCamClient("127.0.0.1", password, search_port=fake.search_port, broadcast="127.0.0.1", **kw)


# ------------------------------------------------------------------ payload


def test_payload_layout() -> None:
    payload = change_password_payload(OLD, NEW)
    assert len(payload) == 68
    assert payload[0x00:0x20] == b"secret" + bytes(26)
    assert payload[0x20:0x40] == b"n3w-Passw0rd" + bytes(20)
    assert payload[0x40:] == bytes(4)


def test_payload_empty_old_and_longest_new() -> None:
    assert change_password_payload("", "a" * 15) == _payload(b"", b"a" * 15)


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (OLD, "", ValueError),
        (OLD, "a" * 16, PasswordTooLongError),
        ("b" * 16, NEW, PasswordTooLongError),
        (OLD, "tab\there", ValueError),
        (OLD, "umlautä", ValueError),
    ],
)
def test_payload_refuses_bad_input_without_leaking(old: str, new: str, error: type[Exception]) -> None:
    with pytest.raises(error) as info:
        change_password_payload(old, new)
    assert new not in str(info.value) or new == ""
    assert old not in str(info.value)


# ---------------------------------------------------------------- allow-list


def test_allow_list_accepts_exactly_the_valid_shape() -> None:
    good = _payload(b"secret", b"n3w")
    assert is_allowed_setting(0x12, 1, good)
    assert is_allowed_setting(0x12, 1, _payload(b"", b"x"))  # empty old password
    assert is_allowed_setting(0x12, 1, _payload(b"o" * 15, b"n" * 15))
    assert build_setting_command(3, 0x12, 1, good)  # builds a record
    assert not is_toggle_command(0x12, 1)


@pytest.mark.parametrize(
    ("cls", "sub", "payload"),
    [
        (0x12, 1, _payload(b"a", b"b")[:67]),  # too short
        (0x12, 1, _payload(b"a", b"b") + b"\0"),  # too long
        (0x12, 0, _payload(b"a", b"b")),  # other sub commands
        (0x12, 2, _payload(b"a", b"b")),
        (0x12, 1, b""),
        (0x12, 1, _payload(b"a", b"b", b"\0\0\0\1")),  # garbage tail
        (0x12, 1, _payload(b"a", b"")),  # empty new password
        (0x12, 1, _payload(b"a", b"x" * 16)),  # 16 characters
        (0x12, 1, _payload(b"y" * 16, b"b")),
        (0x12, 1, _payload(b"a", b"b" * 32)),  # unterminated field
        (0x12, 1, _payload(b"a", b"b\x01c")),  # control character
        (0x12, 1, _payload(b"a", b"b\xc3\xa4")),  # non-ASCII
        (0x12, 1, _payload(b"a", b"b\0c")),  # data after a NUL
        (0x12, 1, _payload(b"\0a", b"b")),  # leading NUL in the old field
        (0x19, 2, bytes(52)),  # the user-account variant stays out
        (0x0E, 3, bytes(68)),
        (0x22, 5, _payload(b"a", b"b")),  # request sleep stays blocked
    ],
)
def test_allow_list_rejects_everything_else(cls: int, sub: int, payload: bytes) -> None:
    assert not is_allowed_setting(cls, sub, payload)
    with pytest.raises(ValueError) as info:
        build_setting_command(1, cls, sub, payload)
    assert "b" * 3 not in str(info.value)  # generic text, no payload


def test_credential_class() -> None:
    assert is_credential_command(0x12, 0) and is_credential_command(0x12, 1)
    assert not is_credential_command(0x13, 1)


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("new", "current", "key"),
    [
        ("", OLD, "password_empty"),
        ("a" * 16, OLD, "password_too_long"),
        ("a\tb", OLD, "password_not_ascii"),
        ("hällo", OLD, "password_not_ascii"),
        (" lead", OLD, "password_not_ascii"),
        ("trail ", OLD, "password_not_ascii"),
        (OLD, OLD, "password_unchanged"),
        (NEW, OLD, None),
        ("a" * 15, None, None),
        ("in ner", OLD, None),  # inner spaces are fine
    ],
)
def test_validate_new_password(new: str, current: str | None, key: str | None) -> None:
    assert validate_new_password(new, current) == key


# -------------------------------------------------------------- secret hygiene


def test_repr_hides_the_payload() -> None:
    command = change_password_command(OLD, NEW)
    assert OLD not in repr(command) and NEW not in repr(command)
    assert "payload" not in repr(command)
    assert command.payload and SettingCommand(0x13, 3).payload == b""


# -------------------------------------------------------------------- client


async def test_change_sends_two_identical_records_and_switches_the_camera(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_get_frame(timeout=3)  # a running stream session
    frames = client.stats.video_frames
    await client.async_change_password(NEW)
    await asyncio.sleep(0.1)  # the duplicate may still be in flight when the first ack returns

    changes = [r for r in cam.received if r[:2] == (0x12, 1)]
    assert len(changes) == 2 and changes[0] == changes[1]  # sent twice, identical
    assert changes[0][2] == change_password_payload(OLD, NEW)
    assert cam.password == NEW and cam.password_changes == [(OLD, NEW)]
    # The change did not touch the client itself.
    assert client.accepted_password == OLD

    await asyncio.sleep(0.3)
    assert client.connected and client.stats.video_frames > frames  # the stream survived
    await client.async_close()

    with pytest.raises(AuthError):  # the old password is rejected at once
        await _client(cam, OLD).async_sync_time()
    fresh = _client(cam, NEW)
    await fresh.async_sync_time()
    assert fresh.accepted_password == NEW
    await fresh.async_close()


async def test_set_password_switches_in_place(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_change_password(NEW)
    client.set_password(NEW)
    await client.async_close()
    await client.async_sync_time()  # reconnect uses the new password
    assert client.accepted_password == NEW
    client.set_password(None)
    assert client.accepted_password is None
    await client.async_close()


async def test_wrong_old_password_changes_nothing(cam: FakeCam) -> None:
    client = _client(cam)
    await client.async_sync_time()
    client.accepted_password = "stale"  # the client believes in another current password
    await client.async_change_password(NEW)  # camera acks but does not apply
    await asyncio.sleep(0.1)
    assert cam.password == OLD and cam.rejected_password_changes == 2
    await client.async_close()


async def test_missing_ack_raises(cam: FakeCam) -> None:
    cam.cfg.no_password_ack = True
    client = _client(cam)
    with pytest.raises(SettingNotAcknowledged):
        await client.async_change_password(NEW)
    assert cam.password == NEW  # applied nevertheless: the caller must resolve this
    await client.async_close()


async def test_invalid_new_password_sends_nothing(cam: FakeCam) -> None:
    client = _client(cam)
    for bad in ("", "x" * 16, OLD):
        with pytest.raises(ValueError):
            await client.async_change_password(bad)
    assert cam.received == []
    await client.async_close()


async def test_raw_send_refuses_credential_commands(cam: FakeCam) -> None:
    client = _client(cam)
    with pytest.raises(ValueError):
        await client.async_send_raw(0x12, 1, change_password_payload(OLD, NEW))
    with pytest.raises(ValueError):
        await client.async_send_setting(0x12, 0)
    assert cam.received == [] and cam.logins == 0
    await client.async_close()


async def test_passwords_never_appear_in_logs_or_control_log(
    cam: FakeCam, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.iwfcam")
    client = _client(cam)
    await client.async_change_password(NEW)
    fresh = _client(cam, NEW)
    await fresh.async_sync_time()
    await fresh.async_close()
    await client.async_close()

    secrets = [OLD, NEW]
    secrets += [s.encode().hex() for s in secrets] + [repr(s.encode()) for s in secrets]
    log_text = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    for secret in secrets:
        assert secret not in log_text
    assert caplog.records  # the debug log was really captured

    sent = [e for e in client.control_log if e.direction == "tx" and e.record.cls == 0x12]
    assert len(sent) == 1
    assert (sent[0].length, sent[0].record.payload, sent[0].record.raw) == (68, b"", b"")
    dump = repr(list(client.control_log))
    for secret in secrets:
        assert secret not in dump


def test_control_record_of_the_command_is_well_formed() -> None:
    raw = build_setting_command(5, *(lambda c: (c.cls, c.sub, c.payload))(change_password_command(OLD, NEW)))
    rec: ControlRecord = parse_control(RECORD_CONTROL, raw)
    assert (rec.session, rec.cls, rec.sub, len(rec.payload)) == (5, 0x12, 1, 68)
