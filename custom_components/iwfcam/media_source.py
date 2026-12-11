"""Media source: browse and play the recordings on the cameras' SD cards.

Browse tree: iWFCam -> camera -> day -> recording. The list comes from the recordings coordinator
(read every 15 minutes, or with the refresh button). Resolving a recording downloads it into the
cache (see :mod:`.recording_store`) and returns a Home Assistant URL that serves the file with
``Range`` support. The recordings are Motion-JPEG in an AVI container, which browsers cannot play:
the AVI is transcoded once to H.264 / MP4 with ffmpeg and served as ``video/mp4`` (see
:meth:`.recording_store.IWFCamRecordingStore.async_get_playable`). Without ffmpeg the AVI is delivered
as it is and the log says so. Times are the camera's local wall clock (naive, never converted).
There are no thumbnails: the camera tested does not implement the thumbnail request.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, PLAYBACK_MIME, RECORDING_URL
from .coordinator import IWFCamConfigEntry
from .protocol import SdFile

# How long a click on a recording waits for the download and transcode before it reports an error
# instead of spinning forever. The work goes on in the background: a later click joins it.
RESOLVE_TIMEOUT = 600.0


async def async_get_media_source(hass: HomeAssistant) -> IWFCamMediaSource:
    """Set up the media source of the integration."""
    return IWFCamMediaSource(hass)


def _human_size(size: int) -> str:
    """Bytes as ``12.3 MB`` / ``45 kB``."""
    return f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{size / 1000:.0f} kB"


def _node(
    identifier: str, title: str, *, expand: bool, play: bool, media_class: str, children_class: str | None = None
) -> BrowseMediaSource:
    """One browse item."""
    return BrowseMediaSource(
        domain=DOMAIN,
        identifier=identifier,
        media_class=media_class,
        media_content_type=PLAYBACK_MIME if play else "",
        title=title,
        can_play=play,
        can_expand=expand,
        children_media_class=children_class,
    )


class IWFCamMediaSource(MediaSource):
    """The recordings of all loaded cameras."""

    name = "iWFCam"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _entries(self) -> list[IWFCamConfigEntry]:
        return [
            e
            for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED
        ]

    def _entry(self, entry_id: str) -> IWFCamConfigEntry:
        for entry in self._entries():
            if entry.entry_id == entry_id:
                return entry
        raise BrowseError("Unknown camera")

    @staticmethod
    def _files(entry: IWFCamConfigEntry) -> tuple[SdFile, ...]:
        data = entry.runtime_data.recordings.data
        return data.files if data else ()

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Download the recording into the cache and return the URL that serves it."""
        parts = (item.identifier or "").split("/")  # None at the top level since HA 2026.12
        if len(parts) != 3:  # <entry id>/<day>/<name>
            raise Unresolvable("Not a recording")
        entry = next((e for e in self._entries() if e.entry_id == parts[0]), None)
        if entry is None:
            raise Unresolvable("Unknown camera")
        try:
            async with asyncio.timeout(RESOLVE_TIMEOUT):
                path, mime = await entry.runtime_data.recording_store.async_get_playable(parts[2])
        except HomeAssistantError as err:
            raise Unresolvable(str(err)) from err
        except TimeoutError as err:  # the download / transcode is still running: say so instead of an endless spinner
            raise Unresolvable(
                str(HomeAssistantError(translation_domain=DOMAIN, translation_key="sd_playback_timeout"))
            ) from err
        # The MP4 (transcoded, plays in a browser) or, without ffmpeg, the AVI: the URL names the file served.
        return PlayMedia(RECORDING_URL.format(entry_id=entry.entry_id, name=path.name), mime)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Root -> cameras, camera -> days, day -> recordings."""
        parts = [p for p in (item.identifier or "").split("/") if p]  # None at the top level since HA 2026.12
        if not parts:
            root = _node("", "iWFCam", expand=True, play=False, media_class=MediaClass.DIRECTORY,
                         children_class=MediaClass.DIRECTORY)
            root.children = [
                _node(e.entry_id, e.title, expand=True, play=False, media_class=MediaClass.DIRECTORY,
                      children_class=MediaClass.DIRECTORY)
                for e in self._entries()
            ]
            return root
        entry = self._entry(parts[0])
        days: dict[str, list[SdFile]] = defaultdict(list)
        for f in self._files(entry):
            days[f.start_local[:10]].append(f)  # camera local date
        if len(parts) == 1:
            node = _node(entry.entry_id, entry.title, expand=True, play=False, media_class=MediaClass.DIRECTORY,
                         children_class=MediaClass.DIRECTORY)
            node.children = [
                _node(f"{entry.entry_id}/{day}", f"{day} ({len(files)})", expand=True, play=False,
                      media_class=MediaClass.DIRECTORY, children_class=MediaClass.VIDEO)
                for day, files in sorted(days.items(), reverse=True)
            ]
            return node
        day = parts[1]
        if len(parts) != 2 or day not in days:
            raise BrowseError("Unknown day")
        node = _node(f"{entry.entry_id}/{day}", day, expand=True, play=False, media_class=MediaClass.DIRECTORY,
                     children_class=MediaClass.VIDEO)
        node.children = [
            _node(
                f"{entry.entry_id}/{day}/{f.name}",
                f"{f.start_local[11:]} ({f.duration_s} s, {_human_size(f.size_bytes)})",
                expand=False, play=True, media_class=MediaClass.VIDEO,
            )
            for f in sorted(days[day], key=lambda f: f.start, reverse=True)
        ]
        return node
