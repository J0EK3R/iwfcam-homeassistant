"""Config flow of the iWFCam integration.

* user: IP address or host name (empty = search the network by broadcast) and password
  (empty = try the factory default 8888 and the empty password).
* pick: choose one camera when the broadcast found several.
* reauth: new password after the camera rejected the stored one.
* options: optional RTSP stream source (go2rtc) and the session idle timeout.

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
    CONF_BUILTIN_STREAM,
    CONF_IDLE_TIMEOUT,
    CONF_STREAM_SOURCE,
    CONF_UID,
    DEFAULT_BUILTIN_STREAM,
    DEFAULT_IDLE_TIMEOUT,
    DOMAIN,
    MAX_IDLE_TIMEOUT,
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
    """Options: built-in stream, stream source override and idle timeout."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            user_input[CONF_STREAM_SOURCE] = (user_input.get(CONF_STREAM_SOURCE) or "").strip()
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BUILTIN_STREAM,
                        default=options.get(CONF_BUILTIN_STREAM, DEFAULT_BUILTIN_STREAM),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_STREAM_SOURCE,
                        description={"suggested_value": options.get(CONF_STREAM_SOURCE, "")},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                    vol.Required(
                        CONF_IDLE_TIMEOUT,
                        default=options.get(CONF_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_IDLE_TIMEOUT,
                            max=MAX_IDLE_TIMEOUT,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )
