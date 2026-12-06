"""Numbers: image brightness and contrast (0..100).

The camera only acknowledges these commands; the value itself is reported in
the stream parameters, which come with a live request. So the slider is
optimistic: after the acknowledgement the new value is stored in the status,
the next status poll (or the next stream start) reads the real value back and
corrects any drift (for example a change made in the camera app).

Home Assistant calls ``async_set_native_value`` for every slider step. Only the
latest value matters: while a command is on its way, newer values replace the
pending one instead of queueing up.
"""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamStatusCoordinator
from .entity import IWFCamStatusEntity, async_apply_setting
from .protocol import CameraStatus, SettingCommand
from .protocol.settings import VALUE_MAX, VALUE_MIN, brightness_command, contrast_command


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add brightness and contrast of one camera."""
    coordinator = entry.runtime_data.status_coordinator
    async_add_entities([IWFCamBrightnessNumber(coordinator), IWFCamContrastNumber(coordinator)])


class IWFCamImageNumber(IWFCamStatusEntity, NumberEntity):
    """Base of the image sliders: one 0..100 field of the camera status."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = VALUE_MIN
    _attr_native_max_value = VALUE_MAX
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    _field: str  # attribute of CameraStatus holding the value
    _command: Callable[[int], SettingCommand]  # builds the command for a value

    def __init__(self, coordinator: IWFCamStatusCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._pending: int | None = None  # latest value not sent yet
        self._sending = False  # a send loop is running

    def _status_value(self) -> int | None:
        return getattr(self.coordinator.data, self._field, None)

    @property
    def native_value(self) -> int | None:
        """The last value the camera reported or that it acknowledged."""
        return self._status_value()

    async def async_set_native_value(self, value: float) -> None:
        """Send ``value``; values arriving meanwhile replace each other (latest wins)."""
        self._pending = int(value)
        if self._sending:
            return  # the running loop sends the newest value when it is done
        self._sending = True
        try:
            while self._pending is not None:
                wanted, self._pending = self._pending, None
                await async_apply_setting(
                    self.coordinator.client,
                    self._command(wanted),
                    assume=CameraStatus(**{self._field: wanted}),  # optimistic after the ack
                )
        finally:
            self._pending = None
            self._sending = False


class IWFCamBrightnessNumber(IWFCamImageNumber):
    """Image brightness (class 6, value in the sub command)."""

    _attr_translation_key = "brightness"
    _attr_icon = "mdi:brightness-6"
    _field = "brightness"
    _command = staticmethod(brightness_command)

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "brightness")


class IWFCamContrastNumber(IWFCamImageNumber):
    """Image contrast (class 7, value in the sub command)."""

    _attr_translation_key = "contrast"
    _attr_icon = "mdi:contrast-box"
    _field = "contrast"
    _command = staticmethod(contrast_command)

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "contrast")
