"""High level asyncio client for one iWFCam camera.

The client opens a camera session only while something needs it:

* a picture (snapshot or MJPEG stream of the Home Assistant camera entity),
* a control command (time sync, raw command service).

A session is closed again after ``idle_timeout`` seconds without demand. That
keeps the camera's 8 session slots free for the go2rtc bridge and the official
app, and it matches what we know about the camera: we do not know yet whether
an idle session (no live stream) is kept alive by heartbeats alone.

Session flow (same as the Go bridge, ``internal/protocol/session.go``):
search -> login (hashed, then plain password) -> time sync -> optional live
request -> heartbeat every 2 s, ACK every completed frame, re-request live when
no video arrives for 6 s -> end after 10 s of silence or idle timeout, with
the stream switched off (live mask 0, sent twice) before the socket closes.

Every control record the camera sends (type 1 and 2) is kept in a ring buffer
(:attr:`IWFCamClient.control_log`). Home Assistant exposes it in the
diagnostics download, which is the main tool for decoding the app's commands.
The battery push (every ~2 s) and the payload of the Wi-Fi record (it lists
neighbouring WLAN names) are kept out of that log.

Status values (battery, sleep mode, Wi-Fi signal, versions) are merged into
:attr:`IWFCamClient.status` whenever a status record arrives, pushed or
requested. :meth:`IWFCamClient.async_read_status` requests them with a short
session that is closed again right away unless somebody else needs it.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .control import (
    CLASS_HEARTBEAT,
    CLASS_LIVE,
    LIVE_VIDEO,
    SUB_STREAM_PARAMS,
    ControlRecord,
    build_control,
    build_heartbeat,
    build_live,
    build_logout,
    build_time_sync,
    parse_control,
)
from .login import (
    AuthError,
    LoginTimeoutError,
    build_login_request,
    parse_login_response,
    result_error,
)
from .media import (
    AudioPacket,
    BadJpegError,
    OpusAudioError,
    Reassembler,
    build_acks,
    parse_media,
    strip_jpeg_trailer,
)
from .packet import (
    DEFAULT_SEARCH_PORT,
    RECORD_CONTROL,
    RECORD_CONTROL_RESPONSE,
    RECORD_MEDIA,
    ShortPacketError,
    split_records,
)
from .password import DEFAULT_CAMERA_PASSWORD, MAX_PASSWORD_LEN, PasswordTooLongError, password_field
from .search import CameraInfo, CameraNotFoundError, async_search, resolve_host
from .status import (
    CLASS_BATTERY,
    CLASS_DEVICE_INFO,
    CLASS_POWER,
    CLASS_WIFI,
    SUB_BATTERY,
    SUB_DEVICE_INFO,
    SUB_POWER_READ,
    SUB_WIFI,
    CameraStatus,
    build_status_request,
    decode_status_record,
    is_blocked_command,
)

_LOGGER = logging.getLogger(__name__)

# Timing (seconds), identical to the defaults of the Go bridge.
LOGIN_INTERVAL = 1.0  # resend interval of the login request
LOGIN_ATTEMPTS = 3  # login requests per password form
HEARTBEAT_INTERVAL = 2.0
LIVE_RETRY = 6.0  # re-request live when no video arrived for this long
SILENCE_TIMEOUT = 10.0  # end the session after this long without a record
TICK = 0.25  # resolution of the session timer loop

# Default for how long a session stays open without demand.
DEFAULT_IDLE_TIMEOUT = 30.0

# A cached frame younger than this is good enough for a snapshot.
FRESH_FRAME_AGE = 1.0

# How long a status poll waits for the answers (seconds). The battery push comes
# every ~2 s, so this is enough; partial results are accepted.
STATUS_WAIT = 4.0

# Answers a status poll waits for (besides one battery push on the session).
_STATUS_AWAITED = ((CLASS_POWER, SUB_POWER_READ), (CLASS_WIFI, SUB_WIFI))


@dataclass(slots=True)
class LoggedControl:
    """One entry of the control record log (for diagnostics)."""

    time: float  # unix time
    direction: str  # "rx" (camera -> us) or "tx" (us -> camera, raw commands only)
    record: ControlRecord  # payload is empty for records that must not be logged (see length)
    length: int  # real payload length, also when the payload itself is not kept


@dataclass(slots=True)
class ClientStats:
    """Cumulative counters across sessions."""

    sessions: int = 0  # successful logins
    datagrams: int = 0
    bad_records: int = 0
    video_frames: int = 0
    frames_dropped: int = 0
    audio_packets: int = 0
    control_records: int = 0
    last_error: str | None = None


class _SessionProtocol(asyncio.DatagramProtocol):
    """Forwards datagrams of the session socket to the owning session."""

    def __init__(self, session: _Session) -> None:
        self._session = session

    def datagram_received(self, data: bytes, addr) -> None:
        self._session.on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        # ICMP port unreachable etc.: the silence watchdog handles a dead camera.
        _LOGGER.debug("session socket error: %s", exc)


@dataclass(slots=True)
class _Session:
    """State of one logged-in camera session."""

    client: IWFCamClient
    info: CameraInfo
    cam_addr: tuple[str, int]
    transport: asyncio.DatagramTransport | None = None
    id: int = 0
    heartbeat: int = 0
    ack_counter: int = 0
    live_mask: int = 0  # mask of the last live request (0 = stream off)
    saw_video: bool = False  # video arrived since the last live check
    last_recv: float = 0.0  # monotonic time of the last valid record
    last_demand: float = 0.0  # monotonic time of the last user of this session
    reasm: Reassembler = field(default_factory=Reassembler)
    login_waiter: asyncio.Future | None = None
    collectors: list[list[ControlRecord]] = field(default_factory=list)
    opus_warned: bool = False
    battery_seen: bool = False  # a battery push arrived on this session
    runner: asyncio.Task | None = None
    closed: bool = False

    # ---------------------------------------------------------------- sending

    def send(self, data: bytes) -> None:
        """Send one datagram to the camera (fire and forget, it is UDP)."""
        if self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(data, self.cam_addr)

    # -------------------------------------------------------------- receiving

    def on_datagram(self, data: bytes, addr) -> None:
        """Handle one datagram from the session socket."""
        if addr[0] != self.cam_addr[0]:
            return  # not from our camera
        stats = self.client.stats
        stats.datagrams += 1
        if self.login_waiter is not None and not self.login_waiter.done():
            # During the login only the login response matters.
            try:
                resp = parse_login_response(data)
            except ShortPacketError:
                return
            self.cam_addr = (addr[0], addr[1])  # the camera may answer from another port
            self.login_waiter.set_result(resp)
            return
        records = split_records(data)
        if not records:
            stats.bad_records += 1
            return
        self.last_recv = time.monotonic()
        done: list[int] = []  # frame ids to acknowledge
        for rec in records:
            if rec.type == RECORD_MEDIA:
                ack = self._on_media(rec.raw)
                if ack is not None:
                    done.append(ack)
            elif rec.type in (RECORD_CONTROL, RECORD_CONTROL_RESPONSE):
                self._on_control(rec.type, rec.raw)
        if done:
            acks, self.ack_counter = build_acks(self.id, self.ack_counter, done)
            for ack in acks:
                self.send(ack)
        # Mirror the reassembler counters into the client statistics.
        stats.frames_dropped = self.client.dropped_base + self.reasm.stats.frames_dropped

    def _on_media(self, raw: bytes) -> int | None:
        """Decode a media record; return the frame id to acknowledge."""
        stats = self.client.stats
        try:
            media = parse_media(raw)
        except OpusAudioError as err:
            if not self.opus_warned:
                self.opus_warned = True
                _LOGGER.info("camera sends Opus audio; audio is ignored")
            return getattr(err, "frame_id", None)
        except ShortPacketError:
            stats.bad_records += 1
            return None
        if isinstance(media, AudioPacket):
            stats.audio_packets += 1
            return media.frame_id & 0xFFFF
        self.saw_video = True
        frame = self.reasm.add(media, time.monotonic())
        if frame is None:
            return None
        try:
            jpeg = strip_jpeg_trailer(frame.payload)
        except BadJpegError:
            # Counted via dropped_base: frames_dropped is mirrored after each datagram.
            self.client.dropped_base += 1
            return frame.id  # still acknowledge it
        stats.video_frames += 1
        self.client._on_frame(jpeg, frame.header.width, frame.header.height)
        return frame.id

    def _on_control(self, rec_type: int, raw: bytes) -> None:
        """Log a control record and hand it to waiting raw command calls."""
        try:
            rec = parse_control(rec_type, raw)
        except ShortPacketError:
            self.client.stats.bad_records += 1
            return
        self.client.stats.control_records += 1
        self.client._on_status_record(rec)  # merges status records (no-op for others)
        if rec.cls == CLASS_HEARTBEAT:
            # Heartbeat answers would flood the log; keep them out of it.
            for c in self.collectors:
                c.append(rec)
            return
        if (rec.cls, rec.sub) == (CLASS_BATTERY, SUB_BATTERY) and not self.client.log_private:
            # Pushed every ~2 s: would flood the ring buffer and the debug log.
            self.battery_seen = True
            for c in self.collectors:
                c.append(rec)
            return
        if rec.cls == CLASS_LIVE and rec.sub == SUB_STREAM_PARAMS:
            self.client.stream_params = rec.payload
        # The Wi-Fi record lists neighbouring WLAN names: log its size only.
        private = (rec.cls, rec.sub) == (CLASS_WIFI, SUB_WIFI) and not self.client.log_private
        _LOGGER.debug(
            "control record rx type=%d class=0x%x sub=0x%x len=%d payload=%s",
            rec.type, rec.cls, rec.sub, len(rec.payload), "<not logged>" if private else rec.payload.hex(),
        )
        self.client._log_control("rx", rec)
        for c in self.collectors:
            c.append(rec)

    # ----------------------------------------------------------------- timers

    async def run(self) -> None:
        """Timer loop: heartbeat, live retry, silence watchdog, idle timeout."""
        now = time.monotonic()
        next_beat = now + HEARTBEAT_INTERVAL
        next_live = now + LIVE_RETRY
        reason = "closed"
        try:
            while not self.closed:
                await asyncio.sleep(TICK)
                now = time.monotonic()
                if now - self.last_recv >= SILENCE_TIMEOUT:
                    # Only an error while streaming; an idle session may simply
                    # get no traffic (behaviour of the camera not known yet).
                    reason = "silence while streaming" if self.live_mask else "silence"
                    break
                if now - self.last_demand >= self.client.idle_timeout:
                    reason = "idle"
                    break
                if now >= next_beat:
                    self.heartbeat = (self.heartbeat + 1) & 0xFFFF
                    self.send(build_heartbeat(self.id, self.heartbeat))
                    next_beat = now + HEARTBEAT_INTERVAL
                if now >= next_live:
                    if self.live_mask and not self.saw_video:
                        _LOGGER.debug("no video for %.0f s: re-requesting live", LIVE_RETRY)
                        self.send(build_live(self.id, self.live_mask))
                    self.saw_video = False
                    next_live = now + LIVE_RETRY
                self.reasm.expire(now)
        finally:
            _LOGGER.debug("session %d ends: %s", self.id, reason)
            if reason == "silence while streaming":
                self.client.stats.last_error = "camera went silent"
            self.close()

    def close(self) -> None:
        """Stream off and logout (best effort, each twice), then close the socket.

        The logout (class 3 / sub 1) is what the official app sends; it frees
        the camera's session slot immediately instead of after its timeout.
        """
        if self.closed and self.transport is None:
            return
        self.closed = True
        if self.id and self.transport is not None:
            for _ in range(2):
                self.send(build_live(self.id, 0))
            for _ in range(2):
                self.send(build_logout(self.id))
        if self.transport is not None:
            self.transport.close()
            self.transport = None
        self.client.dropped_base += self.reasm.stats.frames_dropped
        self.reasm = Reassembler()
        self.client._on_session_closed(self)


class IWFCamClient:
    """Client for one camera; all methods must run on the same event loop."""

    def __init__(
        self,
        host: str | None,
        password: str | None = None,
        *,
        uid: str | None = None,
        search_port: int = DEFAULT_SEARCH_PORT,
        broadcast: str = "255.255.255.255",
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        control_log_size: int = 200,
        log_private: bool = False,
    ) -> None:
        """Create the client.

        ``password`` None means "not configured": the factory default ``8888``
        and the empty password are tried (like the bridge does). An explicit
        empty string means the empty password only.

        ``log_private`` keeps the battery push and the full Wi-Fi record (with
        neighbouring network names) in :attr:`control_log`; only meant for
        local diagnostic tools, never for Home Assistant.
        """
        if password is not None and len(password.encode()) > MAX_PASSWORD_LEN:
            raise PasswordTooLongError("password longer than 15 bytes")
        self.host = host
        self.log_private = log_private
        self.uid = uid
        self._password = password
        self._search_port = search_port
        self._broadcast = broadcast
        self.idle_timeout = idle_timeout
        self.camera_info: CameraInfo | None = None
        self.accepted_password: str | None = None  # candidate the camera accepted
        self.stream_params: bytes | None = None  # payload of class 0 / sub 0x0b
        self.control_log: deque[LoggedControl] = deque(maxlen=control_log_size)
        self.stats = ClientStats()
        self.dropped_base = 0  # dropped frames of finished sessions
        self.last_frame: bytes | None = None
        self.last_frame_time = 0.0  # monotonic
        self.frame_size: tuple[int, int] | None = None
        self._session: _Session | None = None
        self._lock = asyncio.Lock()  # serialises opening sessions
        self._frame_waiters: list[asyncio.Future] = []
        self._listeners: list[Callable[[], None]] = []
        self._status_listeners: list[Callable[[], None]] = []
        self.status = CameraStatus()  # merged status values, filled by status records
        self.address: str | None = None  # IPv4 address of ``host`` from the last search

    # ------------------------------------------------------------ properties

    @property
    def connected(self) -> bool:
        """True while a session is open."""
        return self._session is not None and not self._session.closed

    @property
    def streaming(self) -> bool:
        """True while the live stream is requested."""
        return self.connected and bool(self._session and self._session.live_mask)

    @property
    def session_id(self) -> int | None:
        """Id (1..8) of the open session, if any."""
        return self._session.id if self.connected and self._session else None

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for state changes; returns a function to remove it."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def add_status_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for changes of :attr:`status`; returns a remover."""
        self._status_listeners.append(callback)
        return lambda: self._status_listeners.remove(callback)

    def _on_status_record(self, rec: ControlRecord) -> None:
        """Merge a status record (pushed or answered) into :attr:`status`.

        Called for every control record; records without status are ignored.
        Listeners are only called when a value actually changed.
        """
        try:
            update = decode_status_record(rec.cls, rec.sub, rec.payload)
        except ShortPacketError as err:
            _LOGGER.debug("ignoring truncated status record 0x%x/%d: %s", rec.cls, rec.sub, err)
            return
        if update is None or not self.status.merge(update):
            return
        for callback in list(self._status_listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - a listener must not break the client
                _LOGGER.exception("status listener failed")

    def _notify(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - a listener must not break the client
                _LOGGER.exception("listener failed")

    # ----------------------------------------------------------------- search

    async def async_search(self, timeout: float = 3.0) -> CameraInfo:
        """Search the camera; raises :class:`CameraNotFoundError`."""
        if self.host:
            try:
                # Resolved on every search: the address may change with DHCP.
                self.address = await resolve_host(self.host)
            except OSError as err:
                raise CameraNotFoundError(f"cannot resolve host {self.host!r}: {err}") from err
        found = await async_search(
            self.address,
            uid=self.uid,
            port=self._search_port,
            broadcast=self._broadcast,
            timeout=timeout,
            broadcast_after=min(2.0, timeout / 2),
        )
        self.camera_info = found[0]
        return found[0]

    # ---------------------------------------------------------------- session

    def _password_candidates(self) -> list[str]:
        """Passwords to try, in this order."""
        if self.accepted_password is not None:
            return [self.accepted_password]
        if self._password is None:
            return [DEFAULT_CAMERA_PASSWORD, ""]
        return [self._password]

    async def _async_session(self) -> _Session:
        """Return the open session, opening a new one when needed."""
        session = self._session
        if session is not None and not session.closed:
            session.last_demand = time.monotonic()
            return session
        async with self._lock:
            session = self._session
            if session is not None and not session.closed:
                session.last_demand = time.monotonic()
                return session
            try:
                session = await self._async_open()
            except Exception as err:
                self.stats.last_error = str(err) or type(err).__name__
                raise
            self._session = session
            self.stats.sessions += 1
            self.stats.last_error = None
            self._notify()
            return session

    async def _async_open(self) -> _Session:
        """Search, open the socket and log in."""
        loop = asyncio.get_running_loop()
        info = await self.async_search(timeout=5.0)
        # Trust the configured address (VLAN, static route) over the reply's.
        cam_ip = self.address or info.ip
        session = _Session(self, info, (cam_ip, info.port))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # The camera sends ~300 records/s while streaming: absorb bursts.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        sock.bind(("0.0.0.0", 0))
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _SessionProtocol(session), sock=sock
        )
        session.transport = transport
        try:
            await self._async_login(session, _local_ip_for(cam_ip), sock.getsockname()[1])
        except BaseException:
            session.closed = True
            transport.close()
            session.transport = None
            raise
        now = time.monotonic()
        session.last_recv = now
        session.last_demand = now
        # Set the camera clock; it has none of its own when it is LAN-only.
        session.send(build_time_sync(session.id))
        session.runner = loop.create_task(session.run(), name=f"iwfcam session {cam_ip}")
        _LOGGER.debug("logged in to %s (uid %s), session %d", cam_ip, info.uid, session.id)
        return session

    async def _async_login(self, session: _Session, local_ip: str | None, local_port: int) -> None:
        """Try every password candidate, hashed form first, then plain."""
        loop = asyncio.get_running_loop()
        for candidate in self._password_candidates():
            for hashed in (True, False):
                request = build_login_request(
                    id1=session.info.id1,
                    id2=session.info.id2,
                    local_ip=local_ip,
                    local_port=local_port,
                    password=password_field(candidate, hashed),
                )
                response = None
                for _ in range(LOGIN_ATTEMPTS):
                    session.login_waiter = loop.create_future()
                    session.send(request)
                    try:
                        response = await asyncio.wait_for(session.login_waiter, LOGIN_INTERVAL)
                        break
                    except TimeoutError:
                        continue
                session.login_waiter = None
                if response is None:
                    raise LoginTimeoutError("no answer to the login request")
                err = result_error(response.result)
                if err is None:
                    session.id = response.session
                    if self.accepted_password is None and self._password is None:
                        if candidate == DEFAULT_CAMERA_PASSWORD:
                            _LOGGER.warning(
                                "camera accepted the factory password 8888: "
                                "set a real password in the camera app"
                            )
                    self.accepted_password = candidate
                    return
                if not isinstance(err, AuthError):
                    raise err
                _LOGGER.debug("password rejected (hashed=%s)", hashed)
        raise AuthError("camera rejected the password")

    def _on_session_closed(self, session: _Session) -> None:
        """Called by a session when it ended."""
        if self._session is session:
            self._session = None
        for waiter in self._frame_waiters:
            if not waiter.done():
                waiter.set_exception(ConnectionError("camera session ended"))
        self._frame_waiters.clear()
        self._notify()

    async def async_close(self) -> None:
        """Close the session (stream off) and wait for its timer task."""
        session = self._session
        if session is None:
            return
        session.close()
        if session.runner is not None:
            session.runner.cancel()
            try:
                await session.runner
            except asyncio.CancelledError:
                pass

    # ----------------------------------------------------------------- frames

    def _on_frame(self, jpeg: bytes, width: int, height: int) -> None:
        """Store a new frame and wake up everybody waiting for one."""
        self.last_frame = jpeg
        self.last_frame_time = time.monotonic()
        self.frame_size = (width, height)
        for waiter in self._frame_waiters:
            if not waiter.done():
                waiter.set_result(jpeg)
        self._frame_waiters.clear()

    async def async_get_frame(self, timeout: float = 6.0) -> bytes:
        """Return a current JPEG picture.

        Opens the session and starts the stream if needed. A frame younger than
        one second is returned at once, otherwise the next frame is awaited.
        Repeated calls (an MJPEG viewer) keep the stream running; without calls
        it stops after ``idle_timeout``.
        """
        session = await self._async_session()
        if session.live_mask != LIVE_VIDEO:
            session.live_mask = LIVE_VIDEO  # video only: HA shows no MJPEG audio
            session.saw_video = False
            session.send(build_live(session.id, LIVE_VIDEO))
            self._notify()
        if self.last_frame is not None and time.monotonic() - self.last_frame_time < FRESH_FRAME_AGE:
            return self.last_frame
        waiter = asyncio.get_running_loop().create_future()
        self._frame_waiters.append(waiter)
        try:
            return await asyncio.wait_for(waiter, timeout)
        finally:
            if waiter in self._frame_waiters:
                self._frame_waiters.remove(waiter)

    async def async_stop_stream(self) -> None:
        """Switch the live stream off but keep the session until it is idle."""
        session = self._session
        if session is not None and not session.closed and session.live_mask:
            session.live_mask = 0
            session.send(build_live(session.id, 0))
            self._notify()

    # --------------------------------------------------------------- commands

    async def async_sync_time(self) -> None:
        """Set the camera clock to the local time of this host."""
        session = await self._async_session()
        session.send(build_time_sync(session.id))

    async def async_read_status(self, wait: float = STATUS_WAIT) -> CameraStatus:
        """Read the camera status (battery, sleep mode, Wi-Fi, versions).

        Uses the open session when there is one and leaves it open. Otherwise
        a session is opened for the poll and closed again right after it, unless
        somebody else started to use it meanwhile (stream, snapshot, command).
        Only the read requests of the allow-list are sent. Partial results are
        accepted: whatever did not arrive keeps its previous value.
        Login errors (:class:`AuthError`, :class:`SessionsFullError`, ...) and
        network errors propagate to the caller.
        """
        opened_here = not self.connected
        session = await self._async_session()
        demand_mark = session.last_demand  # changes when another user takes the session
        collected: list[ControlRecord] = []
        session.collectors.append(collected)
        try:
            for cls, sub in self._status_requests():
                session.send(build_status_request(session.id, cls, sub))
            await self._wait_for_status(session, collected, wait)
        finally:
            if collected in session.collectors:
                session.collectors.remove(collected)
            if opened_here and not session.live_mask and session.last_demand == demand_mark:
                await self.async_close()  # nobody else needs it: free the slot
        return self.status

    def _status_requests(self) -> list[tuple[int, int]]:
        """Reads of one poll: power and Wi-Fi always, device info until known."""
        requests = [(CLASS_POWER, SUB_POWER_READ), (CLASS_WIFI, SUB_WIFI)]
        if self.status.hardware is None or self.status.firmware is None:
            requests.append((CLASS_DEVICE_INFO, SUB_DEVICE_INFO))
        return requests

    @staticmethod
    async def _wait_for_status(session: _Session, collected: list[ControlRecord], timeout: float) -> None:
        """Wait for the power and Wi-Fi answers and a battery push, at most ``timeout`` s.

        A battery push that arrived before the poll registered its collector
        counts too (it is already merged into the status).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            seen = {(r.cls, r.sub) for r in collected}
            if session.battery_seen and all(a in seen for a in _STATUS_AWAITED):
                return
            await asyncio.sleep(0.05)

    async def async_send_raw(
        self, cls: int, sub: int, payload: bytes = b"", wait: float = 2.0
    ) -> list[ControlRecord]:
        """Send an arbitrary control command and collect what comes back.

        Class 0x22 / sub 5 (request sleep) is refused with ``ValueError``: the
        camera would stop answering on the LAN and cannot be woken from here.

        Returns every control record (type 1 and 2) the camera sent within
        ``wait`` seconds, heartbeat answers excluded unless ``cls`` is the
        heartbeat class. Meant for decoding the app's commands.
        """
        if is_blocked_command(cls, sub):
            raise ValueError(f"command 0x{cls:x} / 0x{sub:x} is blocked (puts the camera to sleep)")
        session = await self._async_session()
        collected: list[ControlRecord] = []
        session.collectors.append(collected)
        try:
            raw = build_control(session.id, cls, sub, payload)
            self._log_control("tx", parse_control(RECORD_CONTROL, raw))
            session.send(raw)
            await asyncio.sleep(wait)
        finally:
            if collected in session.collectors:
                session.collectors.remove(collected)
        if cls != CLASS_HEARTBEAT:
            collected = [r for r in collected if r.cls != CLASS_HEARTBEAT]
        return collected

    def _log_control(self, direction: str, record: ControlRecord) -> None:
        """Append a control record to the diagnostics log.

        The payload of the Wi-Fi record (neighbouring WLAN names) is dropped;
        only its length is kept.
        """
        length = len(record.payload)
        if direction == "rx" and not self.log_private and (record.cls, record.sub) == (CLASS_WIFI, SUB_WIFI):
            record = ControlRecord(record.type, record.session, record.cls, record.sub, b"", b"")
        self.control_log.append(LoggedControl(time.time(), direction, record, length))


def _local_ip_for(dst: str) -> str | None:
    """Local address the OS uses to reach ``dst`` (UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((dst, 9))
            return s.getsockname()[0]
    except OSError:
        return None
