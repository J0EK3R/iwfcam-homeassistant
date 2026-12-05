"""Sensors: battery, voltage, Wi-Fi signal and the diagnostic session sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamCoordinator, IWFCamStatusCoordinator
from .entity import IWFCamEntity, IWFCamStatusEntity
from .protocol import CameraStatus, IWFCamClient

# Values of the session state sensor (translated in strings.json).
SESSION_STATES = ["idle", "connected", "streaming"]


def _session_state(client: IWFCamClient, _: IWFCamCoordinator) -> str:
    """idle = no session, connected = logged in, streaming = live video."""
    if client.streaming:
        return "streaming"
    return "connected" if client.connected else "idle"


def _session_port(_: IWFCamClient, coordinator: IWFCamCoordinator) -> int | None:
    """UDP port of the session service from the last search reply."""
    return coordinator.data.port if coordinator.data else None


def _video_frames(client: IWFCamClient, _: IWFCamCoordinator) -> int:
    """Video frames received since Home Assistant started."""
    return client.stats.video_frames


@dataclass(frozen=True, kw_only=True)
class IWFCamSensorDescription(SensorEntityDescription):
    """Sensor description with a value function."""

    value_fn: Callable[[IWFCamClient, IWFCamCoordinator], str | int | None]


SENSORS: tuple[IWFCamSensorDescription, ...] = (
    IWFCamSensorDescription(
        key="session",
        translation_key="session",
        device_class=SensorDeviceClass.ENUM,
        options=SESSION_STATES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_session_state,
    ),
    IWFCamSensorDescription(
        key="session_port",
        translation_key="session_port",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_session_port,
    ),
    IWFCamSensorDescription(
        key="video_frames",
        translation_key="video_frames",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_video_frames,
    ),
)


@dataclass(frozen=True, kw_only=True)
class IWFCamStatusSensorDescription(SensorEntityDescription):
    """Sensor description with a value function on the merged camera status."""

    value_fn: Callable[[CameraStatus], int | None]


STATUS_SENSORS: tuple[IWFCamStatusSensorDescription, ...] = (
    IWFCamStatusSensorDescription(
        key="battery",
        translation_key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.percent,
    ),
    IWFCamStatusSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.millivolt,
    ),
    IWFCamStatusSensorDescription(
        # Signal quality of the connected network; a percentage, not dBm, so no signal_strength class.
        key="wifi_signal",
        translation_key="wifi_signal",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda status: status.wifi_signal,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the diagnostic sensors and the status sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(IWFCamSensor(coordinator, desc) for desc in SENSORS)
    status_coordinator = entry.runtime_data.status_coordinator
    async_add_entities(IWFCamStatusSensor(status_coordinator, desc) for desc in STATUS_SENSORS)


class IWFCamSensor(IWFCamEntity, SensorEntity):
    """A diagnostic value of the client."""

    entity_description: IWFCamSensorDescription

    def __init__(self, coordinator: IWFCamCoordinator, description: IWFCamSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | int | None:
        return self.entity_description.value_fn(self.client, self.coordinator)


class IWFCamStatusSensor(IWFCamStatusEntity, SensorEntity):
    """A value of the camera status (battery level, voltage, Wi-Fi signal)."""

    entity_description: IWFCamStatusSensorDescription

    def __init__(
        self, coordinator: IWFCamStatusCoordinator, description: IWFCamStatusSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    def _status_value(self) -> int | None:
        status = self.coordinator.data  # None until the first poll succeeded
        return None if status is None else self.entity_description.value_fn(status)

    @property
    def native_value(self) -> int | None:
        return self._status_value()
