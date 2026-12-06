"""Minimal RTSP server for go2rtc / ffmpeg (loopback by default).

It serves the live media of the cameras as RTP/JPEG (payload type 26) and PCMU
(payload type 0) over RTSP with interleaved TCP transport, which is all that
go2rtc and ffmpeg need. Security by design:

* by default the listening socket is bound to ``127.0.0.1`` and peers that are
  not loopback are closed at once; an :class:`~.access.AccessPolicy` widens
  this for an external go2rtc (allowed networks, Basic / Digest login),
* a peer outside the allowed networks is closed before a single byte is read,
* with a login required every request except ``OPTIONS`` is answered with
  ``401`` first (also for unknown paths, so a path is never revealed to a
  client without credentials); repeated failures ban the peer address,
* every camera has its own path (a random token, 128 bit); an unknown path gets a
  ``404`` after a constant time comparison with all paths,
* requests are size and time limited, writes have a timeout, the number of
  clients is limited per camera and in total,
* the server is one way: nothing a client sends reaches the camera.

A camera is registered as a :class:`MediaSource` (the client of the camera). The
session is only opened when a client sends ``PLAY`` and is released again when
the connection ends.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from ..const import AUTH_DIGEST, AUTH_NONE
from ..protocol.audio import ADPCMBlockError, adpcm_block_to_pcmu
from ..protocol.subscription import AudioItem, MediaSubscription, VideoItem
from .access import (
    LOOPBACK_NETWORKS,
    AccessPolicy,
    AuthThrottle,
    challenge,
    is_authorized,
    new_nonce,
    unwrap_peer,
)
from .rtp import PcmuPacketizer, RtpJpegPacketizer, UnsupportedJpegError, parse_jpeg
from .timeline import StreamTimeline

_LOGGER = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 8 * 1024  # request line and headers
HEADER_TIMEOUT = 5.0  # seconds to receive the rest of a request once it started
CLIENT_TIMEOUT = 60.0  # a connection without any data for this long is closed
WRITE_TIMEOUT = 2.0  # a client that does not accept data for this long is dropped
PLAY_TIMEOUT = 15.0  # how long opening the camera session may take
PLAY_REPLY_WAIT = 2.0  # PLAY is answered after this long even if the cold camera session is not open yet
MAX_CLIENTS_PER_CAMERA = 4
MAX_CLIENTS = 16
RESUBSCRIBE_PAUSES = (1.0, 2.0, 5.0, 10.0, 30.0)  # waits after a lost camera session
AUTH_FAILURE_DELAY = 1.0  # a wrong login is answered this much later (slows guessing down)
WARN_EVERY = 100  # a repeated problem (bad JPEG) is logged for every n-th occurrence

_VIDEO_TRACK, _AUDIO_TRACK = 0, 1
_TRANSPORT_RE = re.compile(r"interleaved=(\d+)-(\d+)")
_PUBLIC_METHODS = "OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, SET_PARAMETER, TEARDOWN"
_STATUS_TEXT = {
    200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
    454: "Session Not Found",
    455: "Method Not Valid in This State", 453: "Not Enough Bandwidth", 461: "Unsupported Transport",
    503: "Service Unavailable",
}


class MediaSource(Protocol):
    """What the server needs from a camera: the client's media subscription."""

    async def async_subscribe_media(self, audio: bool = True) -> MediaSubscription:
        """Open (or join) the camera session and subscribe to its media."""


class _RequestError(Exception):
    """A request that must be answered with an error status (or closes the connection)."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


@dataclass(slots=True)
class _Request:
    """A parsed RTSP request."""

    method: str
    url: str
    headers: dict[str, str]


@dataclass(slots=True)
class _Connection:
    """State of one client connection."""

    writer: asyncio.StreamWriter
    token: str | None = None
    peer: str = ""  # address of the client (for the failed login throttle)
    nonce: str = field(default_factory=new_nonce)  # Digest nonce, valid for this connection only
    session_id: str = field(default_factory=lambda: secrets.token_hex(6))
    channels: dict[int, int] = field(default_factory=dict)  # track -> interleaved RTP channel
    playing: bool = False
    pump: asyncio.Task | None = None
    sub: MediaSubscription | None = None  # current camera subscription; closed by _release in any case


class RtspServer:
    """An RTSP server. Default: the loopback server shared by Home Assistant (ephemeral port, no login).

    An external listener is a second instance with a fixed port and a policy.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        policy: AccessPolicy | None = None,
        *,
        max_clients: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._host = host
        self._wanted_port = port
        self._policy = policy or AccessPolicy(LOOPBACK_NETWORKS, AUTH_NONE)
        self._max_clients = max_clients  # None: the module limit MAX_CLIENTS
        self._throttle = AuthThrottle(clock)
        self._server: asyncio.Server | None = None
        self._sources: dict[str, MediaSource] = {}
        self._clients: dict[str, int] = {}  # path -> connected clients
        self._total = 0
        self.port = 0

    async def async_start(self) -> None:
        """Listen on the configured address (port 0 = ephemeral); raises OSError when that is impossible."""
        if self._server is None:
            self._server = await asyncio.start_server(
                self._handle, self._host, self._wanted_port, reuse_address=True
            )
            self.port = self._server.sockets[0].getsockname()[1]
            _LOGGER.debug("RTSP server listening on %s:%d", self._host, self.port)

    async def async_stop(self) -> None:
        """Stop listening and close all clients."""
        if self._server is not None:
            self._server.close()
            self._server.close_clients()  # Python 3.13: otherwise wait_closed waits for idle clients
            await self._server.wait_closed()
            self._server = None
            self.port = 0

    @property
    def running(self) -> bool:
        """True while the server listens."""
        return self._server is not None

    @property
    def client_count(self) -> int:
        """Number of connected clients."""
        return self._total

    def register(self, token: str, source: MediaSource) -> None:
        """Serve the camera under the path ``/<token>`` (any path string for an external listener)."""
        self._sources[token] = source

    def unregister(self, token: str) -> None:
        """Stop serving a camera (running clients end with their next media error)."""
        self._sources.pop(token, None)

    def url_for(self, token: str) -> str:
        """RTSP URL of a registered camera (contains the secret token)."""
        return f"rtsp://{self._host}:{self.port}/{token}"

    def _lookup(self, path_token: str) -> str | None:
        """Registered token equal to ``path_token`` (compares against every token)."""
        found = None
        for token in self._sources:
            if secrets.compare_digest(token.encode(), path_token.encode()):
                found = token
        return found

    # ------------------------------------------------------------ connection

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one client connection until it ends."""
        addr = self._admit(writer.get_extra_info("peername"))
        if addr is None:
            writer.close()  # nothing is read from a peer that is not admitted
            return
        self._total += 1
        conn = _Connection(writer, peer=str(addr))
        try:
            while True:
                request = await self._read_request(reader)
                if request is None:
                    break
                if not await self._dispatch(conn, request):
                    break
        except (TimeoutError, ConnectionError, asyncio.IncompleteReadError, _RequestError, ValueError):
            pass  # idle, gone or garbage: just close
        finally:
            self._total -= 1
            await self._release(conn)
            writer.close()

    def _admit(self, peername: tuple | None) -> str | None:
        """Peer address when the connection may be served, else None (decided before anything is read)."""
        addr = unwrap_peer(peername[0]) if peername else None
        if addr is None or not self._policy.allows(addr):
            if addr is not None and self._throttle.should_log(str(addr)):
                _LOGGER.warning("rejected connection from %s (address not allowed)", addr)
            return None
        if self._throttle.banned(str(addr)) or self._total >= (self._max_clients or MAX_CLIENTS):
            return None
        return str(addr)

    async def _read_request(self, reader: asyncio.StreamReader) -> _Request | None:
        """Read one request; skips interleaved RTCP frames (``$``) of the client."""
        first = await asyncio.wait_for(reader.readexactly(1), CLIENT_TIMEOUT)
        while first == b"$":
            _channel, length = struct.unpack(">BH", await asyncio.wait_for(reader.readexactly(3), HEADER_TIMEOUT))
            await asyncio.wait_for(reader.readexactly(length), HEADER_TIMEOUT)
            first = await asyncio.wait_for(reader.readexactly(1), CLIENT_TIMEOUT)
        rest = await asyncio.wait_for(self._read_head(reader, first), HEADER_TIMEOUT)
        lines = rest.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("RTSP/"):
            raise _RequestError(400)
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name:
                headers[name.strip().lower()] = value.strip()
        raw_length = headers.get("content-length", "0")
        # isascii: str.isdigit() accepts characters such as superscripts that int() rejects
        length = int(raw_length) if raw_length.isascii() and raw_length.isdigit() else 0
        if length:
            if length > MAX_REQUEST_BYTES:
                raise _RequestError(400)
            await asyncio.wait_for(reader.readexactly(length), HEADER_TIMEOUT)  # bodies are ignored
        return _Request(parts[0].upper(), parts[1], headers)

    @staticmethod
    async def _read_head(reader: asyncio.StreamReader, first: bytes) -> bytes:
        """Read up to the blank line that ends the headers (size limited)."""
        data = bytearray(first)
        while not data.endswith(b"\r\n\r\n"):
            if len(data) > MAX_REQUEST_BYTES:
                raise _RequestError(400)
            data += await reader.readexactly(1)
        return bytes(data[:-4])

    # --------------------------------------------------------------- methods

    async def _dispatch(self, conn: _Connection, req: _Request) -> bool:
        """Answer one request; False closes the connection."""
        cseq = req.headers.get("cseq", "0")
        if req.method == "OPTIONS":  # probes need no login and reveal nothing
            await self._reply(conn, cseq, 200, {"Public": _PUBLIC_METHODS})
            return True
        if not await self._authorize(conn, req, cseq):
            return not self._throttle.banned(conn.peer)  # a freshly banned peer is disconnected
        token = self._token_of(req.url)
        if token is None:
            await self._reply(conn, cseq, 404)
            return True
        if conn.token is not None and conn.token != token:
            await self._reply(conn, cseq, 400)
            return False
        handler = {
            "DESCRIBE": self._describe, "SETUP": self._setup, "PLAY": self._play, "PAUSE": self._pause,
            "GET_PARAMETER": self._keepalive, "SET_PARAMETER": self._keepalive, "TEARDOWN": self._teardown,
        }.get(req.method)
        if handler is None:
            await self._reply(conn, cseq, 405)
            return True
        return await handler(conn, req, token, cseq)

    async def _authorize(self, conn: _Connection, req: _Request, cseq: str) -> bool:
        """Check the login of a request; answers ``401`` with a challenge when it is missing or wrong."""
        header = req.headers.get("authorization")
        if is_authorized(header, req.method, conn.nonce, self._policy):
            return True
        if header and not self._is_stale(header, conn):
            # Credentials for our current nonce are wrong (a first request without them is normal).
            self._throttle.failure(conn.peer)
            await asyncio.sleep(AUTH_FAILURE_DELAY)
        await self._reply(conn, cseq, 401, {"WWW-Authenticate": challenge(self._policy.auth, conn.nonce)})
        return False

    def _is_stale(self, header: str, conn: _Connection) -> bool:
        """True for a Digest header computed for another nonce, e.g. a cached challenge of an older connection.

        That is no guessing: the client just gets a fresh challenge, without delay and without a ban strike.
        """
        if self._policy.auth != AUTH_DIGEST or not header.lower().startswith("digest "):
            return False
        match = re.search(r'nonce\s*=\s*"?([^",\s]*)', header, re.IGNORECASE)
        return match is None or match.group(1) != conn.nonce

    def _token_of(self, url: str) -> str | None:
        """Registered token addressed by a request URL, None for an unknown path."""
        match = re.match(r"rtsp://[^/]+/([^/?#]*)", url)
        return self._lookup(match.group(1)) if match else None

    async def _describe(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """DESCRIBE: the SDP with the video and the audio track."""
        base = req.url.split("?")[0].rstrip("/") + "/"
        sdp = "\r\n".join([
            "v=0", "o=- 0 0 IN IP4 127.0.0.1", "s=iWFCam", "c=IN IP4 0.0.0.0", "t=0 0",
            "m=video 0 RTP/AVP 26", f"a=control:trackID={_VIDEO_TRACK}",
            "m=audio 0 RTP/AVP 0", "a=rtpmap:0 PCMU/8000", f"a=control:trackID={_AUDIO_TRACK}", "",
        ])
        await self._reply(conn, cseq, 200, {"Content-Base": base, "Content-Type": "application/sdp"}, sdp)
        return True

    async def _setup(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """SETUP: only TCP interleaved; the client picks the channels."""
        transport = req.headers.get("transport", "")
        match = _TRANSPORT_RE.search(transport)
        track = re.search(r"trackID=(\d+)", req.url)
        if "RTP/AVP/TCP" not in transport or not match:
            await self._reply(conn, cseq, 461)  # UDP is not offered: the client retries with TCP
            return True
        if track is None or int(track.group(1)) not in (_VIDEO_TRACK, _AUDIO_TRACK):
            await self._reply(conn, cseq, 404)
            return True
        if conn.token is None:
            if self._clients.get(token, 0) >= MAX_CLIENTS_PER_CAMERA:
                await self._reply(conn, cseq, 453)
                return False
            conn.token = token
            self._clients[token] = self._clients.get(token, 0) + 1
        conn.channels[int(track.group(1))] = int(match.group(1))
        await self._reply(conn, cseq, 200, {
            "Transport": f"RTP/AVP/TCP;unicast;interleaved={match.group(1)}-{match.group(2)}",
            "Session": f"{conn.session_id};timeout=60",
        })
        return True

    async def _play(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """PLAY: open the camera session, then stream until the connection ends.

        A cold camera session takes several seconds to open, longer than the read timeout of some clients
        (go2rtc waits about 5 s). So PLAY is answered after at most ``PLAY_REPLY_WAIT`` seconds; when the session
        is still opening, the media pump finishes the subscription and the first frames follow when they arrive.
        """
        if not conn.channels or conn.token != token:
            await self._reply(conn, cseq, 455)
            return True
        source = self._sources.get(token)
        if source is None:
            await self._reply(conn, cseq, 404)
            return False
        if conn.pump is None:
            subscribing = asyncio.ensure_future(
                asyncio.wait_for(source.async_subscribe_media(_AUDIO_TRACK in conn.channels), PLAY_TIMEOUT)
            )
            # Owned by the connection as soon as it exists, so a drop before the pump ran cannot leak it.
            subscribing.add_done_callback(lambda task: self._adopt(conn, task))
            try:
                done, _ = await asyncio.wait({subscribing}, timeout=PLAY_REPLY_WAIT)
            except BaseException:
                subscribing.cancel()
                raise
            if done and subscribing.exception() is not None:
                # unreachable camera, login errors, ...: "unavailable" for the client
                _LOGGER.debug("PLAY failed: %s", type(subscribing.exception()).__name__)
                await self._reply(conn, cseq, 503)
                return True
            conn.pump = asyncio.create_task(self._pump(conn, source, subscribing))
        conn.playing = True
        await self._reply(conn, cseq, 200, {"Session": conn.session_id, "Range": "npt=0.000-"})
        return True

    @staticmethod
    def _adopt(conn: _Connection, task: asyncio.Future) -> None:
        """Hand a finished camera subscription to the connection (closed by ``_release`` in any case)."""
        if not task.cancelled() and task.exception() is None:
            conn.sub = task.result()

    async def _pause(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """PAUSE is not supported for a live stream."""
        await self._reply(conn, cseq, 455)
        return True

    async def _keepalive(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """GET_PARAMETER / SET_PARAMETER: keep-alive only, parameters are ignored."""
        await self._reply(conn, cseq, 200, {"Session": conn.session_id})
        return True

    async def _teardown(self, conn: _Connection, req: _Request, token: str, cseq: str) -> bool:
        """TEARDOWN: answer and close."""
        await self._reply(conn, cseq, 200, {"Session": conn.session_id})
        return False

    async def _reply(
        self, conn: _Connection, cseq: str, status: int, headers: dict[str, str] | None = None, body: str = ""
    ) -> None:
        """Send an RTSP response."""
        lines = [f"RTSP/1.0 {status} {_STATUS_TEXT.get(status, 'Error')}", f"CSeq: {cseq}"]
        lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
        if body:
            lines.append(f"Content-Length: {len(body.encode())}")
        await self._write(conn, ("\r\n".join(lines) + "\r\n\r\n" + body).encode())

    @staticmethod
    async def _write(conn: _Connection, data: bytes) -> None:
        """Write with a timeout; a stalled client raises TimeoutError and is dropped."""
        conn.writer.write(data)
        await asyncio.wait_for(conn.writer.drain(), WRITE_TIMEOUT)

    async def _release(self, conn: _Connection) -> None:
        """Stop the media pump and free the client slot of the connection."""
        if conn.pump is not None:
            conn.pump.cancel()
            await asyncio.gather(conn.pump, return_exceptions=True)
            conn.pump = None
        if conn.sub is not None:
            conn.sub.close()  # idempotent; frees the camera session for its idle timeout
            conn.sub = None
        if conn.token is not None:
            self._clients[conn.token] = self._clients.get(conn.token, 1) - 1
            conn.token = None

    # ----------------------------------------------------------------- media

    async def _pump(self, conn: _Connection, source: MediaSource, subscribing: asyncio.Future) -> None:
        """Convert and send media until the connection or the camera is gone."""
        sender = _MediaSender(conn.channels)
        pauses = iter(RESUBSCRIBE_PAUSES)
        try:
            try:
                sub = await subscribing  # usually done already; a cold session may still be opening
            except Exception as err:  # noqa: BLE001 - the answer to PLAY is out: end the connection
                _LOGGER.debug("camera session did not open: %s", type(err).__name__)
                raise OSError from err
            while True:
                try:
                    async with sub:
                        while True:
                            item = await sub.get()
                            pauses = iter(RESUBSCRIBE_PAUSES)  # media flows: reset the back-off
                            for chunk in sender.convert(item):
                                await self._write(conn, chunk)
                except ConnectionError:
                    pass  # camera session ended: subscribe again
                sub = await self._resubscribe(conn, source, sender, pauses)
        except (OSError, TimeoutError, asyncio.CancelledError):
            conn.writer.close()  # client gone or stalled; _handle ends too

    async def _resubscribe(
        self, conn: _Connection, source: MediaSource, sender: _MediaSender, pauses
    ) -> MediaSubscription:
        """Subscribe again after the camera session was lost, with a growing pause."""
        while True:
            await asyncio.sleep(next(pauses, RESUBSCRIBE_PAUSES[-1]))
            if conn.token not in self._sources:
                raise asyncio.CancelledError  # the camera was unregistered
            try:
                sub = await source.async_subscribe_media(_AUDIO_TRACK in conn.channels)
            except Exception as err:  # noqa: BLE001 - keep trying: the camera may come back
                _LOGGER.debug("camera still unreachable: %s", type(err).__name__)
                continue
            conn.sub = sub
            sender.new_session()
            return sub


class _MediaSender:
    """Per client conversion: camera items to interleaved RTP frames."""

    def __init__(self, channels: dict[int, int]) -> None:
        self._channels = channels
        self._timeline = StreamTimeline()
        # Random SSRCs, first sequence numbers and time stamp offsets (RFC 3550).
        ssrc_v, ssrc_a, ts_v, ts_a = struct.unpack(">IIII", os.urandom(16))
        seq_v, seq_a = struct.unpack(">HH", os.urandom(4))
        self._video = RtpJpegPacketizer(ssrc_v, seq_v, ts_v)
        self._audio = PcmuPacketizer(ssrc_a, seq_a, ts_a)
        self._bad = 0

    def new_session(self) -> None:
        """The camera session was replaced: continue the timeline."""
        self._timeline.new_session()

    def convert(self, item: VideoItem | AudioItem) -> list[bytes]:
        """Interleaved frames (``$`` + channel + length + RTP packet) for one item."""
        if isinstance(item, VideoItem):
            return self._convert_video(item)
        return self._convert_audio(item)

    def _convert_video(self, item: VideoItem) -> list[bytes]:
        if _VIDEO_TRACK not in self._channels:
            return []
        try:
            jpeg = parse_jpeg(item.jpeg)
        except UnsupportedJpegError as err:
            self._warn_bad(f"video frame dropped: {err}")
            return []
        pts = self._timeline.video(item.timestamp_ms)
        return self._frame(self._channels[_VIDEO_TRACK], self._video.packetize(jpeg, pts))

    def _convert_audio(self, item: AudioItem) -> list[bytes]:
        if _AUDIO_TRACK not in self._channels:
            return []
        try:
            pcmu = adpcm_block_to_pcmu(item.data)
        except ADPCMBlockError as err:
            self._warn_bad(f"audio block dropped: {err}")
            return []
        pts, resync = self._timeline.audio(item.timestamp_ms, len(pcmu))
        return self._frame(self._channels[_AUDIO_TRACK], self._audio.packetize(pcmu, pts, resync))

    @staticmethod
    def _frame(channel: int, packets: list[bytes]) -> list[bytes]:
        """Wrap RTP packets in RTSP interleaved framing."""
        return [struct.pack(">cBH", b"$", channel, len(p)) + p for p in packets]

    def _warn_bad(self, message: str) -> None:
        """Log an undecodable payload, rate limited."""
        if self._bad % WARN_EVERY == 0:
            _LOGGER.warning(message)
        self._bad += 1
