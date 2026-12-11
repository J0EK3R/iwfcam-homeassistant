"""Select: the recording mode of the SD card.

The recording mode (off / event / schedule) is written with the SD card settings record: a
read-modify-write with read-back, derived from static analysis and not verified on real hardware
(docs/sdcard.md).

Firmware source: which image the "Flash firmware" button installs.

* ``official`` - the latest official image from the vendor server (default),
* ``restore``  - the saved stock image (copy of the last official download),
* ``file``     - the local image configured in the integration options.

The choice is kept in memory only and falls back to ``official`` after a restart.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import IWFCamConfigEntry, IWFCamStatusCoordinator
from .entity import IWFCamStatusEntity, async_apply_sd_change
from .protocol import SdMutation
from .protocol.sdcard import REC_MODE_NAMES


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the recording mode select."""
    async_add_entities([IWFCamRecordModeSelect(entry.runtime_data.status_coordinator)])


class IWFCamRecordModeSelect(IWFCamStatusEntity, SelectEntity):
    """Recording mode of the SD card: off, event (alarm) or schedule."""

    _attr_translation_key = "record_mode"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(REC_MODE_NAMES)

    def __init__(self, coordinator: IWFCamStatusCoordinator) -> None:
        super().__init__(coordinator, "record_mode")

    def _status_value(self) -> int | None:
        mode = getattr(self.coordinator.data, "rec_mode", None)
        return mode if mode is not None and 0 <= mode < len(REC_MODE_NAMES) else None

    @property
    def current_option(self) -> str | None:
        """The mode the camera reported last."""
        mode = self._status_value()
        return None if mode is None else REC_MODE_NAMES[mode]

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """``verification`` (the write is unverified) and ``help``: the current mode as a key whose
        translation explains what the mode does."""
        mode = self._status_value()
        attrs = {"verification": "unverified"}
        if mode is not None:
            attrs["help"] = REC_MODE_NAMES[mode]
        return attrs

    async def async_select_option(self, option: str) -> None:
        """Write the mode (read-modify-write) and require the camera to report it."""
        await async_apply_sd_change(self.coordinator.client, SdMutation(rec_mode=REC_MODE_NAMES.index(option)))
