"""Binary sensors: connectivity, charging and sleep mode (with repair issue)."""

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
from .entity import IWFCamEntity, IWFCamStatusEntity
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
