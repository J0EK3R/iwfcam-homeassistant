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
from .entity import IWFCamEntity, IWFCamFirmwareEntity, IWFCamStatusEntity
from .firmware import FirmwareInfo, IWFCamFirmwareCoordinator
from .protocol import CameraStatus, IWFCamClient
from .protocol.firmware import STOCK_MIDDLE_TOKEN, model_token

# Shown by the firmware variant sensor for the stock middle token.
VARIANT_STOCK = "stock"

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


def _variant(info: FirmwareInfo) -> str | None:
    """Middle token of the model string; the stock token is shown as ``stock``.

    Any other token (single or multi character, e.g. ``B`` or ``C01``) is shown
    unchanged. None when the model string is unknown or has no middle token.
    """
    token = model_token(info.model) if info.model else None
    return VARIANT_STOCK if token == STOCK_MIDDLE_TOKEN else token


@dataclass(frozen=True, kw_only=True)
class IWFCamFirmwareSensorDescription(SensorEntityDescription):
    """Sensor description with a value function on the firmware coordinator data."""

    value_fn: Callable[[FirmwareInfo], str | None]


FIRMWARE_SENSORS: tuple[IWFCamFirmwareSensorDescription, ...] = (
    IWFCamFirmwareSensorDescription(
        key="firmware_installed",
        translation_key="firmware_installed",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.installed,
    ),
    IWFCamFirmwareSensorDescription(
        key="firmware_latest",
        translation_key="firmware_latest",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.latest,
    ),
    IWFCamFirmwareSensorDescription(
        key="firmware_model",
        translation_key="firmware_model",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.model,
    ),
    IWFCamFirmwareSensorDescription(
        key="firmware_variant",
        translation_key="firmware_variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_variant,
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
    firmware = entry.runtime_data.firmware
    async_add_entities(IWFCamFirmwareSensor(firmware, desc) for desc in FIRMWARE_SENSORS)
    async_add_entities([IWFCamStockImageSensor(firmware)])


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


class IWFCamFirmwareSensor(IWFCamFirmwareEntity, SensorEntity):
    """A firmware version value, always visible (unlike the update entity's versions).

    Fed by the existing firmware coordinator (no extra network calls). The
    sensor is unavailable while its value is unknown, e.g. the latest version
    when the vendor server cannot be reached; the other sensors stay available.
    """

    entity_description: IWFCamFirmwareSensorDescription

    def __init__(
        self, coordinator: IWFCamFirmwareCoordinator, description: IWFCamFirmwareSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | None:
        """The value from the coordinator data (None while unknown)."""
        data = self.coordinator.data
        return None if data is None else self.entity_description.value_fn(data)

    @property
    def available(self) -> bool:
        """Available only while this value is known."""
        return self.native_value is not None


class IWFCamStockImageSensor(IWFCamFirmwareEntity, SensorEntity):
    """The version of the cached latest official firmware image.

    State = dotted version (e.g. ``1.5.12``); the attributes name the file the
    image is kept in (``path``), its ``size`` in bytes and its ``sha256``, so the
    ``file`` flash source can be pointed at it. Unavailable while nothing is cached.
    """

    _attr_translation_key = "firmware_saved"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware_saved")

    @property
    def native_value(self) -> str | None:
        """Cached version, None when nothing is cached."""
        stock = self.coordinator.stock
        return stock.version if stock else None

    @property
    def extra_state_attributes(self) -> dict[str, str | int] | None:
        """Path, size and SHA-256 of the cached image."""
        stock = self.coordinator.stock
        if stock is None:
            return None
        return {"path": str(stock.path), "size": stock.size, "sha256": stock.sha256}

    @property
    def available(self) -> bool:
        """Available only while an image is cached."""
        return self.coordinator.stock is not None
