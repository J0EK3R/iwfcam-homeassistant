"""Config flow of the iWFCam integration.

* user: IP address or host name (empty = search the network by broadcast) and password
  (empty = try the factory default 8888 and the empty password).
* pick: choose one camera when the broadcast found several.
* reauth: new password after the camera rejected the stored one.
* options: optional RTSP stream source (go2rtc), the session idle timeout and the
  access-controlled stream for an external go2rtc (with a step that shows the source line).

The connection test logs in once and sets the camera clock, then closes the
session again (stream off), so no session slot stays occupied.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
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
    CONF_IDLE_TIMEOUT,
    CONF_STREAM_SOURCE,
    CONF_UID,
    DEFAULT_BUILTIN_STREAM,
    DEFAULT_EXTERNAL_ENABLED,
    DEFAULT_EXTERNAL_LISTEN,
    DEFAULT_EXTERNAL_PORT,
    DEFAULT_IDLE_TIMEOUT,
    DOMAIN,
    MAX_EXTERNAL_PORT,
    MAX_IDLE_TIMEOUT,
    MIN_EXTERNAL_PORT,
    MIN_IDLE_TIMEOUT,
)
from .coordinator import IWFCamConfigEntry
from .protocol import (
    AuthError,
    CameraInfo,
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    PasswordTooLongError,
    SessionsFullError,
    async_search,
)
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
    """Options: built-in stream, stream source override, idle timeout and the external go2rtc stream.

    The external stream form is validated; when it is enabled a second step
    shows the ready-to-paste go2rtc source line before the options are saved.
    """

    def __init__(self) -> None:
        self._pending: dict[str, Any] = {}  # validated options waiting for the confirmation step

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

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The options form; validates the external stream fields."""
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
            step_id="init",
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
