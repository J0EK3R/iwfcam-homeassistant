"""Base entity of the iWFCam integration."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_FIRMWARE, CONF_HW_VERSION, CONF_UID, DEVICE_CONFIGURATION_URL, DOMAIN
from .coordinator import IWFCamCoordinator, IWFCamStatusCoordinator, device_connections
from .firmware import IWFCamFirmwareCoordinator
from .protocol import (
    CameraNotFoundError,
    CameraStatus,
    IrChange,
    IWFCamClient,
    LoginError,
    SdMutation,
    SdNoCardError,
    SdValueError,
    SettingCommand,
    SettingNotAcknowledged,
)
from .recordings import IWFCamRecordingsCoordinator


async def async_apply_setting(
    client: IWFCamClient,
    command: SettingCommand,
    *,
    confirm: Callable[[CameraStatus], bool] | None = None,
    assume: CameraStatus | None = None,
) -> bool:
    """Send an allow-listed settings command and map failures to ``HomeAssistantError``.

    Returns whether ``confirm`` holds after the write (True without ``confirm``).
    Shared by the switches, buttons and numbers.
    """
    try:
        return await client.async_send_setting(
            command.cls, command.sub, command.payload, confirm=confirm, assume=assume
        )
    except SettingNotAcknowledged as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="setting_not_acknowledged"
        ) from err
    except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="setting_failed",
            translation_placeholders={"error": str(err) or type(err).__name__},
        ) from err


# Failures of an SD / schedule write that are reported to the user as translated errors.
_SD_WRITE_ERRORS = (
    SdValueError,
    SdNoCardError,
    SettingNotAcknowledged,
    CameraNotFoundError,
    LoginError,
    OSError,
    TimeoutError,
)


async def async_apply_sd_change(client: IWFCamClient, change: SdMutation) -> None:
    """Change SD card record settings (read-modify-write) and require the read-back to agree.

    Maps every failure to a translated ``HomeAssistantError``; a camera that acknowledged but
    reports other values is ``setting_not_confirmed``. Derived from static analysis, not verified on
    real hardware (see docs/sdcard.md).
    """
    try:
        observed = await client.async_set_sd_config(change)
    except _SD_WRITE_ERRORS as err:
        raise _sd_error(err) from err
    if not change.matches(observed):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="setting_not_confirmed")


async def async_apply_ir_change(client: IWFCamClient, change: IrChange) -> None:
    """Change the night-vision schedule (read-modify-write) and require the read-back to agree.

    Same error mapping as :func:`async_apply_sd_change`. Derived from static analysis, not verified
    on real hardware.
    """
    try:
        observed = await client.async_set_ir_schedule(change)
    except _SD_WRITE_ERRORS as err:
        raise _sd_error(err) from err
    if not change.matches(observed):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="setting_not_confirmed")


def _sd_error(err: Exception) -> HomeAssistantError:
    """Translate a failure of an SD / schedule write into a ``HomeAssistantError``."""
    if isinstance(err, SdNoCardError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_no_card")
    if isinstance(err, SettingNotAcknowledged):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="setting_not_acknowledged")
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="setting_failed",
        translation_placeholders={"error": str(err) or type(err).__name__},
    )


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    """Device of one camera; identical for every entity of the entry."""
    uid = entry.data.get(CONF_UID) or entry.entry_id
    return DeviceInfo(
        identifiers={(DOMAIN, uid)},
        # MAC as network connection: merges with the router's device (FRITZ!Box Tools).
        connections=device_connections(entry),
        name=entry.title,
        manufacturer="iWFCam",
        model=f"UID prefix {uid[:3]}" if entry.data.get(CONF_UID) else None,
        sw_version=entry.data.get(CONF_FIRMWARE),
        hw_version=entry.data.get(CONF_HW_VERSION),
        serial_number=entry.data.get(CONF_UID),
        configuration_url=DEVICE_CONFIGURATION_URL,  # no web interface: the link opens the media browser
    )


def _firmware_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Sub-device holding all firmware entities of one camera.

    Home Assistant device pages only know fixed sections (Controls, Sensors,
    Configuration, Diagnostic), so the firmware entities get their own device
    named "<camera> Firmware". ``via_device`` links it under the camera device.
    """
    uid = entry.data.get(CONF_UID) or entry.entry_id
    return DeviceInfo(
        identifiers={(DOMAIN, f"{uid}_firmware")},
        via_device=(DOMAIN, uid),  # shown as "connected via" the camera device
        name=f"{entry.title} Firmware",
        manufacturer="iWFCam",
        model="Firmware",
        sw_version=entry.data.get(CONF_FIRMWARE),  # installed firmware as last read from the camera
    )


class IWFCamEntity(CoordinatorEntity[IWFCamCoordinator]):
    """Common device info, unique id and client state updates."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IWFCamCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        uid = entry.data.get(CONF_UID) or entry.entry_id
        self.client = coordinator.client
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = _device_info(entry)
        self._host = entry.data[CONF_HOST]

    async def async_added_to_hass(self) -> None:
        """Also refresh the state when the client opens or closes a session."""
        await super().async_added_to_hass()
        self.async_on_remove(self.client.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Available when the last search succeeded or a session is open."""
        return super().available or self.client.connected


class IWFCamStatusEntity(CoordinatorEntity[IWFCamStatusCoordinator]):
    """Entity fed by the status coordinator (battery, sleep mode, Wi-Fi).

    Unavailable while the last status poll failed or the value is not known yet
    (for example the charging flag before the first battery push).
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: IWFCamStatusCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        uid = entry.data.get(CONF_UID) or entry.entry_id
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = _device_info(entry)

    @property
    def available(self) -> bool:
        """Available when the status poll works and this value is known."""
        return super().available and self._status_value() is not None

    def _status_value(self):
        """The raw value of this entity from the merged status (None = unknown)."""
        raise NotImplementedError


class IWFCamRecordingsEntity(CoordinatorEntity[IWFCamRecordingsCoordinator]):
    """Entity of the recordings coordinator (recordings sensor, refresh button, format controls).

    Unavailable while the list was never read successfully.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: IWFCamRecordingsCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        uid = entry.data.get(CONF_UID) or entry.entry_id
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = _device_info(entry)


class IWFCamFirmwareEntity(CoordinatorEntity[IWFCamFirmwareCoordinator]):
    """Entity of the firmware coordinator (update, source, flash controls).

    Always available while the entry is loaded: an unreachable update service
    only makes the latest version unknown, and restoring a saved image needs
    no internet at all.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: IWFCamFirmwareCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        uid = entry.data.get(CONF_UID) or entry.entry_id
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = _firmware_device_info(entry)

    @property
    def available(self) -> bool:
        """Independent of the last vendor query (see the class docstring)."""
        return True
