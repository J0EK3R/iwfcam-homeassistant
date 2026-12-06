"""The loopback RTSP server: handshake, limits, isolation and failure handling."""

from __future__ import annotations

import asyncio
import shutil
import socket
import struct

import pytest

from custom_components.iwfcam.protocol.subscription import AudioItem, MediaSubscription, VideoItem
from custom_components.iwfcam.stream import rtsp as rtsp_mod
from custom_components.iwfcam.stream.rtsp import RtspServer

from .fakecam import build_adpcm_block, build_test_jpeg

TOKEN_A = "a" * 32
TOKEN_B = "b" * 32


class FakeSource:
    """Stands in for a camera client: hands out subscriptions the test can feed."""

    def __init__(self) -> None:
        self.subs: list[MediaSubscription] = []
        self.subscribed = 0  # how many subscriptions were ever handed out
        self.error: Exception | None = None  # raised by the next subscribe call

    def _release(self, sub: MediaSubscription) -> None:
        """Like the real client: releasing twice is harmless."""
        if sub in self.subs:
            self.subs.remove(sub)

    async def async_subscribe_media(self, audio: bool = True) -> MediaSubscription:
        if self.error is not None:
            raise self.error
        sub = MediaSubscription(audio, self._release)
        self.subs.append(sub)
        self.subscribed += 1
        return sub

    def feed(self, frames: int = 1, jpeg: bytes | None = None, start_ms: int = 1000) -> None:
        """Publish ``frames`` video frames and one audio block to every subscription."""
        for i in range(frames):
            for sub in list(self.subs):
                sub.publish(VideoItem(start_ms + 40 * i, jpeg or build_test_jpeg(), 640, 480))
        for sub in list(self.subs):
            sub.publish(AudioItem(start_ms, build_adpcm_block(3)))


class RtspClient:
    """A tiny RTSP test client (TCP interleaved only)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, port: int) -> None:
        self.reader, self.writer, self.port = reader, writer, port
        self.cseq = 0

    @classmethod
    async def connect(cls, port: int) -> RtspClient:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        return cls(reader, writer, port)

    def url(self, token: str, suffix: str = "") -> str:
        return f"rtsp://127.0.0.1:{self.port}/{token}{suffix}"

    async def request(self, method: str, url: str, **headers: str) -> tuple[int, dict[str, str], str]:
        self.cseq += 1
        extra = [f"{k.replace('_', '-')}: {v}" for k, v in headers.items()]
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self.cseq}", *extra]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await self.writer.drain()
        while True:  # media frames may be interleaved with the response: skip them
            first = await asyncio.wait_for(self.reader.readexactly(1), 5)
            if first != b"$":
                break
            _, length = struct.unpack(">BH", await self.reader.readexactly(3))
            await self.reader.readexactly(length)
        head = (first + await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), 5)).decode()
        status_line, *rest = head.strip().split("\r\n")
        hdrs = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in rest)}
        body = ""
        if "content-length" in hdrs:
            body = (await self.reader.readexactly(int(hdrs["content-length"]))).decode()
        return int(status_line.split()[1]), hdrs, body

    async def play(self, token: str, audio: bool = True) -> None:
        """DESCRIBE, SETUP the tracks and PLAY."""
        assert (await self.request("DESCRIBE", self.url(token)))[0] == 200
        status, hdrs, _ = await self.request(
            "SETUP", self.url(token, "/trackID=0"), Transport="RTP/AVP/TCP;unicast;interleaved=0-1"
        )
        assert status == 200 and "interleaved=0-1" in hdrs["transport"]
        if audio:
            assert (await self.request(
                "SETUP", self.url(token, "/trackID=1"), Transport="RTP/AVP/TCP;unicast;interleaved=2-3",
                Session=hdrs["session"].split(";")[0],
            ))[0] == 200
        assert (await self.request("PLAY", self.url(token), Session=hdrs["session"].split(";")[0]))[0] == 200

    async def frame(self, timeout: float = 5) -> tuple[int, bytes]:
        """Next interleaved frame: (channel, RTP packet)."""
        head = await asyncio.wait_for(self.reader.readexactly(4), timeout)
        assert head[0:1] == b"$"
        channel, length = struct.unpack(">BH", head[1:])
        return channel, await asyncio.wait_for(self.reader.readexactly(length), timeout)

    async def video_timestamp(self) -> int:
        """RTP time stamp of the next complete video frame (reads up to its marker packet)."""
        while True:
            channel, packet = await self.frame()
            if channel == 0 and packet[1] & 0x80:
                return struct.unpack(">I", packet[4:8])[0]

    async def close(self) -> None:
        self.writer.close()
        await asyncio.sleep(0)


@pytest.fixture
async def server():
    srv = RtspServer()
    await srv.async_start()
    yield srv
    await srv.async_stop()


@pytest.fixture
def source(server: RtspServer) -> FakeSource:
    src = FakeSource()
    server.register(TOKEN_A, src)
    return src


async def _eventually(condition, timeout: float = 3.0) -> None:
    """Wait until condition() holds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def test_server_url_and_loopback_binding(server: RtspServer) -> None:
    assert server.url_for(TOKEN_A) == f"rtsp://127.0.0.1:{server.port}/{TOKEN_A}"
    assert server._server.sockets[0].getsockname()[0] == "127.0.0.1"


async def test_full_handshake_and_media(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    status, hdrs, _ = await c.request("OPTIONS", c.url(TOKEN_A))
    assert status == 200 and "PLAY" in hdrs["public"]
    status, hdrs, sdp = await c.request("DESCRIBE", c.url(TOKEN_A))
    assert status == 200 and hdrs["content-type"] == "application/sdp"
    assert "m=video 0 RTP/AVP 26" in sdp and "a=rtpmap:0 PCMU/8000" in sdp
    await c.play(TOKEN_A)
    await _eventually(lambda: source.subs)
    source.feed(2)
    seen = {}
    for _ in range(40):
        channel, packet = await c.frame()
        seen.setdefault(channel, packet[1] & 0x7F)
        if len(seen) == 2:
            break
    assert seen == {0: 26, 2: 0}  # RTP/JPEG on channel 0, PCMU on channel 2
    status, _, _ = await c.request("GET_PARAMETER", c.url(TOKEN_A))  # keep-alive between media frames
    assert status == 200
    await c.close()


async def test_teardown_releases_subscription(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    await c.play(TOKEN_A)
    await _eventually(lambda: source.subs)
    c.writer.write(f"TEARDOWN {c.url(TOKEN_A)} RTSP/1.0\r\nCSeq: 99\r\n\r\n".encode())
    await _eventually(lambda: not source.subs)
    await c.close()


async def test_connection_drop_releases_subscription(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    await c.play(TOKEN_A)
    await _eventually(lambda: source.subs)
    await c.close()
    await _eventually(lambda: not source.subs)


@pytest.mark.parametrize("path", ["", "wrong", "a" * 31, TOKEN_A + "0", "../" + TOKEN_A])
async def test_unknown_path_is_404(server: RtspServer, source: FakeSource, path: str) -> None:
    c = await RtspClient.connect(server.port)
    status, _, _ = await c.request("DESCRIBE", f"rtsp://127.0.0.1:{server.port}/{path}")
    assert status == 404
    assert source.subscribed == 0
    await c.close()


async def test_udp_transport_is_refused(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    status, _, _ = await c.request(
        "SETUP", c.url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP;unicast;client_port=5000-5001"
    )
    assert status == 461
    await c.close()


async def test_play_without_setup_is_455(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    assert (await c.request("PLAY", c.url(TOKEN_A)))[0] == 455
    assert (await c.request("PAUSE", c.url(TOKEN_A)))[0] == 455
    await c.close()


async def test_oversized_request_closes_connection(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    c.writer.write(b"OPTIONS rtsp://127.0.0.1/x RTSP/1.0\r\nX-Junk: " + b"a" * 20000 + b"\r\n\r\n")
    assert await asyncio.wait_for(c.reader.read(), 3) == b""  # closed without an answer
    await c.close()


async def test_garbage_closes_connection(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    c.writer.write(b"HELLO\r\n\r\n")
    assert await asyncio.wait_for(c.reader.read(), 3) == b""
    await c.close()


async def test_idle_connection_is_closed(
    server: RtspServer, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rtsp_mod, "CLIENT_TIMEOUT", 0.2)
    c = await RtspClient.connect(server.port)
    assert await asyncio.wait_for(c.reader.read(), 3) == b""
    await c.close()


async def test_fifth_client_of_one_camera_is_refused(server: RtspServer, source: FakeSource) -> None:
    clients = [await RtspClient.connect(server.port) for _ in range(5)]
    for c in clients[:4]:
        status, _, _ = await c.request("SETUP", c.url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP/TCP;interleaved=0-1")
        assert status == 200
    status, _, _ = await clients[4].request(
        "SETUP", clients[4].url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP/TCP;interleaved=0-1"
    )
    assert status == 453
    # A slot becomes free again when a client leaves.
    await clients[0].close()
    await _eventually(lambda: server._clients[TOKEN_A] == 3)
    other = await RtspClient.connect(server.port)
    status, _, _ = await other.request(
        "SETUP", other.url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP/TCP;interleaved=0-1"
    )
    assert status == 200
    for c in [*clients[1:], other]:
        await c.close()


async def test_total_client_limit(server: RtspServer, source: FakeSource, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rtsp_mod, "MAX_CLIENTS", 2)
    held = [await RtspClient.connect(server.port) for _ in range(2)]
    for c in held:
        assert (await c.request("OPTIONS", c.url(TOKEN_A)))[0] == 200
    extra = await RtspClient.connect(server.port)
    assert await asyncio.wait_for(extra.reader.read(), 3) == b""
    for c in [*held, extra]:
        await c.close()


async def test_non_loopback_peer_is_closed(server: RtspServer) -> None:
    class FakeWriter:
        closed = False

        def get_extra_info(self, name):
            return ("192.0.2.7", 4000)

        def close(self):
            self.closed = True

    writer = FakeWriter()
    await server._handle(asyncio.StreamReader(), writer)  # returns at once
    assert writer.closed


async def test_two_cameras_have_separate_media(server: RtspServer, source: FakeSource) -> None:
    other = FakeSource()
    server.register(TOKEN_B, other)
    c1, c2 = await RtspClient.connect(server.port), await RtspClient.connect(server.port)
    await c1.play(TOKEN_A, audio=False)
    await c2.play(TOKEN_B, audio=False)
    await _eventually(lambda: source.subs and other.subs)
    source.feed(1, jpeg=build_test_jpeg(width=640, height=480))
    other.feed(1, jpeg=build_test_jpeg(width=320, height=240))
    _, p1 = await c1.frame()
    _, p2 = await c2.frame()
    assert (p1[12 + 6], p1[12 + 7]) == (80, 60)  # width/8, height/8 of camera A
    assert (p2[12 + 6], p2[12 + 7]) == (40, 30)  # camera B
    await c1.close()
    await c2.close()


async def test_play_with_unreachable_camera_is_503(server: RtspServer, source: FakeSource) -> None:
    source.error = ConnectionError("camera offline")
    c = await RtspClient.connect(server.port)
    await c.request("DESCRIBE", c.url(TOKEN_A))
    await c.request("SETUP", c.url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP/TCP;interleaved=0-1")
    assert (await c.request("PLAY", c.url(TOKEN_A)))[0] == 503
    await c.close()


async def test_unregistered_camera_ends_stream(server: RtspServer, source: FakeSource) -> None:
    c = await RtspClient.connect(server.port)
    await c.play(TOKEN_A)
    await _eventually(lambda: source.subs)
    server.unregister(TOKEN_A)
    assert (await c.request("DESCRIBE", c.url(TOKEN_A)))[0] == 404
    await c.close()


async def test_session_loss_is_survived_with_monotonic_timestamps(
    server: RtspServer, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rtsp_mod, "RESUBSCRIBE_PAUSES", (0.05,))
    c = await RtspClient.connect(server.port)
    await c.play(TOKEN_A, audio=False)
    await _eventually(lambda: source.subs)
    source.feed(1, start_ms=500_000)
    t1 = await c.video_timestamp()
    source.subs[0].fail(ConnectionError("camera session ended"))
    await _eventually(lambda: source.subscribed == 2 and source.subs)
    source.feed(1, start_ms=10)  # the camera clock restarted
    t2 = await c.video_timestamp()
    assert (t2 - t1) & 0xFFFFFFFF < 0x80000000 and t2 != t1  # moved forward
    await c.close()


async def test_stalled_client_is_dropped_and_others_keep_playing(
    server: RtspServer, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rtsp_mod, "WRITE_TIMEOUT", 0.3)
    # A client with a tiny receive buffer that never reads.
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", server.port))
    stalled = RtspClient(*await asyncio.open_connection(sock=sock), server.port)
    await stalled.play(TOKEN_A, audio=False)
    good = await RtspClient.connect(server.port)
    await good.play(TOKEN_A, audio=False)
    await _eventually(lambda: len(source.subs) == 2)
    big = build_test_jpeg(scan=bytes(i % 250 for i in range(200_000)))

    async def reader() -> int:
        count = 0
        while True:
            await good.frame()
            count += 1

    task = asyncio.create_task(reader())
    try:
        async with asyncio.timeout(15):
            while len(source.subs) == 2:  # the stalled client's subscription is released when it is dropped
                source.feed(1, jpeg=big)
                await asyncio.sleep(0.02)
    finally:
        task.cancel()
    assert len(source.subs) == 1  # only the healthy client is left
    await good.close()
    await stalled.close()


async def test_slow_consumer_never_blocks_the_publisher() -> None:
    sub = MediaSubscription(True, lambda s: None)
    for i in range(500):  # nobody reads
        sub.publish(VideoItem(i, b"x", 8, 8))
        sub.publish(AudioItem(i, b"y"))
    assert sub.dropped == (500 - 4) + (500 - 32)
    first = await sub.get()
    assert isinstance(first, AudioItem) and first.timestamp_ms == 500 - 32  # oldest were dropped


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_ffmpeg_can_play_the_stream(server: RtspServer, source: FakeSource) -> None:
    """Optional: a real ffmpeg sees MJPEG video and PCMU audio and decodes without errors."""
    jpeg = build_test_jpeg()  # synthetic scan data: ffmpeg may complain about it, but it must open both streams

    async def pump() -> None:
        ms = 1000
        while True:
            source.feed(1, jpeg=jpeg, start_ms=ms)
            ms += 40
            await asyncio.sleep(0.04)

    feeder = asyncio.create_task(pump())
    try:
        proc = await asyncio.create_subprocess_exec(
            shutil.which("ffmpeg"), "-hide_banner", "-rtsp_transport", "tcp", "-i", f"{server.url_for(TOKEN_A)}",
            "-t", "1", "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), 20)
    finally:
        feeder.cancel()
    text = stderr.decode()
    assert "Video: mjpeg" in text and "Audio: pcm_mulaw" in text


async def test_reset_right_after_play_does_not_leak_the_subscription(
    server: RtspServer, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection breaks while the PLAY reply is written, after the subscription exists."""
    original = server._reply

    async def failing_reply(conn, cseq, status, *args, **kwargs):
        if conn.pump is not None:  # only the PLAY reply comes after the pump was created
            raise ConnectionResetError
        return await original(conn, cseq, status, *args, **kwargs)

    monkeypatch.setattr(server, "_reply", failing_reply)
    c = await RtspClient.connect(server.port)
    await c.request("SETUP", c.url(TOKEN_A, "/trackID=0"), Transport="RTP/AVP/TCP;interleaved=0-1")
    c.writer.write(f"PLAY {c.url(TOKEN_A)} RTSP/1.0\r\nCSeq: 9\r\n\r\n".encode())
    await _eventually(lambda: source.subscribed == 1)
    await asyncio.sleep(0.2)
    assert not source.subs  # released by the connection, although the pump never ran
    await c.close()


async def test_non_ascii_content_length_closes_quietly(
    server: RtspServer, source: FakeSource, caplog: pytest.LogCaptureFixture
) -> None:
    c = await RtspClient.connect(server.port)
    c.writer.write(b"OPTIONS rtsp://127.0.0.1/x RTSP/1.0\r\nCSeq: 1\r\nContent-Length: \xb2\r\n\r\n")
    status_line = await asyncio.wait_for(c.reader.readline(), 3)  # treated as no body: answered normally
    assert b"200" in status_line
    await c.close()
    await asyncio.sleep(0.1)
    assert "Unhandled exception" not in caplog.text
