"""Tests of the recording cache: quota eviction, safe names and removal."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from custom_components.iwfcam.recording_store import CacheFullError, RecordingCache


def _put(cache: RecordingCache, entry: str, name: str, size: int, age: int) -> Path:
    """Create a cached file of ``size`` bytes whose last use was ``age`` seconds after the epoch."""
    path = cache.path(entry, name.removesuffix(".part"))  # partial files share the validated name
    path = path.with_name(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(size))
    os.utime(path, (age, age))
    return path


def test_oldest_used_files_are_evicted_first(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    old = _put(cache, "e1", "2026-01-01_00-00-00.avi", 400, 100)
    mid = _put(cache, "e2", "2026-01-02_00-00-00.avi", 400, 200)
    cache.make_room(300)  # 800 + 300 > 1000: the oldest goes
    assert not old.exists() and mid.exists()
    cache.make_room(900)  # now everything must go
    assert not mid.exists() and cache.used() == 0


def test_lookup_marks_a_file_as_recently_used(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    a = _put(cache, "e1", "a.avi", 400, 100)
    b = _put(cache, "e1", "b.avi", 400, 200)
    assert cache.lookup("e1", "a.avi", 400) == a  # a is now the most recently used
    cache.make_room(300)
    assert a.exists() and not b.exists()
    assert cache.lookup("e1", "a.avi", 399) is None  # a wrong size is not a hit
    assert cache.lookup("e1", "missing.avi", 1) is None


def test_partial_files_go_first_and_running_downloads_stay(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    done = _put(cache, "e1", "a.avi", 300, 100)
    stale = _put(cache, "e1", "b.avi.part", 300, 900)  # newer, but a leftover of a failed download
    running = _put(cache, "e1", "c.avi.part", 300, 50)
    cache.make_room(200, reserved={running: 300})
    assert not stale.exists() and done.exists() and running.exists()
    cache.make_room(500, reserved={running: 300})  # the running download is never evicted
    assert running.exists() and not done.exists()


def test_a_recording_larger_than_the_quota_is_refused(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    kept = _put(cache, "e1", "a.avi", 500, 100)
    with pytest.raises(CacheFullError):
        cache.make_room(1001)
    assert kept.exists()  # nothing was deleted for a request that cannot fit anyway


@pytest.mark.parametrize(
    "name",
    ["../x.avi", "..\\x.avi", "/etc/passwd.avi", "a/b.avi", "a.avi\x00", "x.mp4", ""]
    + [".avi", "a" * 40 + ".avi", "a b.avi"],
)
def test_unsafe_names_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        RecordingCache(tmp_path, 1000).path("e1", name)


def test_unsafe_entry_ids_are_refused(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    for entry in ("..", "a/b", "", "a.b"):
        with pytest.raises(ValueError):
            cache.path(entry, "a.avi")
    cache.remove_entry("..")  # must not touch anything outside the root
    assert tmp_path.exists()


def test_removing_a_camera_deletes_its_recordings_only(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 10_000)
    gone = _put(cache, "e1", "a.avi", 100, 100)
    kept = _put(cache, "e2", "a.avi", 100, 100)
    cache.remove_entry("e1")
    assert not gone.exists() and not gone.parent.exists() and kept.exists()


def test_reservations_count_with_their_full_size(tmp_path: Path) -> None:
    """Running downloads are partial files that grow: only their final size protects the quota."""
    cache = RecordingCache(tmp_path, 1000)
    first = _put(cache, "e1", "a.avi.part", 0, 100)  # nothing written yet, 600 bytes reserved
    cache.make_room(300, reserved={first: 600})  # 600 + 300 fit
    with pytest.raises(CacheFullError):
        cache.make_room(500, reserved={first: 600})  # 600 + 500 do not, however empty the file is
    done = _put(cache, "e2", "b.avi", 300, 50)
    cache.make_room(100, reserved={first: 600})  # 600 + 300 + 100 fit exactly
    assert done.exists()
    cache.make_room(200, reserved={first: 600})  # one more byte of need pushes the oldest file out
    assert not done.exists() and first.exists()


def test_stale_partial_files_are_removed_but_running_ones_stay(tmp_path: Path) -> None:
    cache = RecordingCache(tmp_path, 1000)
    stale = _put(cache, "e1", "a.avi.part", 10, 100)
    running = _put(cache, "e1", "b.avi.part", 10, 100)
    done = _put(cache, "e1", "c.avi", 10, 100)
    cache.remove_stale_parts("e1", {running: 10})
    assert not stale.exists() and running.exists() and done.exists()
