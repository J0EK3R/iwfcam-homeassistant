"""Fakes shared by the playback tests: a mocked ffmpeg process and the fixture that installs it."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from custom_components.iwfcam import playback as playback_mod


class FakeStdin:
    """The stdin of the mocked ffmpeg: every picture written makes it "produce" a little MP4."""

    def __init__(self, proc: FakeProcess) -> None:
        self._proc = proc

    def write(self, data: bytes) -> None:
        self._proc.written.append(data)
        if not self._proc.silent:
            self._proc.stdout.feed_data(b"MP4-FRAGMENT")

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self._proc.stdin_closed = True
        self._proc.finish(0)


class FakeProcess:
    """A mocked ``asyncio.subprocess.Process``: stdout is fed by what is written to stdin."""

    def __init__(self, *, silent: bool = False, dies_at_start: bool = False) -> None:
        self.silent = silent  # never produces output
        self.stdin = FakeStdin(self)
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None
        self.killed = False
        self.stdin_closed = False
        self.written: list[bytes] = []
        self._done = asyncio.Event()
        if dies_at_start:
            self.stderr.feed_data(b"Invalid data found when processing input")
            self.finish(1)

    def finish(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode or 0


class FfmpegMock:
    """What the tests configure and look at."""

    def __init__(self) -> None:
        self.available = True
        self.procs: list[FakeProcess] = []
        self.commands: list[list[str]] = []
        self.silent = False
        self.dies_at_start = False


@pytest.fixture
def ffmpeg_proc(monkeypatch: pytest.MonkeyPatch) -> Iterator[FfmpegMock]:
    """ffmpeg is "found" for the playback manager and starting it creates a :class:`FakeProcess`."""
    mock = FfmpegMock()

    async def fake_exec(*args, **_kwargs) -> FakeProcess:
        proc = FakeProcess(silent=mock.silent, dies_at_start=mock.dies_at_start)
        mock.procs.append(proc)
        mock.commands.append(list(args))
        return proc

    monkeypatch.setattr(playback_mod, "find_ffmpeg", lambda hass: "/usr/bin/ffmpeg-mock" if mock.available else None)
    monkeypatch.setattr(playback_mod.asyncio, "create_subprocess_exec", fake_exec)
    yield mock
