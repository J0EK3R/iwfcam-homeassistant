"""Update entity: installed firmware vs the latest official one.

The entity shows the version the camera reports (device info, UDP 17900) next
to the latest official version of the vendor update service, with the release
note when the service sends one. Install flashes the latest official image.
Restoring the saved stock image or flashing an own image is done with the
"Firmware source" select and the "Flash firmware" button.

Only the latest official firmware is available: the vendor service has no list
of older versions. Flashing is unvalidated on real hardware and at the user's
own risk; it is refused until the "Allow firmware flashing" switch is on.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SOURCE_OFFICIAL
from .coordinator import IWFCamConfigEntry
from .entity import IWFCamFirmwareEntity
from .firmware import IWFCamFirmwareCoordinator

# Home Assistant shows at most this many characters of the release summary.
_SUMMARY_LIMIT = 255


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IWFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the firmware update entity."""
    async_add_entities([IWFCamFirmwareUpdate(entry.runtime_data.firmware)])


class IWFCamFirmwareUpdate(IWFCamFirmwareEntity, UpdateEntity):
    """Installed vs latest official firmware; Install flashes the latest official image."""

    _attr_translation_key = "firmware"
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    _attr_title = "iWFCam firmware"

    def __init__(self, coordinator: IWFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware")

    @property
    def installed_version(self) -> str | None:
        """Dotted version the camera reports (None while unknown)."""
        return self.coordinator.data.installed if self.coordinator.data else None

    @property
    def latest_version(self) -> str | None:
        """Latest official version; equal to the installed one when nothing newer exists."""
        return self.coordinator.data.latest if self.coordinator.data else None

    @property
    def in_progress(self) -> bool:
        """True while a flash runs."""
        return self.coordinator.flashing

    @property
    def release_summary(self) -> str | None:
        """Release note of the offered firmware, shortened for the summary."""
        offer = self.coordinator.data.offer if self.coordinator.data else None
        return offer.memo[:_SUMMARY_LIMIT] if offer and offer.memo else None

    async def async_release_notes(self) -> str | None:
        """The full release note of the offered firmware, if the service sent one."""
        offer = self.coordinator.data.offer if self.coordinator.data else None
        return offer.memo or None if offer else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Model string, whether a custom firmware runs, and the release date of the offer."""
        data = self.coordinator.data
        return {
            "model": data.model if data else None,
            "custom_firmware": data.custom if data else None,
            "release_time": data.offer.release_time if data and data.offer else None,
        }

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Flash the latest official image (requires the arming switch, see the module docstring)."""
        await self.coordinator.async_flash(SOURCE_OFFICIAL)
