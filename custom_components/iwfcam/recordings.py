"""Recordings of the camera's SD card: the list coordinator and the format safety guard.

:class:`IWFCamRecordingsCoordinator` reads the recordings list (class 0x0f / sub 2) every 15
minutes and on demand (refresh button, ``list_recordings`` service). The list is a multi-packet
transfer, so it is never part of the 60 s status poll. A camera without a card is not asked at all.

:class:`SdFormatGuard` holds the safety state of the format: the "Allow SD card format" switch arms
it for 60 s (it disarms itself), the button needs it, and a lock keeps two formats apart. Nothing
else can format the card: there is deliberately no format service, and the raw command service
refuses class 0x0f / sub 4.

Times are the camera's local wall clock; they are exposed as naive ISO strings and never converted.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, FORMAT_ARM_SECONDS, RECORDINGS_INTERVAL
from .protocol import (
    AuthError,
    CameraNotFoundError,
    IWFCamClient,
    LoginError,
    PlaybackBusyError,
    SdFile,
    SdFormatNotVerified,
    SdListError,
    SdNoCardError,
    SessionsFullError,
    SettingNotAcknowledged,
)

if TYPE_CHECKING:  # only for the annotation: coordinator.py imports this module
    from .coordinator import IWFCamConfigEntry

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class RecordingList:
    """The recordings of the card, newest first, with the time they were read."""

    files: tuple[SdFile, ...] = ()
    fetched_at: datetime | None = None

    @property
    def total_size(self) -> int:
        """Sum of the file sizes in bytes."""
        return sum(f.size_bytes for f in self.files)


def newest_first(files: list[SdFile]) -> tuple[SdFile, ...]:
    """Sort by start time, newest first (ties by name)."""
    return tuple(sorted(files, key=lambda f: (f.start, f.name), reverse=True))


@dataclass(slots=True)
class SdFormatGuard:
    """Arming state of the SD card format: armed flag, 60 s expiry timer and the format lock.

    Off after every restart. Arming schedules the automatic disarming; every state change calls the
    registered listeners (the arm switch) so it follows the timer.
    """

    hass: HomeAssistant
    armed: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _unsub: CALLBACK_TYPE | None = None
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a state callback; returns a function that removes it."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def arm(self) -> None:
        """Allow one format for the next :data:`FORMAT_ARM_SECONDS` seconds."""
        self._cancel_timer()
        self.armed = True
        self._unsub = async_call_later(self.hass, FORMAT_ARM_SECONDS, self._expire)
        self._notify()

    def disarm(self) -> None:
        """Forbid the format again (also stops the timer)."""
        self._cancel_timer()
        if self.armed:
            self.armed = False
            self._notify()

    @callback
    def _expire(self, _now: datetime) -> None:
        """The timer ran out: disarm."""
        self._unsub = None
        self.disarm()

    def _cancel_timer(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None


class IWFCamRecordingsCoordinator(DataUpdateCoordinator[RecordingList]):
    """Reads the recordings list every 15 minutes and on demand; owns the format guard."""

    config_entry: IWFCamConfigEntry

    def __init__(self, hass: HomeAssistant, entry: IWFCamConfigEntry, client: IWFCamClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title} recordings",
            update_interval=RECORDINGS_INTERVAL,
        )
        self.client = client
        self.format_guard = SdFormatGuard(hass)

    async def _async_update_data(self) -> RecordingList:
        """Read the list; a camera without a card is not asked."""
        status = self.client.status
        if status.sd_total_mib == 0:
            return RecordingList((), datetime.now(UTC))  # no card: nothing to list
        try:
            files = await self.client.async_list_sd_files()
        except AuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PlaybackBusyError:
            # A recording is being played (its frames use the same reliable layer): keep the old list.
            _LOGGER.debug("a recording is being played, keeping the old recordings list")
            return self.data or RecordingList()
        except SessionsFullError:
            # All slots are taken (app, bridge): keep the old list, try again later.
            _LOGGER.debug("no free session slot for the recordings list, keeping the old list")
            return self.data or RecordingList()
        except (SdListError, CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise UpdateFailed(f"recordings list failed: {err}") from err
        return RecordingList(newest_first(files), datetime.now(UTC))

    async def async_format(self, refresh_status: Callable[[], object]) -> None:
        """Format the card after the user armed it; every refusal is a translated error.

        The arming is consumed by every attempt that got past the armed check (success or failure),
        so each format needs its own confirmation. ``refresh_status`` re-reads the status afterwards.
        """
        guard = self.format_guard
        if not guard.armed:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_format_not_armed")
        attempted = False
        try:
            if guard.lock.locked():
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_format_busy")
            if not (self.client.status.sd_total_mib or 0) > 0:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_no_card")
            async with guard.lock:
                # Checked with the format lock already held: a download that starts from now on is
                # refused by its own check (inside the transfer lock), so the two cannot overlap.
                if self.client.transfer_active:  # a running download must not be cut off
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_format_busy")
                attempted = True
                _LOGGER.warning("SD card format requested for %s", self.config_entry.title)
                await self._async_format_client()
        finally:
            guard.disarm()  # one confirmation per attempt, whatever the outcome
            if attempted:
                # Refresh what the format changed (free space, an empty list), also after a failure.
                await refresh_status()
                await self.async_refresh()

    async def _async_format_client(self) -> None:
        """Run the format on the client and map its failures to translated errors."""
        try:
            await self.client.async_format_sd(confirm_erase=True)
        except SdNoCardError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_no_card") from err
        except SdFormatNotVerified as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_format_not_verified") from err
        except SettingNotAcknowledged as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="setting_not_acknowledged") from err
        except (CameraNotFoundError, LoginError, OSError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="setting_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
