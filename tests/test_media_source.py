"""Tests of the recordings media source, the download store, the HTTP view and the download service."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from homeassistant.components.media_source import MediaSourceItem, Unresolvable
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iwfcam.const import DOMAIN, RECORDINGS_DIR
from custom_components.iwfcam.media_source import async_get_media_source
from custom_components.iwfcam.protocol import client as client_mod

from .fakecam import SAMPLE_FILES, FakeCam, FakeCamConfig, fake_file
from .test_integration import _entry, _patched, _setup

UID = "BH1-FAKE-0001"
NAME, _START, _END, SIZE = SAMPLE_FILES[0]  # 2026-12-09_08-20-13.avi, 45311 bytes
DAY = "2026-12-09"


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "CHUNK_WAIT", 0.1)
    monkeypatch.setattr(client_mod, "SD_READ_WAIT", 0.6)
    monkeypatch.setattr(client_mod, "LIST_WAIT", 1.5)


@pytest.fixture(autouse=True)
def no_streaming_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the download path: without ffmpeg for the playback manager the media source uses it."""
    from custom_components.iwfcam import playback

    monkeypatch.setattr(playback, "find_ffmpeg", lambda hass: None)


@pytest.fixture(autouse=True)
def clean_cache(hass: HomeAssistant) -> Iterator[None]:
    """The cache lives below the (test) config directory: remove it after every test."""
    yield
    shutil.rmtree(Path(hass.config.path(RECORDINGS_DIR)), ignore_errors=True)


@asynccontextmanager
async def _camera(
    hass: HomeAssistant, options: dict | None = None, before=None, **cfg
) -> AsyncIterator[tuple[FakeCam, MockConfigEntry]]:
    fake = FakeCam(FakeCamConfig(push_period=0.1, sd_enabled=True, **cfg))
    await fake.start()
    entry = _entry()
    entry.add_to_hass(hass)
    if options:
        hass.config_entries.async_update_entry(entry, options=options)
    if before is not None:
        before(entry)  # e.g. leave files in the cache folder before the setup
    try:
        with _patched({UID: fake}):
            await _setup(hass, entry)
            yield fake, entry
            await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


def _item(hass: HomeAssistant, identifier: str) -> MediaSourceItem:
    return MediaSourceItem(hass, DOMAIN, identifier, None)


# ----------------------------------------------------------------------- browsing


async def test_browse_camera_day_recording(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        source = await async_get_media_source(hass)
        root = await source.async_browse_media(_item(hass, ""))
        assert [(c.identifier, c.title) for c in root.children] == [(entry.entry_id, entry.title)]
        camera = await source.async_browse_media(_item(hass, entry.entry_id))
        assert [(c.identifier, c.title) for c in camera.children] == [(f"{entry.entry_id}/{DAY}", f"{DAY} (6)")]
        day = await source.async_browse_media(_item(hass, f"{entry.entry_id}/{DAY}"))
        assert len(day.children) == 6
        first = day.children[0]  # newest first
        assert first.identifier == f"{entry.entry_id}/{DAY}/{SAMPLE_FILES[-1][0]}"
        assert first.title == "08:35:19 (180 s, 46.3 MB)"  # camera local time, as listed
        assert first.can_play and not first.can_expand and first.media_content_type == "video/mp4"
        assert first.thumbnail is None  # the camera does not implement thumbnails
        with pytest.raises(Exception, match="Unknown day"):
            await source.async_browse_media(_item(hass, f"{entry.entry_id}/2000-01-01"))


async def test_there_is_no_thumbnail_image_entity(hass: HomeAssistant) -> None:
    async with _camera(hass):
        assert [e for e in er.async_get(hass).entities.values() if e.platform == DOMAIN and e.domain == "image"] == []


# ------------------------------------------------------------- resolve and download


async def test_resolve_downloads_into_the_cache_once(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        source = await async_get_media_source(hass)
        identifier = f"{entry.entry_id}/{DAY}/{NAME}"
        play = await source.async_resolve_media(_item(hass, identifier))
        assert play.url == f"/api/iwfcam/recording/{entry.entry_id}/{NAME}" and play.mime_type == "video/x-msvideo"
        cached = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id / NAME
        assert cached.read_bytes() == fake_file(NAME, SIZE)
        assert not cached.with_name(NAME + ".part").exists()
        requests = len(fake.download_requests)
        assert requests == 51
        await source.async_resolve_media(_item(hass, identifier))  # a second resolve is served from the cache
        assert len(fake.download_requests) == requests


async def test_concurrent_resolves_share_one_download(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        store = entry.runtime_data.recording_store
        paths = await asyncio.gather(*(store.async_get(NAME) for _ in range(4)))
        assert len(set(paths)) == 1 and len(fake.download_requests) == 51  # one download, not four


async def test_resolve_errors_are_translated(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_no_data=True) as (fake, entry):
        source = await async_get_media_source(hass)
        with pytest.raises(Unresolvable, match="does not deliver"):
            await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        assert list(folder.glob("*")) == []  # a failed download leaves nothing, not even a .part
        with pytest.raises(Unresolvable):
            await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/2000-01-01_00-00-00.avi"))
        with pytest.raises(Unresolvable):
            await source.async_resolve_media(_item(hass, "nope"))
        assert not entry.runtime_data.client.connected


async def test_lost_chunk_is_an_incomplete_download(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_lose=896 * 5) as (_fake, entry):
        with pytest.raises(HomeAssistantError) as err:
            await entry.runtime_data.recording_store.async_get(NAME)
        assert err.value.translation_key == "sd_download_incomplete"
        assert list((Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id).glob("*")) == []


async def test_wrong_file_is_refused(hass: HomeAssistant) -> None:
    files = [(NAME, 1796804414, 1796804594, 5000)]
    async with _camera(hass, sd_files=files, sd_download_eof=True) as (fake, entry):
        original = fake_file
        # The camera lists 5000 bytes but its content is no AVI (e.g. a damaged file).
        import tests.fakecam as fc

        fc.fake_file = lambda name, size, riff=None: bytes(size)
        try:
            with pytest.raises(HomeAssistantError) as err:
                await entry.runtime_data.recording_store.async_get(NAME)
        finally:
            fc.fake_file = original
        assert err.value.translation_key == "sd_download_invalid"
        assert list((Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id).glob("*")) == []


async def test_cache_quota_evicts_the_least_recently_used(hass: HomeAssistant) -> None:
    # 100 MB is the smallest quota the options allow; shrink it for the test.
    async with _camera(hass) as (fake, entry):
        store = entry.runtime_data.recording_store
        store.cache.quota = 100_000  # fits two of the ~45 kB recordings
        names = [f[0] for f in SAMPLE_FILES[:3]]
        paths = [await store.async_get(n) for n in names]
        assert not paths[0].exists() and paths[1].exists() and paths[2].exists()
        store.cache.quota = 10_000  # smaller than any recording
        with pytest.raises(HomeAssistantError) as err:
            await store.async_get(SAMPLE_FILES[3][0])
        assert err.value.translation_key == "sd_cache_full"


async def test_download_is_refused_while_a_format_runs(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        guard = entry.runtime_data.recordings.format_guard
        async with guard.lock:
            with pytest.raises(HomeAssistantError) as err:
                await entry.runtime_data.recording_store.async_get(NAME)
        assert err.value.translation_key == "sd_busy" and fake.download_requests == []


async def test_format_is_refused_while_a_download_runs(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_drop_first=True) as (fake, entry):
        client = entry.runtime_data.client
        task = hass.async_create_task(entry.runtime_data.recording_store.async_get(NAME))
        while not client.transfer_active:
            await asyncio.sleep(0.01)
        entry.runtime_data.recordings.format_guard.arm()
        with pytest.raises(HomeAssistantError) as err:
            await entry.runtime_data.recordings.async_format(entry.runtime_data.status_coordinator.async_refresh)
        assert err.value.translation_key == "sd_format_busy" and fake.format_count == 0
        await task


# ---------------------------------------------------------- service, view, cleanup


async def test_download_recording_service(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        response = await hass.services.async_call(
            DOMAIN, "download_recording", {"config_entry_id": entry.entry_id, "name": NAME},
            blocking=True, return_response=True,
        )
        assert response["cached"] is True and response["size_bytes"] == SIZE * 1024 and response["name"] == NAME
        assert response["url"] == f"/api/iwfcam/recording/{entry.entry_id}/{NAME}"
        assert Path(response["path"]).read_bytes() == fake_file(NAME, SIZE)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN, "download_recording", {"config_entry_id": entry.entry_id, "name": "../x.avi"},
                blocking=True, return_response=True,
            )


async def test_view_serves_the_file_with_range_and_needs_auth(hass: HomeAssistant, hass_client, aiohttp_client) -> None:
    async with _camera(hass) as (fake, entry):
        client = await hass_client()
        url = f"/api/iwfcam/recording/{entry.entry_id}/{NAME}"
        response = await client.get(url)
        assert response.status == 200 and response.headers["Content-Type"] == "video/x-msvideo"
        assert await response.read() == fake_file(NAME, SIZE)
        ranged = await client.get(url, headers={"Range": "bytes=100-199"})
        assert ranged.status == 206 and await ranged.read() == fake_file(NAME, SIZE)[100:200]
        assert ranged.headers["Content-Range"] == f"bytes 100-199/{SIZE}"
        assert (await client.get(f"/api/iwfcam/recording/{entry.entry_id}/2000-01-01_00-00-00.avi")).status == 404
        traversal = await client.get(f"/api/iwfcam/recording/{entry.entry_id}/..%2Fx.avi")
        assert traversal.status in (400, 404)  # Home Assistant's own path check, or ours
        assert (await client.get(f"/api/iwfcam/recording/nope/{NAME}")).status == 404
        anonymous = await aiohttp_client(hass.http.app)
        assert (await anonymous.get(url)).status == 401  # no login, no signed path


async def test_view_reports_a_failed_download(hass: HomeAssistant, hass_client) -> None:
    async with _camera(hass, sd_download_no_data=True) as (_fake, entry):
        client = await hass_client()
        assert (await client.get(f"/api/iwfcam/recording/{entry.entry_id}/{NAME}")).status == 503


async def test_removing_the_camera_deletes_its_recordings(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        path = await entry.runtime_data.recording_store.async_get(NAME)
        assert path.exists()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not path.exists() and not path.parent.exists()


async def test_cache_size_option_sets_the_quota(hass: HomeAssistant) -> None:
    async with _camera(hass, options={"recording_cache_mb": 250}) as (_fake, entry):
        assert entry.runtime_data.recording_store.cache.quota == 250 * 1024 * 1024
    async with _camera(hass) as (_fake, entry):
        assert entry.runtime_data.recording_store.cache.quota == 1024 * 1024 * 1024


# ------------------------------------------------------------- review fixes (B1)


async def test_parallel_requests_never_exceed_the_quota(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store
        store.cache.quota = 60_000  # room for one ~45 kB recording, not for two
        results = await asyncio.gather(
            store.async_get(SAMPLE_FILES[0][0]), store.async_get(SAMPLE_FILES[1][0]), return_exceptions=True
        )
        failures = [r for r in results if isinstance(r, HomeAssistantError)]
        # One download at a time: the second request is refused at once, so the cache is never over the quota.
        assert len(failures) == 1 and failures[0].translation_key == "sd_download_busy"
        assert store.cache.used() <= store.cache.quota
        assert store._shared.reserved == {}  # every reservation ended


async def test_format_cannot_start_in_the_window_before_a_download_runs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _camera(hass) as (fake, entry):
        store = entry.runtime_data.recording_store
        guard = entry.runtime_data.recordings.format_guard
        original = store._reserve

        def reserve_then_format_starts(part, size) -> None:
            original(part, size)
            # A format takes its lock after the download passed its first check.
            hass.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(guard.lock.acquire()))

        monkeypatch.setattr(store, "_reserve", reserve_then_format_starts)
        with pytest.raises(HomeAssistantError) as err:
            await store.async_get(NAME)
        assert err.value.translation_key == "sd_busy" and fake.download_requests == []
        assert store._shared.reserved == {} and not list((store.cache.root / entry.entry_id).glob("*"))


async def test_a_running_download_of_another_camera_is_never_evicted(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store
        other = store.cache.root / "othercamera" / "2024-01-01_12-00-00.avi.part"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"partial")
        store._shared.reserved[other] = 20_000  # a download of a second camera is running
        store.cache.quota = 80_000
        old = store.cache.root / "othercamera" / "2024-01-02_12-00-00.avi"
        old.write_bytes(bytes(30_000))
        await store.async_get(NAME)  # needs room: the finished file goes, the running download stays
        assert other.exists() and other.read_bytes() == b"partial" and not old.exists()
        store._shared.reserved.pop(other)


async def test_an_unsafe_cache_path_is_refused_cleanly(hass: HomeAssistant, hass_client) -> None:
    outside = Path(hass.config.path("outside.avi"))
    outside.write_bytes(fake_file(NAME, SIZE))

    def plant_link(entry: MockConfigEntry) -> None:
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        folder.mkdir(parents=True)
        (folder / NAME).symlink_to(outside)  # a link inside the cache folder pointing out of it

    try:
        async with _camera(hass, before=plant_link) as (fake, entry):
            store = entry.runtime_data.recording_store
            with pytest.raises(HomeAssistantError) as err:
                await store.async_get(NAME)
            assert err.value.translation_key == "sd_recording_unknown"
            client = await hass_client()
            assert (await client.get(f"/api/iwfcam/recording/{entry.entry_id}/{NAME}")).status == 404
            assert fake.download_requests == [] and store._shared.reserved == {}
    finally:
        outside.unlink(missing_ok=True)


async def test_an_os_error_ends_the_reservation(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store

        def broken(part, size) -> None:
            store._shared.reserved[part] = size  # the reservation was made, then the disk failed
            raise OSError("disk error")

        monkeypatch.setattr(store, "_reserve", broken)
        with pytest.raises(HomeAssistantError) as err:
            await store.async_get(NAME)
        assert err.value.translation_key == "setting_failed" and store._shared.reserved == {}


async def test_stale_partial_files_are_removed_at_setup(hass: HomeAssistant) -> None:
    stale: list[Path] = []

    def leave_partial(entry: MockConfigEntry) -> None:
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        folder.mkdir(parents=True)
        stale.append(folder / "2024-01-01_12-00-00.avi.part")
        stale[0].write_bytes(b"left over from a crash")

    async with _camera(hass, before=leave_partial):
        assert stale and not stale[0].exists()


async def test_truncated_recordings_in_the_cache_are_removed_at_setup(hass: HomeAssistant) -> None:
    """The short downloads of 0.21.0 / 0.21.1 left fragments (and MP4s made from them) in the cache."""
    left: list[Path] = []

    def leave_fragments(entry: MockConfigEntry) -> None:
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        folder.mkdir(parents=True)
        left.extend([folder / NAME, folder / NAME.replace(".avi", ".mp4"), folder / "empty.avi.part"])
        left[0].write_bytes(fake_file(NAME, 3000, riff=SIZE - 8))  # whole file would be SIZE bytes
        left[1].write_bytes(b"mini mp4")
        left[2].write_bytes(b"")

    async with _camera(hass, before=leave_fragments):
        assert left and not any(p.exists() for p in left)


async def test_a_truncated_avi_in_the_cache_is_fetched_again(hass: HomeAssistant) -> None:
    async with _camera(hass) as (fake, entry):
        store = entry.runtime_data.recording_store
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / NAME).write_bytes(fake_file(NAME, 3000, riff=SIZE - 8))  # a fragment appears after setup
        (folder / NAME.replace(".avi", ".mp4")).write_bytes(b"mini mp4")
        path = await store.async_get(NAME)
        assert path.read_bytes() == fake_file(NAME, SIZE)  # the whole recording, not the fragment
        assert fake.download_requests  # it really came from the camera
        assert not (folder / NAME.replace(".avi", ".mp4")).exists()  # the MP4 of the fragment is gone


async def test_a_second_resolve_joins_the_running_download(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_delay=0.01) as (fake, entry):
        store = entry.runtime_data.recording_store
        paths = await asyncio.gather(store.async_get(NAME), store.async_get(NAME), store.async_get(NAME))
        assert paths[0] == paths[1] == paths[2]
        assert len(fake.download_requests) == 51  # one download, not three
        assert store._shared.downloading == set() and not store._tasks


async def test_only_one_recording_is_downloaded_at_a_time(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_delay=0.02) as (fake, entry):
        store = entry.runtime_data.recording_store
        other = SAMPLE_FILES[1][0]
        first = asyncio.ensure_future(store.async_get(NAME))
        await asyncio.sleep(0.1)  # the first download is under way
        assert not first.done()
        with pytest.raises(HomeAssistantError) as err:
            await store.async_get(other)  # refused at once instead of queueing behind the first
        assert err.value.translation_key == "sd_download_busy"
        assert {n for n, _o in fake.download_requests} == {NAME}
        await first
        await store.async_get(other)  # fine once the first is done
        # No empty partial file was left by the refused request.
        assert not list((Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id).glob("*.part"))


async def test_a_download_that_gets_no_data_leaves_no_empty_part_file(hass: HomeAssistant) -> None:
    async with _camera(hass, sd_download_no_data=True) as (_fake, entry):
        store = entry.runtime_data.recording_store
        with pytest.raises(HomeAssistantError):
            await store.async_get(NAME)
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        assert not folder.exists() or list(folder.glob("*")) == []


async def test_a_slow_recording_ends_with_an_error_and_the_next_click_joins_the_download(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    import custom_components.iwfcam.media_source as media_mod

    monkeypatch.setattr(media_mod, "RESOLVE_TIMEOUT", 0.2)
    async with _camera(hass, sd_download_delay=0.02) as (fake, entry):
        source = await async_get_media_source(hass)
        item = _item(hass, f"{entry.entry_id}/{DAY}/{NAME}")
        with pytest.raises(Unresolvable):  # an error message, not an endless spinner
            await source.async_resolve_media(item)
        store = entry.runtime_data.recording_store
        assert NAME in store._tasks  # the download was not abandoned
        monkeypatch.setattr(media_mod, "RESOLVE_TIMEOUT", 60.0)
        play = await source.async_resolve_media(item)  # joins the running download
        assert play.mime_type
        assert len(fake.download_requests) == 51  # still one download


async def test_the_top_level_has_no_identifier_since_ha_2026_12(hass: HomeAssistant) -> None:
    """Home Assistant 2026.12 opens the root with ``identifier=None`` (not ""): browsing and resolving must
    not crash on it."""
    async with _camera(hass) as (_fake, entry):
        source = await async_get_media_source(hass)
        root = await source.async_browse_media(MediaSourceItem(hass, DOMAIN, None, None))
        assert [(c.identifier, c.title) for c in root.children] == [(entry.entry_id, entry.title)]
        for identifier in (None, ""):
            with pytest.raises(Unresolvable):
                await source.async_resolve_media(MediaSourceItem(hass, DOMAIN, identifier, None))


async def test_the_device_page_has_no_link(hass: HomeAssistant) -> None:
    async with _camera(hass) as (_fake, entry):
        from homeassistant.helpers import device_registry as dr

        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, UID)})
        assert device is not None and device.configuration_url is None


async def test_an_old_device_link_is_removed(hass: HomeAssistant) -> None:
    """Versions 0.19.2 - 0.21.0 stored a link that does not work in a browser; the setup clears it."""
    from homeassistant.helpers import device_registry as dr

    def stale_link(entry) -> None:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, UID)},
            configuration_url="homeassistant://navigate/media-browser",
        )

    async with _camera(hass, before=stale_link) as (_fake, _entry):
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, UID)})
        assert device is not None and device.configuration_url is None


# ------------------------------------------------- transcoding to MP4 (ffmpeg is mocked)

MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 8  # starts like an MP4


@pytest.fixture
def ffmpeg(monkeypatch: pytest.MonkeyPatch):
    """A mocked ffmpeg: the binary is "found", running it writes a made-up MP4 and records the command."""
    from custom_components.iwfcam import recording_store as rs

    class Mock:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self.code = 0
            self.available = True

    mock = Mock()

    async def fake_run(self, args: list[str]) -> tuple[int, str]:
        mock.calls.append(args)
        if mock.code == 0:
            Path(args[-1]).write_bytes(MP4_BYTES)  # the output is the last argument
        return mock.code, "" if mock.code == 0 else "Invalid data found"

    monkeypatch.setattr(rs, "find_ffmpeg", lambda hass: "/usr/bin/ffmpeg-mock" if mock.available else None)
    monkeypatch.setattr(rs.IWFCamRecordingStore, "_run_ffmpeg", fake_run)
    return mock


async def test_resolve_transcodes_once_and_plays_mp4(hass: HomeAssistant, ffmpeg) -> None:
    async with _camera(hass) as (fake, entry):
        source = await async_get_media_source(hass)
        identifier = f"{entry.entry_id}/{DAY}/{NAME}"
        play = await source.async_resolve_media(_item(hass, identifier))
        assert play.mime_type == "video/mp4"
        assert play.url == f"/api/iwfcam/recording/{entry.entry_id}/{NAME.replace('.avi', '.mp4')}"
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        assert (folder / NAME.replace(".avi", ".mp4")).read_bytes() == MP4_BYTES
        assert not list(folder.glob("*.part"))
        (command,) = ffmpeg.calls
        assert command[0] == "/usr/bin/ffmpeg-mock" and str(folder / NAME) in command
        for part in ("libx264", "yuv420p", "+faststart", "0:a:0?", "veryfast"):
            assert part in command, part
        # The second resolve reuses the MP4: no new transcode and no new download.
        requests = len(fake.download_requests)
        again = await source.async_resolve_media(_item(hass, identifier))
        assert again.url == play.url and len(ffmpeg.calls) == 1 and len(fake.download_requests) == requests


async def test_concurrent_resolves_share_one_transcode(hass: HomeAssistant, ffmpeg) -> None:
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store
        results = await asyncio.gather(*(store.async_get_playable(NAME) for _ in range(4)))
        assert len({r[0] for r in results}) == 1 and all(r[1] == "video/mp4" for r in results)
        assert len(ffmpeg.calls) == 1


async def test_without_ffmpeg_the_avi_is_delivered_and_logged(
    hass: HomeAssistant, ffmpeg, caplog: pytest.LogCaptureFixture
) -> None:
    ffmpeg.available = False
    async with _camera(hass) as (_fake, entry):
        source = await async_get_media_source(hass)
        play = await source.async_resolve_media(_item(hass, f"{entry.entry_id}/{DAY}/{NAME}"))
        assert play.mime_type == "video/x-msvideo" and play.url.endswith(NAME)
        assert "Playback needs ffmpeg" in caplog.text and "not playable in a browser" in caplog.text
        assert ffmpeg.calls == []


async def test_a_failed_transcode_falls_back_to_the_avi_without_retrying(
    hass: HomeAssistant, ffmpeg, caplog: pytest.LogCaptureFixture
) -> None:
    ffmpeg.code = 1
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store
        path, mime = await store.async_get_playable(NAME)
        assert mime == "video/x-msvideo" and path.name == NAME and "could not transcode" in caplog.text
        folder = Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id
        assert not list(folder.glob("*.mp4*")) and store._shared.reserved == {}
        await store.async_get_playable(NAME)  # not tried again on every play
        assert len(ffmpeg.calls) == 1


async def test_the_view_serves_the_mp4_with_range(hass: HomeAssistant, hass_client, ffmpeg) -> None:
    async with _camera(hass) as (_fake, entry):
        client = await hass_client()
        url = f"/api/iwfcam/recording/{entry.entry_id}/{NAME.replace('.avi', '.mp4')}"
        response = await client.get(url)
        assert response.status == 200 and response.headers["Content-Type"] == "video/mp4"
        assert await response.read() == MP4_BYTES
        ranged = await client.get(url, headers={"Range": "bytes=4-11"})
        assert ranged.status == 206 and await ranged.read() == MP4_BYTES[4:12]
        # The AVI itself is still available under its own name.
        avi = await client.get(f"/api/iwfcam/recording/{entry.entry_id}/{NAME}")
        assert avi.headers["Content-Type"] == "video/x-msvideo" and len(ffmpeg.calls) == 1


async def test_the_view_falls_back_to_the_avi_for_an_mp4_url_without_ffmpeg(
    hass: HomeAssistant, hass_client, ffmpeg
) -> None:
    ffmpeg.available = False
    async with _camera(hass) as (_fake, entry):
        client = await hass_client()
        response = await client.get(f"/api/iwfcam/recording/{entry.entry_id}/{NAME.replace('.avi', '.mp4')}")
        assert response.status == 200 and response.headers["Content-Type"] == "video/x-msvideo"
        assert await response.read() == fake_file(NAME, SIZE)


async def test_the_transcoded_mp4_counts_against_the_quota(hass: HomeAssistant, ffmpeg) -> None:
    async with _camera(hass) as (_fake, entry):
        store = entry.runtime_data.recording_store
        store.cache.quota = 100_000  # room for the AVI of ~45 kB plus its MP4 (~2 kB here), but not for two AVIs
        await store.async_get_playable(NAME)
        mp4 = store.cache.mp4_path(entry.entry_id, NAME)
        assert mp4.exists() and store.cache.used() == SIZE + len(MP4_BYTES)
        await store.async_get_playable(SAMPLE_FILES[1][0])  # the next one evicts the least recently used files
        assert store.cache.used() <= store.cache.quota
        assert store._shared.reserved == {}


async def test_the_command_line_helper(hass: HomeAssistant) -> None:
    from custom_components.iwfcam.recording_store import transcode_args

    args = transcode_args("ffmpeg", Path("/c/in.avi"), Path("/c/out.mp4.part"))
    assert args[:2] == ["ffmpeg", "-nostdin"] and args[-1] == "/c/out.mp4.part"
    assert args[args.index("-i") + 1] == "/c/in.avi" and args[args.index("-f") + 1] == "mp4"


# --------------------------------------------- the list Size is not the length of the file


async def test_download_runs_beyond_the_list_size(hass: HomeAssistant) -> None:
    """Regression of the 1 second clips: the list Size is a fraction of the file; the length is the RIFF size."""
    files = [(NAME, 1796804414, 1796804594, 4_321)]
    async with _camera(hass, sd_files=files, sd_data_sizes={NAME: 200_000}) as (fake, entry):
        path = await entry.runtime_data.recording_store.async_get(NAME)
        assert path.read_bytes() == fake_file(NAME, 200_000)
        assert len(fake.download_requests) == 224  # 200000 / 896 rounded up
        assert entry.runtime_data.recording_store._shared.reserved == {}


async def test_the_real_length_must_fit_the_cache(hass: HomeAssistant) -> None:
    files = [(NAME, 1796804414, 1796804594, 4_321)]
    async with _camera(hass, sd_files=files, sd_data_sizes={NAME: 200_000}) as (_fake, entry):
        store = entry.runtime_data.recording_store
        store.cache.quota = 100_000  # the list Size would fit, the real file does not
        with pytest.raises(HomeAssistantError) as err:
            await store.async_get(NAME)
        assert err.value.translation_key == "sd_cache_full"
        assert not list((Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id).glob("*"))
        assert store._shared.reserved == {}


async def test_an_endless_camera_is_stopped_and_leaves_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_mod, "DOWNLOAD_MAX_BYTES", 30_000)
    files = [(NAME, 1796804414, 1796804594, 4_321)]
    cfg = {"sd_files": files, "sd_data_sizes": {NAME: 5_000}, "sd_download_riff": 0, "sd_download_endless": True}
    async with _camera(hass, **cfg) as (_fake, entry):
        with pytest.raises(HomeAssistantError) as err:
            await entry.runtime_data.recording_store.async_get(NAME)
        assert err.value.translation_key == "sd_download_too_large"
        assert not list((Path(hass.config.path(RECORDINGS_DIR)) / entry.entry_id).glob("*"))
