"""Data update coordinator: availability of the camera.

The coordinator does not hold a camera session. Every 30 s it sends a search
request (a single small UDP datagram) and stores the reply: the camera is
online, its UID, and the current session port. While a session is open anyway
(someone watches the picture) the search is skipped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, POLL_SEARCH_TIMEOUT, SCAN_INTERVAL
from .protocol import CameraInfo, CameraNotFoundError, IWFCamClient

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class IWFCamData:
    """Runtime data stored in the config entry."""

    client: IWFCamClient
    coordinator: IWFCamCoordinator


type IWFCamConfigEntry = ConfigEntry[IWFCamData]


class IWFCamCoordinator(DataUpdateCoordinator[CameraInfo]):
    """Polls the camera with search requests."""

    config_entry: IWFCamConfigEntry

    def __init__(self, hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=SCAN_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self) -> CameraInfo:
        """Search the camera; an open session counts as proof of life."""
        if self.client.connected and self.client.camera_info is not None:
            return self.client.camera_info
        try:
            return await self.client.async_search(timeout=POLL_SEARCH_TIMEOUT)
        except CameraNotFoundError as err:
            # A sleeping camera does not answer either (sleep mode must be off).
            raise UpdateFailed(f"camera does not answer: {err}") from err
        except OSError as err:
            raise UpdateFailed(f"search failed: {err}") from err
