"""Config flow of the iWFCam integration.

* user: IP address or host name (empty = search the network by broadcast) and password
  (empty = try the factory default 8888 and the empty password).
* pick: choose one camera when the broadcast found several.
* reauth: new password after the camera rejected the stored one.
* options: a menu with the stream settings (built-in stream, RTSP stream source, session idle
  timeout, the access-controlled stream for an external go2rtc with a step that shows the source
  line) and "change camera password". The password is deliberately changed in this flow and not
  by a service: form data is neither an event nor traced nor logged by HA.

The connection test logs in once and sets the camera clock, then closes the
session again (stream off), so no session slot stays occupied.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    AUTH_MODES,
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
    CONF_FIRMWARE_FILE,
    CONF_FIRMWARE_UPLOAD,
    CONF_IDLE_TIMEOUT,
    CONF_PLAYBACK_MODE,
    CONF_RECORDING_CACHE_MB,
    CONF_RECORDINGS_INTERVAL,
    CONF_STREAM_SOURCE,
    CONF_UID,
    DEFAULT_BUILTIN_STREAM,
    DEFAULT_EXTERNAL_ENABLED,
    DEFAULT_EXTERNAL_LISTEN,
    DEFAULT_EXTERNAL_PORT,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_PLAYBACK_MODE,
    DEFAULT_RECORDING_CACHE_MB,
    DEFAULT_RECORDINGS_INTERVAL,
    DOMAIN,
    FIRMWARE_SOURCES,
    MAX_EXTERNAL_PORT,
    MAX_IDLE_TIMEOUT,
    MAX_RECORDING_CACHE_MB,
    MAX_RECORDINGS_INTERVAL,
    MIN_EXTERNAL_PORT,
    MIN_IDLE_TIMEOUT,
    MIN_RECORDING_CACHE_MB,
    MIN_RECORDINGS_INTERVAL,
    PLAYBACK_MODES,
    SOURCE_FILE,
    SOURCE_OFFICIAL,
    SOURCE_RESTORE,
)
from .coordinator import IWFCamConfigEntry
from .firmware import is_allowed_firmware_path, store_uploaded_image
from .protocol import (
    AuthError,
    CameraInfo,
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    PasswordTooLongError,
    SessionsFullError,
    SettingNotAcknowledged,
    async_search,
    validate_new_password,
)
from .protocol.firmware import FirmwareError
from .stream.access import (
    build_source_line,
    external_defaults,
    new_password,
    new_path_token,
    password_too_short,
    suggest_port,
    validate_external,
)
from .stream.manager import source_host

_LOGGER = logging.getLogger(__name__)

# How long the broadcast search of the config flow listens for answers.
DISCOVERY_TIMEOUT = 3.0

# Field names of the password change form.
CONF_NEW_PASSWORD = "new_password"
CONF_NEW_PASSWORD_REPEAT = "new_password_repeat"

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


async def _async_validate(host: str, password: str | None) -> tuple[CameraInfo, str]:
    """Log in once; return the camera info and the accepted password.

    Raises a mapped error key as ``ValueError(key)``.
    """
    try:
        client = IWFCamClient(host, password)
    except PasswordTooLongError as err:
        raise ValueError("password_too_long") from err
    try:
        await client.async_sync_time()  # opens a session = login test
        assert client.camera_info is not None and client.accepted_password is not None
        return client.camera_info, client.accepted_password
    except AuthError as err:
        raise ValueError("invalid_auth") from err
    except SessionsFullError as err:
        raise ValueError("sessions_full") from err
    except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
        raise ValueError("cannot_connect") from err
    finally:
        await client.async_close()


class PasswordResult(StrEnum):
    """Outcome of :func:`async_change_camera_password` (the camera was reached)."""

    CHANGED = "password_changed"  # new password active and verified by a fresh login
    NOT_APPLIED = "password_not_applied"  # camera proven unchanged, old password restored
    UNVERIFIED = "password_unverified"  # new password kept, could not be confirmed (reauth is the net)


# Errors of the form that are translation keys; anything else is shown as "unknown".
_FORM_ERRORS = frozenset(
    {
        "password_empty",
        "password_too_long",
        "password_not_ascii",
        "password_unchanged",
        "cannot_connect",
        "sessions_full",
        "invalid_auth",
    }
)

# Result of a throw-away login (see _async_probe).
_ACCEPTED, _REJECTED, _FULL, _UNREACHABLE = "accepted", "rejected", "sessions_full", "unreachable"


async def _async_probe(host: str, password: str, uid: str | None) -> str:
    """Log in with a throw-away client and say how the camera reacted.

    Returns ``accepted`` (right camera, password works), ``rejected`` (wrong
    password), ``sessions_full`` or ``unreachable`` (also: a different camera).
    """
    try:
        info, _ = await _async_validate(host, password)
    except ValueError as err:
        return {"invalid_auth": _REJECTED, "sessions_full": _FULL}.get(str(err), _UNREACHABLE)
    return _ACCEPTED if uid is None or info.uid == uid else _UNREACHABLE


def _store_password(hass: HomeAssistant, entry: IWFCamConfigEntry, password: str) -> None:
    """Switch the shared client and the config entry to ``password``, without a reload.

    Only entry.data changes; the update listener reloads on option changes only.
    The coordinators poll through the same client, so their next login uses the new
    password. A poll racing with this switch costs at most one transient failure.
    """
    entry.runtime_data.client.set_password(password)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PASSWORD: password})


async def _async_verify(entry: IWFCamConfigEntry, password: str) -> str:
    """Verify ``password`` with a fresh login; free a session slot once if the camera is full.

    The shared session is not used, so a running stream is not interrupted. Only when
    all 8 slots are taken the shared session is closed (consumers reconnect on demand).
    """
    host = entry.data[CONF_HOST]
    result = await _async_probe(host, password, entry.unique_id)
    if result == _FULL:
        await entry.runtime_data.client.async_close()
        result = await _async_probe(host, password, entry.unique_id)
    return result


async def _async_resolve_after_send(
    hass: HomeAssistant, entry: IWFCamConfigEntry, old: str, new: str
) -> PasswordResult:
    """The camera acknowledged (or may have taken) the change: store and verify ``new``.

    Stores the new password at once (the camera has already switched; persisting first
    means nothing can lose it), then verifies. A rejected new password is followed by a
    probe of the old one: accepted -> the camera never applied the change, roll back.
    """
    _store_password(hass, entry, new)
    verdict = await _async_verify(entry, new)
    if verdict == _ACCEPTED:
        return PasswordResult.CHANGED
    if verdict == _REJECTED and await _async_verify(entry, old) == _ACCEPTED:
        _store_password(hass, entry, old)
        return PasswordResult.NOT_APPLIED
    # Unknown state (camera most likely uses the new password): keep it; the next poll with
    # a wrong password starts the reauth flow, which verifies and repairs the stored value.
    return PasswordResult.UNVERIFIED


async def async_change_camera_password(
    hass: HomeAssistant, entry: IWFCamConfigEntry, new: str
) -> PasswordResult:
    """Change the password of a loaded camera and keep the integration consistent.

    Raises ``ValueError(key)`` for problems before anything was sent (``password_*``,
    ``cannot_connect``, ``sessions_full``, ``invalid_auth``): nothing is stored then.
    Passwords are never part of an exception text or a log line.
    """
    client = entry.runtime_data.client
    error = validate_new_password(new, client.accepted_password or entry.data.get(CONF_PASSWORD))
    if error is not None:
        raise ValueError(error)
    try:
        await client.async_change_password(new)
    except SettingNotAcknowledged:
        return await _async_resolve_lost_ack(hass, entry, client.accepted_password or "", new)
    except AuthError as err:
        raise ValueError("invalid_auth") from err
    except SessionsFullError as err:
        raise ValueError("sessions_full") from err
    except ValueError as err:
        raise ValueError(str(err) if str(err) in _FORM_ERRORS else "unknown") from err
    except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
        raise ValueError("cannot_connect") from err
    return await _async_resolve_after_send(hass, entry, client.accepted_password or "", new)


async def _async_resolve_lost_ack(
    hass: HomeAssistant, entry: IWFCamConfigEntry, old: str, new: str
) -> PasswordResult:
    """No acknowledgement: find out which password the camera uses before storing anything."""
    verdict = await _async_verify(entry, new)
    if verdict == _ACCEPTED:
        _store_password(hass, entry, new)  # the ack was merely lost
        return PasswordResult.CHANGED
    if verdict == _REJECTED and await _async_verify(entry, old) == _ACCEPTED:
        return PasswordResult.NOT_APPLIED  # nothing changed, nothing stored
    raise ValueError("cannot_connect")  # state not provable: keep the old password everywhere


def _entry_title(host: str, uid: str) -> str:
    """Entry title: ``iWFCam <UID>`` for an IP address, ``iWFCam <name>`` for a host name.

    The first label of a host name (``camera1`` of ``camera1.local``) tells
    several cameras apart in the UI; the camera's own name is not unique.
    """
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return f"iWFCam {host.split('.')[0]}"
    return f"iWFCam {uid}"


class IWFCamConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._found: dict[str, CameraInfo] = {}  # broadcast results by UID
        self._password: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(entry: IWFCamConfigEntry) -> IWFCamOptionsFlow:
        return IWFCamOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for address and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = (user_input.get(CONF_HOST) or "").strip()
            self._password = user_input.get(CONF_PASSWORD) or None
            if not host:
                # No address: look for cameras by broadcast.
                try:
                    cams = await async_search(None, timeout=DISCOVERY_TIMEOUT, collect_all=True)
                except (CameraNotFoundError, OSError):
                    cams = []
                configured = self._async_current_ids(include_ignore=False)
                self._found = {c.uid: c for c in cams if c.uid not in configured}
                if not self._found:
                    errors["base"] = "no_cameras"
                elif len(self._found) == 1:
                    return await self._async_create(next(iter(self._found.values())).ip)
                else:
                    return await self.async_step_pick()
            else:
                try:
                    return await self._async_create(host)
                except ValueError as err:
                    errors["base"] = str(err)
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_HOST): str,
                    vol.Optional(CONF_PASSWORD): _PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose one of several cameras found by broadcast."""
        errors: dict[str, str] = {}
        if user_input is not None:
            cam = self._found[user_input[CONF_UID]]
            try:
                return await self._async_create(cam.ip)
            except ValueError as err:
                errors["base"] = str(err)
        options = [
            SelectOptionDict(value=uid, label=f"{cam.ip} ({uid})") for uid, cam in self._found.items()
        ]
        return self.async_show_form(
            step_id="pick",
            data_schema=vol.Schema(
                {vol.Required(CONF_UID): SelectSelector(SelectSelectorConfig(options=options))}
            ),
            errors=errors,
        )

    async def _async_create(self, host: str) -> ConfigFlowResult:
        """Validate the login and create (or update) the entry."""
        info, accepted = await _async_validate(host, self._password)
        await self.async_set_unique_id(info.uid)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})
        return self.async_create_entry(
            title=_entry_title(host, info.uid),
            # The accepted password is stored, so later logins skip the guessing.
            data={CONF_HOST: host, CONF_PASSWORD: accepted, CONF_UID: info.uid},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start re-authentication after the camera rejected the password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            self._password = user_input.get(CONF_PASSWORD) or ""
            try:
                info, accepted = await _async_validate(entry.data[CONF_HOST], self._password)
            except ValueError as err:
                errors["base"] = str(err)
            else:
                await self.async_set_unique_id(info.uid)
                self._abort_if_unique_id_mismatch(reason="wrong_camera")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: accepted}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PASSWORD): _PASSWORD_SELECTOR}),
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )


class IWFCamOptionsFlow(OptionsFlow):
    """Options: a menu with the stream settings (incl. the external go2rtc stream) and the password change.

    The external stream form is validated; when it is enabled a second step
    shows the ready-to-paste go2rtc source line before the options are saved.
    """

    def __init__(self) -> None:
        self._pending: dict[str, Any] = {}  # validated options waiting for the confirmation step

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Menu: stream settings or change the camera password."""
        return self.async_show_menu(step_id="init", menu_options=["settings", "firmware", "password"])

    def _firmware_coordinator(self):
        """The firmware coordinator of the loaded entry, or None while the entry is not loaded."""
        entry = self.config_entry
        return entry.runtime_data.firmware if entry.state is ConfigEntryState.LOADED else None

    async def async_step_firmware(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Firmware menu: status, flash, download the official image, local image for the "file" source."""
        coordinator = self._firmware_coordinator()
        info = coordinator.data if coordinator else None
        stock = coordinator.stock if coordinator else None
        return self.async_show_menu(
            step_id="firmware",
            menu_options=["firmware_flash", "firmware_download", "firmware_file"],
            description_placeholders={
                "installed": (info.installed if info else None) or "-",
                "latest": (info.latest if info else None) or "-",
                "model": (info.model if info else None) or "-",
                "saved": (stock.version if stock else None) or "-",
            },
        )

    async def async_step_firmware_download(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Download the latest official image now and keep it (flashes nothing)."""
        coordinator = self._firmware_coordinator()
        if coordinator is None:
            return self.async_abort(reason="entry_not_loaded")
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            try:
                await coordinator.async_download_stock()
            except HomeAssistantError as err:
                errors["base"] = "firmware_download_failed"
                placeholders["error"] = str((err.translation_placeholders or {}).get("error", err))
            else:
                return self.async_abort(reason="firmware_downloaded")
        return self.async_show_form(
            step_id="firmware_download",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_firmware_flash(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Flash a source after an explicit confirmation; the flash runs in the background.

        Nothing is sent unless the confirmation box is ticked. The source is checked here (image saved /
        configured) so that a missing image is a form error; the image itself is verified, served and
        flashed by the background task, whose progress goes to the log. Every attempt needs its own
        confirmation. Unvalidated on real hardware: can brick the camera.
        """
        coordinator = self._firmware_coordinator()
        if coordinator is None:
            return self.async_abort(reason="entry_not_loaded")
        errors: dict[str, str] = {}
        source = SOURCE_OFFICIAL
        if user_input is not None:
            source = user_input["source"]
            if not user_input.get("confirm"):
                errors["confirm"] = "firmware_confirm_required"
            elif source == SOURCE_RESTORE and not await self.hass.async_add_executor_job(
                coordinator.restore_path().exists
            ):
                errors["source"] = "firmware_no_restore"
            elif source == SOURCE_FILE and not self._file_source_usable():
                errors["source"] = "firmware_no_file"
            else:
                try:
                    coordinator.start_flash(source)
                except HomeAssistantError:
                    errors["base"] = "firmware_busy"
                else:
                    return self.async_abort(reason="firmware_flash_started")
        return self.async_show_form(
            step_id="firmware_flash",
            data_schema=vol.Schema(
                {
                    vol.Required("source", default=source): SelectSelector(
                        SelectSelectorConfig(options=list(FIRMWARE_SOURCES), translation_key="firmware_source")
                    ),
                    vol.Required("confirm", default=False): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    def _file_source_usable(self) -> bool:
        """True when a local image path is configured and inside the allowed directories."""
        path = str(self.config_entry.options.get(CONF_FIRMWARE_FILE) or "")
        return bool(path) and is_allowed_firmware_path(self.hass, path)

    async def async_step_firmware_file(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Local firmware image for the "file" source: upload (primary) or host path (fallback).

        * Upload: the image chosen in the form is verified with the camera's own
          checks and stored below the config directory; the options then point at
          that stored copy, so the "file" source works unchanged. An image that
          fails verification is rejected with a form error and nothing is stored.
        * Path: a path on the host, accepted only inside Home Assistant's allowed
          directories; the image itself is checked when it is flashed.

        If both are given the upload wins and the path field is ignored.
        """
        errors: dict[str, str] = {}
        current = str(self.config_entry.options.get(CONF_FIRMWARE_FILE) or "")
        if user_input is not None:
            upload = user_input.get(CONF_FIRMWARE_UPLOAD)
            path = (user_input.get(CONF_FIRMWARE_FILE) or "").strip()
            if upload:
                try:
                    stored = await self.hass.async_add_executor_job(
                        store_uploaded_image, self.hass, self.config_entry.entry_id, upload
                    )
                except FirmwareError:
                    errors[CONF_FIRMWARE_UPLOAD] = "firmware_upload_invalid"
                except ValueError:
                    errors[CONF_FIRMWARE_UPLOAD] = "firmware_upload_missing"
                else:
                    return self.async_create_entry(
                        data={**self.config_entry.options, CONF_FIRMWARE_FILE: str(stored)}
                    )
            elif path and not is_allowed_firmware_path(self.hass, path):
                errors[CONF_FIRMWARE_FILE] = "firmware_path_not_allowed"
                current = path
            else:
                return self.async_create_entry(data={**self.config_entry.options, CONF_FIRMWARE_FILE: path})
        return self.async_show_form(
            step_id="firmware_file",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_FIRMWARE_UPLOAD): FileSelector(FileSelectorConfig(accept=".bin,.rbl")),
                    vol.Optional(CONF_FIRMWARE_FILE, description={"suggested_value": current}): str,
                }
            ),
            errors=errors,
        )

    async def async_step_password(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the new password twice, change it and verify it.

        The flow ends with an abort and never creates an entry: the password must not
        become part of the entry options. The only copy is entry.data[password].
        """
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            new = user_input[CONF_NEW_PASSWORD]
            if new != user_input[CONF_NEW_PASSWORD_REPEAT]:
                errors["base"] = "password_mismatch"
            else:
                try:
                    result = await async_change_camera_password(self.hass, entry, new)
                except ValueError as err:
                    errors["base"] = str(err)
                else:
                    return self.async_abort(reason=result.value)
        return self.async_show_form(
            step_id="password",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NEW_PASSWORD): _PASSWORD_SELECTOR,
                    vol.Required(CONF_NEW_PASSWORD_REPEAT): _PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
        )

    def _other_options(self) -> list[Mapping[str, Any]]:
        """Options of the other camera entries (for the port conflict check)."""
        mine = self.config_entry.entry_id
        return [e.options for e in self.hass.config_entries.async_entries(DOMAIN) if e.entry_id != mine]

    def _line(self, options: Mapping[str, Any]) -> str:
        """The go2rtc source line of the options, or a dash while the external stream is off."""
        if not options.get(CONF_EXTERNAL_ENABLED):
            return "-"
        host = source_host(self.hass, str(options.get(CONF_EXTERNAL_LISTEN, DEFAULT_EXTERNAL_LISTEN)))
        return build_source_line(options, host)

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The stream settings form; validates the external stream fields."""
        errors: dict[str, str] = {}
        current = {**external_defaults(), CONF_EXTERNAL_PORT: suggest_port(self._other_options()),
                   **self.config_entry.options}
        if user_input is not None:
            options = self._merge(user_input)
            errors = validate_external(options, self._other_options())
            if password_too_short(user_input.get(CONF_EXTERNAL_PASSWORD)):
                errors[CONF_EXTERNAL_PASSWORD] = "password_too_short"
            if not errors:
                if not options.get(CONF_EXTERNAL_ENABLED):
                    return self.async_create_entry(data=options)
                self._pending = options
                return await self.async_step_go2rtc_line()
            current = {**current, **user_input}  # keep what the user typed
        return self.async_show_form(
            step_id="settings",
            data_schema=self._schema(current),
            errors=errors,
            description_placeholders={"line": self._line(self.config_entry.options)},
        )

    async def async_step_go2rtc_line(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the source line for go2rtc; submitting saves the options."""
        if user_input is not None:
            return self.async_create_entry(data=self._pending)
        return self.async_show_form(
            step_id="go2rtc_line",
            data_schema=vol.Schema({}),
            description_placeholders={"line": self._line(self._pending)},
        )

    def _merge(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Options to store: the form values plus the generated password and path token.

        A typed password replaces the stored one; "regenerate" replaces the
        password and the token with new random values; otherwise the stored
        secrets are kept (generated on first use).
        """
        old = self.config_entry.options
        options = {k: v for k, v in user_input.items() if k not in (CONF_EXTERNAL_REGENERATE, CONF_EXTERNAL_PASSWORD)}
        options[CONF_STREAM_SOURCE] = (user_input.get(CONF_STREAM_SOURCE) or "").strip()
        if CONF_FIRMWARE_FILE in old:  # set in its own step: keep it when the stream settings are saved
            options[CONF_FIRMWARE_FILE] = old[CONF_FIRMWARE_FILE]
        options[CONF_EXTERNAL_PORT] = int(user_input.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT))
        for key in (CONF_EXTERNAL_LISTEN, CONF_EXTERNAL_ALLOWED, CONF_EXTERNAL_USERNAME):
            options[key] = str(user_input.get(key, "")).strip()
        if options[CONF_EXTERNAL_ENABLED]:
            regenerate = user_input.get(CONF_EXTERNAL_REGENERATE, False)
            options[CONF_EXTERNAL_PASSWORD] = (
                new_password() if regenerate
                else user_input.get(CONF_EXTERNAL_PASSWORD) or old.get(CONF_EXTERNAL_PASSWORD) or new_password()
            )
            options[CONF_EXTERNAL_TOKEN] = (
                new_path_token() if regenerate else old.get(CONF_EXTERNAL_TOKEN) or new_path_token()
            )
        else:  # keep earlier secrets, so switching the stream off and on does not change the URL
            for key in (CONF_EXTERNAL_PASSWORD, CONF_EXTERNAL_TOKEN):
                if old.get(key):
                    options[key] = old[key]
        return options

    @staticmethod
    def _schema(values: Mapping[str, Any]) -> vol.Schema:
        """Form schema; ``values`` are the defaults shown."""
        return vol.Schema(
            {
                vol.Required(
                    CONF_BUILTIN_STREAM, default=values.get(CONF_BUILTIN_STREAM, DEFAULT_BUILTIN_STREAM)
                ): BooleanSelector(),
                vol.Optional(
                    CONF_STREAM_SOURCE, description={"suggested_value": values.get(CONF_STREAM_SOURCE, "")}
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(
                    CONF_IDLE_TIMEOUT, default=values.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT)
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_IDLE_TIMEOUT,
                        max=MAX_IDLE_TIMEOUT,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_RECORDING_CACHE_MB, default=values.get(CONF_RECORDING_CACHE_MB, DEFAULT_RECORDING_CACHE_MB)
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_RECORDING_CACHE_MB,
                        max=MAX_RECORDING_CACHE_MB,
                        step=1,
                        unit_of_measurement="MB",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_RECORDINGS_INTERVAL,
                    default=values.get(CONF_RECORDINGS_INTERVAL, DEFAULT_RECORDINGS_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_RECORDINGS_INTERVAL,
                        max=MAX_RECORDINGS_INTERVAL,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_PLAYBACK_MODE, default=values.get(CONF_PLAYBACK_MODE, DEFAULT_PLAYBACK_MODE)
                ): SelectSelector(
                    SelectSelectorConfig(options=list(PLAYBACK_MODES), translation_key=CONF_PLAYBACK_MODE)
                ),
                vol.Required(
                    CONF_EXTERNAL_ENABLED, default=values.get(CONF_EXTERNAL_ENABLED, DEFAULT_EXTERNAL_ENABLED)
                ): BooleanSelector(),
                vol.Required(CONF_EXTERNAL_LISTEN, default=values[CONF_EXTERNAL_LISTEN]): TextSelector(),
                vol.Required(CONF_EXTERNAL_PORT, default=values[CONF_EXTERNAL_PORT]): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_EXTERNAL_PORT, max=MAX_EXTERNAL_PORT, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(CONF_EXTERNAL_ALLOWED, default=values[CONF_EXTERNAL_ALLOWED]): TextSelector(
                    TextSelectorConfig(multiline=True)
                ),
                vol.Required(CONF_EXTERNAL_AUTH, default=values[CONF_EXTERNAL_AUTH]): SelectSelector(
                    SelectSelectorConfig(options=list(AUTH_MODES), translation_key=CONF_EXTERNAL_AUTH)
                ),
                vol.Required(CONF_EXTERNAL_USERNAME, default=values[CONF_EXTERNAL_USERNAME]): TextSelector(),
                vol.Optional(CONF_EXTERNAL_PASSWORD): _PASSWORD_SELECTOR,
                vol.Required(CONF_EXTERNAL_SECRET_PATH, default=values[CONF_EXTERNAL_SECRET_PATH]): BooleanSelector(),
                vol.Required(CONF_EXTERNAL_REGENERATE, default=False): BooleanSelector(),
            }
        )
