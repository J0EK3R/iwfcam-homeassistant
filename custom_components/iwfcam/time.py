"""Times: start and end of the night-vision schedule window.

The schedule is a 96 bit mask of 15 minute slots. The two entities show the ON time (start) and the
OFF time (end) of the window decoded from the camera's mask; setting one of them recomputes the
mask from both times and writes it (read-modify-write with read-back), keeping the schedule mode.
Times are rounded to the 15 minute grid. If the camera holds no single window (empty mask) the
entity shows the last time it saw, or nothing, and the other bound defaults to 19:15 / 05:15.

The write is derived from static analysis and not verified on real hardware (docs/sdcard.md).
"""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import IWFCamConfigEntry, IWFCamStatusCoordinator
from .entity import IWFCamStatusEntity, async_apply_ir_change
from .protocol import IrChange
from .protocol.sdcard import DEFAULT_IR_OFF, DEFAULT_IR_ON, current_ir_window, round_to_slot


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the schedule start and end times of one camera."""
    coordinator = entry.runtime_data.status_coordinator
    async_add_entities([IWFCamIrTime(coordinator, start=True), IWFCamIrTime(coordinator, start=False)])


def _as_time(minutes: int) -> time:
    """Minutes of the day as a ``datetime.time``."""
    return time(minutes // 60, minutes % 60)


class IWFCamIrTime(IWFCamStatusEntity, TimeEntity):
    """The ON (``start``) or OFF (end) time of the night-vision schedule window."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-outline"
    # Shown in the attributes (translated): the write is not verified on real hardware yet.
    _attr_extra_state_attributes = {"verification": "unverified"}

    def __init__(self, coordinator: IWFCamStatusCoordinator, *, start: bool) -> None:
        super().__init__(coordinator, "ir_schedule_start" if start else "ir_schedule_end")
        self._start = start
        self._attr_translation_key = "ir_schedule_start" if start else "ir_schedule_end"
        self._last: dict[bool, int] = {}  # last window bound seen per side (True = start)

    def _window(self) -> tuple[int, int] | None:
        """(on, off) minutes decoded from the camera's mask; None without a single window."""
        words = getattr(self.coordinator.data, "ir_words", None)
        window = None if words is None else current_ir_window(words)
        if window is not None:
            self._last = {True: window.on_min, False: window.off_min}
            return window.on_min, window.off_min
        return None

    def _status_value(self) -> int | None:
        """Known as soon as the camera reported the schedule record (the time may still be None)."""
        return getattr(self.coordinator.data, "ir_mode", None)

    @property
    def native_value(self) -> time | None:
        """The bound of the current window, else the last one seen, else None."""
        window = self._window()
        minutes = window[0 if self._start else 1] if window else self._last.get(self._start)
        return None if minutes is None else _as_time(minutes)

    async def async_set_value(self, value: time) -> None:
        """Rewrite the mask from this time and the other bound; the mode is kept."""
        mine = round_to_slot(value.hour * 60 + value.minute + (value.second >= 30))
        window = self._window()
        if window is not None:
            other = window[1 if self._start else 0]
        else:
            other = self._last.get(not self._start, DEFAULT_IR_OFF if self._start else DEFAULT_IR_ON)
        on, off = (mine, other) if self._start else (other, mine)
        if on == off:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ir_times_equal")
        await async_apply_ir_change(self.coordinator.client, IrChange(on_min=on, off_min=off))
