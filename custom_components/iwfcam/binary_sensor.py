"""Binary sensors: connectivity, charging, sleep mode (with repair issue), SD card present and recording."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import IWFCamConfigEntry, IWFCamCoordinator, IWFCamStatusCoordinator, sleep_issue_id
from .entity import IWFCamEntity, IWFCamFirmwareEntity, IWFCamStatusEntity
from .firmware import IWFCamFirmwareCoordinator
from .protocol import CameraStatus


@dataclass(frozen=True, kw_only=True)
class IWFCamStatusBinaryDescription(BinarySensorEntityDescription):
    """Binary sensor description with a value function on the camera status."""

    value_fn: Callable[[CameraStatus], bool | None]


STATUS_BINARY_SENSORS: tuple[IWFCamStatusBinaryDescription, ...] = (
    IWFCamStatusBinaryDescription(
        # Bit 8 of the battery push: charging / external power (confirmed by unplugging USB power; may lag ~30 s).
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda status: status.charging,
    ),
    IWFCamStatusBinaryDescription(
        # Present when the camera reports a capacity; a camera without a card reports 0 / 0.
        key="sd_card_present",
        translation_key="sd_card_present",
        icon="mdi:sd",
        value_fn=lambda status: None if status.sd_total_mib is None else status.sd_total_mib > 0,
    ),
    IWFCamStatusBinaryDescription(
        key="recording",
        translation_key="recording",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda status: status.sd_recording,
    ),
    IWFCamStatusBinaryDescription(
        key="sleep_mode",
        translation_key="sleep_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda status: status.sleep_enabled,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the connectivity sensor and the status binary sensors."""
    async_add_entities([IWFCamConnectivity(entry.runtime_data.coordinator)])
    async_add_entities([IWFCamCustomFirmware(entry.runtime_data.firmware)])
    status_coordinator = entry.runtime_data.status_coordinator
    async_add_entities(
        IWFCamSleepModeSensor(status_coordinator, desc)
        if desc.key == "sleep_mode"
        else IWFCamStatusBinarySensor(status_coordinator, desc)
        for desc in STATUS_BINARY_SENSORS
    )


class IWFCamConnectivity(IWFCamEntity, BinarySensorEntity):
    """On while the camera answers search requests (or a session is open).

    A camera in sleep mode does not answer: disable sleep mode in the app.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IWFCamCoordinator) -> None:
        super().__init__(coordinator, "connectivity")

    @property
    def available(self) -> bool:
        """Always available: "off" is the information when the camera is gone."""
        return True

    @property
    def is_on(self) -> bool:
        """True when the last search succeeded or a session is open."""
        return self.coordinator.last_update_success or self.client.connected


class IWFCamCustomFirmware(IWFCamFirmwareEntity, BinarySensorEntity):
    """On when the camera runs a patched (non-stock) firmware.

    Patched images report the model string with another middle token, e.g.
    ``1.5.12 B BH&C`` instead of ``1.5.12 A BH&C``. No particular letter is
    treated as "ours": anything other than the stock token ``A`` counts.
    """

    _attr_translation_key = "custom_firmware"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "custom_firmware")

    @property
    def is_on(self) -> bool | None:
        """True for a non-stock model token, None while the model string is unknown."""
        return self.coordinator.data.custom if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """The model string the decision is based on."""
        return {"model": self.coordinator.data.model if self.coordinator.data else None}


class IWFCamStatusBinarySensor(IWFCamStatusEntity, BinarySensorEntity):
    """A boolean value of the camera status (charging)."""

    entity_description: IWFCamStatusBinaryDescription

    def __init__(
        self, coordinator: IWFCamStatusCoordinator, description: IWFCamStatusBinaryDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    def _status_value(self) -> bool | None:
        status = self.coordinator.data  # None until the first poll succeeded
        return None if status is None else self.entity_description.value_fn(status)

    @property
    def is_on(self) -> bool | None:
        return self._status_value()


class IWFCamSleepModeSensor(IWFCamStatusBinarySensor):
    """On when sleep mode is enabled in the camera; raises a repair issue.

    A camera with sleep mode goes dark after its idle time and cannot be woken
    over the LAN, so the user is asked to disable it in the camera app. The
    integration never changes the setting itself.
    """

    async def async_added_to_hass(self) -> None:
        """Create the issue for a value that is already known."""
        await super().async_added_to_hass()
        self._sync_issue()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow the sleep flag with the repair issue, then update the state."""
        self._sync_issue()
        super()._handle_coordinator_update()

    def _sync_issue(self) -> None:
        """Create the repair issue while sleep mode is on, delete it otherwise."""
        entry = self.coordinator.config_entry
        issue_id = sleep_issue_id(entry)
        if self._status_value():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="sleep_mode_enabled",
                translation_placeholders={"name": entry.title},
            )
        elif self._status_value() is False:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
