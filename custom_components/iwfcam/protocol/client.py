"""High level asyncio client for one iWFCam camera.

The client opens a camera session only while something needs it:

* a picture (snapshot or MJPEG stream of the Home Assistant camera entity),
* a control command (time sync, raw command service),
* a media subscription (:meth:`IWFCamClient.async_subscribe_media`): the live video and
  audio of the built-in RTSP stream source. Several consumers share the one session; it
  stays open while at least one subscription exists.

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

Writes are limited to the allow-listed settings commands of
:mod:`.settings` (:meth:`IWFCamClient.async_send_setting`); the raw command
method stays available for decoding work, with class 0x22 / sub 5 (request
sleep) blocked everywhere. The password change (class 0x12) is the one credential
command: :meth:`IWFCamClient.async_change_password` sends it, the raw command method
refuses it, and its payload is never logged.

Status values (battery, sleep mode, Wi-Fi signal, versions, night vision,
status LED, brightness, contrast) are merged into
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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from .control import (
    CLASS_HEARTBEAT,
    CLASS_LIVE,
    LIVE_AUDIO,
    LIVE_VIDEO,
    ControlRecord,
    build_control,
    build_heartbeat,
    build_live,
    build_logout,
    build_time_sync,
    parse_control,
)
from .firmware import CLASS_DEVICE, SUB_OTA_TRIGGER, build_ota_trigger_payload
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
from .password import (
    DEFAULT_CAMERA_PASSWORD,
    MAX_PASSWORD_LEN,
    PasswordTooLongError,
    password_field,
    validate_new_password,
)
from .playback import (
    PLAY_OP_PLAY,
    PLAY_OP_STOP,
    PlaybackBusyError,
    PlaybackFrameError,
    PlaybackNoDataError,
    StreamReassembler,
    build_sd_play,
    extract_jpeg,
)
from .sdcard import (
    CLASS_IR,
    CLASS_REBOOT,
    CLASS_SD,
    SUB_IR_SET,
    SUB_REBOOT,
    SUB_SD_CHUNK,
    SUB_SD_FORMAT,
    SUB_SD_LIST,
    SUB_SD_READ,
    SUB_SD_WRITE,
    IrChange,
    IrSchedule,
    ReliableControlReassembler,
    SdConfig,
    SdFile,
    SdMutation,
    SdNoCardError,
    build_guarded,
    build_sd_download,
    ir_with_schedule,
    is_guarded_command,
    is_reliable_control,
    parse_control_datagram,
    parse_ir_schedule,
    parse_sd_chunk,
    parse_sd_config,
    parse_sd_files,
    reliable_ack_id,
    riff_total,
    with_changes,
)
from .search import CameraInfo, CameraNotFoundError, async_search, resolve_host
from .settings import (
    CLASS_PASSWORD,
    CLASS_SETTINGS,
    SUB_SETTINGS_READ,
    build_setting_command,
    change_password_command,
    is_credential_command,
    is_stream_params,
    is_toggle_command,
)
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
from .subscription import AudioItem, MediaSubscription, VideoItem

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

# Records whose payload is not kept in logs: only their length is (Wi-Fi scan list, recordings list).
_PRIVATE_RECORDS = frozenset({(CLASS_WIFI, SUB_WIFI), (CLASS_SD, SUB_SD_LIST), (CLASS_SD, SUB_SD_CHUNK)})

# Answers a status poll waits for (besides one battery push on the session).
_STATUS_AWAITED = ((CLASS_POWER, SUB_POWER_READ), (CLASS_WIFI, SUB_WIFI), (CLASS_SETTINGS, SUB_SETTINGS_READ))

# The answer to a live request with mask 0 carries the stream parameters (sub 8).
_STREAM_PARAMS_IDLE = (CLASS_LIVE, 0x08)

# Timing of a settings write (seconds).
ACK_WAIT = 2.0  # how long to wait for the acknowledgement
RESEND_AFTER = 1.0  # an idempotent command is sent a second time after this long
CONFIRM_WAIT = 1.5  # how long to wait for the pushed settings record
CONFIRM_READ_WAIT = 1.0  # how long to wait for the fallback read of the settings record
_POLL_STEP = 0.02  # resolution of the wait loops
PASSWORD_RESEND_GAP = 0.1  # the password change record is sent twice, this far apart

# Timing of the SD card operations (seconds).
LIST_WAIT = 120.0  # hard cap of a recordings list read (a card with ~440 recordings needs about a minute)
LIST_STALL = 10.0  # the read gives up earlier when no new fragment arrived for this long
LIST_RESEND = 3.0  # the request is repeated this rarely: the camera repeats its reply by itself
LIST_POLL = 0.1  # how often the received packs of the list are looked at
SD_READ_WAIT = 3.0  # how long an explicit read of the SD record is awaited
SD_VERIFY_WAIT = 1.5  # how long the camera's re-sent record is awaited after a write
SD_SETTLE = 0.3  # pause before the second read-back
REBOOT_GAP = 0.2  # the reboot record is sent twice, this far apart
FORMAT_GAP = 0.1  # the format record is sent twice, this far apart
FORMAT_POLL_TIMEOUT = 15.0  # how long the card is polled for "all space free" after a format
FORMAT_POLL_INTERVAL = 0.5
CHUNK_WAIT = 1.5  # how long one download chunk is awaited before its request is repeated
CHUNK_RETRIES = 3  # repeats of one chunk request before the download fails
DOWNLOAD_TIMEOUT = 1800.0  # time cap of a whole download (several MB in chunks of 896 bytes take a while)
DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024  # hard cap of the file size: a camera that never ends is stopped
PLAY_FIRST_FRAME_WAIT = 3.0  # per request: the play request is sent twice before "no playback stream"
PLAY_END_AFTER = 4.0  # no frame for this long once frames flowed: the recording is over
PLAY_STOP_GAP = 0.1  # the stop request is sent twice, this far apart
PLAY_QUEUE = 64  # frames kept for a slow consumer (the oldest is dropped)


class SettingNotAcknowledged(ConnectionError):
    """The camera did not acknowledge a settings command; its state is unknown."""


class SdListError(ConnectionError):
    """The camera did not deliver the recordings list in time."""


class SdDownloadNoData(ConnectionError):
    """The camera never delivered the first chunk of a recording."""


class SdDownloadTooLarge(ConnectionError):
    """The recording did not end within the size cap."""


class SdDownloadStalled(ConnectionError):
    """Chunks of a recording stopped arriving part way (or the time cap ran out)."""


class SdFormatNotVerified(ConnectionError):
    """After a format the card did not report all space free within the polling time."""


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
    media_dropped: int = 0  # items dropped from slow media subscriptions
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


class PlaybackSink:
    """Collects the JPEG frames of a playback: per-message reassembly and a bounded queue.

    Called from the datagram handler, so it never blocks: when the consumer is slow the oldest
    frame is dropped.
    """

    def __init__(self, session_id: int, size: int = PLAY_QUEUE) -> None:
        self._reassembler = StreamReassembler(session_id)
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(size)
        self.frames = 0  # complete pictures received

    def feed(self, raw: bytes, now: float) -> None:
        """Add one reliable frame; a completed picture is queued (a message without a JPEG is skipped)."""
        message = self._reassembler.add(raw, now)
        if message is None:
            return
        try:
            jpeg = extract_jpeg(message)
        except PlaybackFrameError:
            return  # not a picture (a control payload)
        self.frames += 1
        if self._queue.full():
            self._queue.get_nowait()  # drop the oldest
        self._queue.put_nowait(jpeg)

    async def next(self, timeout: float) -> bytes | None:
        """The next picture; None when none arrived within ``timeout`` seconds."""
        try:
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None


class PlaybackSession:
    """A running playback: iterate :meth:`frames` for the JPEG pictures (see ``async_play_sd_file``)."""

    def __init__(
        self, session: _Session, sink: PlaybackSink, first: bytes, end_after: float, max_seconds: float | None
    ) -> None:
        self._session = session
        self._sink = sink
        self._first: bytes | None = first
        self._end_after = end_after
        self._deadline = None if max_seconds is None else time.monotonic() + max_seconds

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield the pictures until the recording ends (no picture for ``end_after`` s) or the cap is reached."""
        jpeg, self._first = self._first, None
        while jpeg is not None:
            self._session.last_demand = time.monotonic()  # the pictures keep the session (idle timeout) open
            yield jpeg
            wait = self._end_after
            if self._deadline is not None:
                wait = min(wait, self._deadline - time.monotonic())
                if wait <= 0:
                    return
            jpeg = await self._sink.next(wait)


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
    reliable: ReliableControlReassembler = field(default_factory=ReliableControlReassembler)
    opus_warned: bool = False
    battery_seen: bool = False  # a battery push arrived on this session
    playback: PlaybackSink | None = None  # receives the reliable frames while a recording is played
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
            if rec.type == RECORD_MEDIA and is_reliable_control(rec.raw):
                # A control reply in reliable frames (the recordings list): acknowledge every
                # frame, also duplicates, so the camera stops re-sending it.
                done.append(reliable_ack_id(rec.raw))
                if self.playback is not None:
                    # A recording is being played: these frames are its pictures, one message each.
                    self.playback.feed(rec.raw, time.monotonic())
                    continue
                datagram = self.reliable.add(rec.raw, time.monotonic())
                if datagram is not None:
                    self._on_reliable_datagram(datagram)
            elif rec.type == RECORD_MEDIA:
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
            self.client._on_audio(media.timestamp_ms, media.data)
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
        self.client._on_frame(jpeg, frame.header.width, frame.header.height, frame.header.timestamp_ms)
        return frame.id

    def _on_reliable_datagram(self, datagram: bytes) -> None:
        """Handle a control datagram that arrived in reliable frames like a plain control record."""
        try:
            rec = parse_control_datagram(datagram)
        except ShortPacketError:
            self.client.stats.bad_records += 1
            return
        self._dispatch_control(rec)

    def _on_control(self, rec_type: int, raw: bytes) -> None:
        """Log a control record and hand it to waiting raw command calls."""
        try:
            rec = parse_control(rec_type, raw)
        except ShortPacketError:
            self.client.stats.bad_records += 1
            return
        self._dispatch_control(rec)

    def _dispatch_control(self, rec: ControlRecord) -> None:
        """Merge, log and distribute a decoded control record (from a record or a reliable datagram)."""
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
        if is_stream_params(rec.cls, rec.sub):
            self.client.stream_params = rec.payload
        # The Wi-Fi record lists neighbouring WLAN names: log its size only (as the recordings list).
        private = (rec.cls, rec.sub) in _PRIVATE_RECORDS and not self.client.log_private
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
                if self.client.has_subscribers:
                    self.last_demand = now  # somebody watches: the idle timeout does not apply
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
        self.stream_params: bytes | None = None  # payload of class 0 / sub 8..0xb
        self.control_log: deque[LoggedControl] = deque(maxlen=control_log_size)
        self.stats = ClientStats()
        self.dropped_base = 0  # dropped frames of finished sessions
        self.last_frame: bytes | None = None
        self.last_frame_time = 0.0  # monotonic
        self.frame_size: tuple[int, int] | None = None
        self._session: _Session | None = None
        self._lock = asyncio.Lock()  # serialises opening sessions
        self._write_lock = asyncio.Lock()  # serialises settings writes (acks must not mix)
        self._transfer_lock = asyncio.Lock()  # one recording download or playback at a time
        self._playing = False  # a playback runs (inside the transfer lock)
        self._frame_waiters: list[asyncio.Future] = []
        self._subscriptions: list[MediaSubscription] = []
        self._listeners: list[Callable[[], None]] = []
        self._status_listeners: list[Callable[[], None]] = []
        self.status = CameraStatus()  # merged status values, filled by status records
        self.sd_config: SdConfig | None = None  # last SD card record the camera sent (with its raw bytes)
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
    def has_subscribers(self) -> bool:
        """True while somebody consumes the live media (see :meth:`async_subscribe_media`)."""
        return bool(self._subscriptions)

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
        if (rec.cls, rec.sub) == (CLASS_SD, SUB_SD_READ) and len(rec.payload) >= 120:
            # Keep the whole record (not only the decoded fields): a settings write echoes it.
            self.sd_config = parse_sd_config(rec.payload)
        try:
            update = decode_status_record(rec.cls, rec.sub, rec.payload)
        except ShortPacketError as err:
            _LOGGER.debug("ignoring truncated status record 0x%x/%d: %s", rec.cls, rec.sub, err)
            return
        if update is not None:
            self._merge_status(update)

    def _merge_status(self, update: CameraStatus) -> None:
        """Merge ``update`` into :attr:`status`; tell the listeners when it changed."""
        if not self.status.merge(update):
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
            await self._async_login(session, local_ip_for(cam_ip), sock.getsockname()[1])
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
                    session.reliable.session = response.session  # reliable frames carry the session id
                    if self.accepted_password is None and self._password is None:
                        if candidate == DEFAULT_CAMERA_PASSWORD:
                            _LOGGER.warning(
                                "camera accepted the factory password 8888: "
                                "change it in the integration options"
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
        # Subscribers get the error after their buffered items; they subscribe again
        # (which opens a new session) when they want to continue.
        for sub in self._subscriptions:
            sub.fail(ConnectionError("camera session ended"))
        self._subscriptions.clear()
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

    def _on_frame(self, jpeg: bytes, width: int, height: int, timestamp_ms: int = 0) -> None:
        """Store a new frame, wake up everybody waiting for one and feed the subscriptions."""
        self.last_frame = jpeg
        self.last_frame_time = time.monotonic()
        self.frame_size = (width, height)
        for waiter in self._frame_waiters:
            if not waiter.done():
                waiter.set_result(jpeg)
        self._frame_waiters.clear()
        if self._subscriptions:
            self._publish(VideoItem(timestamp_ms, jpeg, width, height))

    def _on_audio(self, timestamp_ms: int, data: bytes) -> None:
        """Feed an audio block to the subscriptions that want audio."""
        if self._subscriptions:
            self._publish(AudioItem(timestamp_ms, data))

    def _publish(self, item: VideoItem | AudioItem) -> None:
        """Hand an item to every subscription and count what slow ones lost."""
        for sub in self._subscriptions:
            before = sub.dropped
            sub.publish(item)
            self.stats.media_dropped += sub.dropped - before

    async def async_subscribe_media(self, audio: bool = True) -> MediaSubscription:
        """Start receiving the live media (video, optionally audio) of the camera.

        Opens the session when needed and raises the live mask to video (+ audio).
        All consumers share the one session; the session stays open while at
        least one subscription exists. Raises the login/network errors of
        opening a session. Release with ``close()`` or ``async with``.
        """
        session = await self._async_session()
        sub = MediaSubscription(audio, self._unsubscribe)
        self._subscriptions.append(sub)
        self._raise_mask(session, LIVE_VIDEO | (LIVE_AUDIO if audio else 0))
        return sub

    def _unsubscribe(self, sub: MediaSubscription) -> None:
        """Remove a subscription; the idle timeout closes the session later."""
        if sub in self._subscriptions:
            self._subscriptions.remove(sub)
        sub.fail(ConnectionError("subscription closed"))
        if self._session is not None:
            self._session.last_demand = time.monotonic()  # the idle timeout counts from now

    def _raise_mask(self, session: _Session, wanted: int) -> None:
        """Raise the live mask to include ``wanted`` bits; it is never lowered here.

        A snapshot (video only) must not cut off the audio of a viewer, and the
        mask only goes down when the stream is stopped or the session closes.
        """
        mask = session.live_mask | wanted
        if mask != session.live_mask:
            session.live_mask = mask
            session.saw_video = False
            session.send(build_live(session.id, mask))
            self._notify()

    async def async_get_frame(self, timeout: float = 6.0) -> bytes:
        """Return a current JPEG picture.

        Opens the session and starts the stream if needed. A frame younger than
        one second is returned at once, otherwise the next frame is awaited.
        Repeated calls (an MJPEG viewer) keep the stream running; without calls
        it stops after ``idle_timeout``.
        """
        session = await self._async_session()
        self._raise_mask(session, LIVE_VIDEO)  # video only: HA shows no MJPEG audio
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
            # No await between the check and the send: a live request with mask 0
            # would stop a stream that started in the meantime.
            awaited = list(_STATUS_AWAITED)
            if session.live_mask == 0:
                session.send(build_live(session.id, 0))  # answered with the stream parameters
                awaited.append(_STREAM_PARAMS_IDLE)
            await self._wait_for_status(session, collected, wait, awaited)
        finally:
            if collected in session.collectors:
                session.collectors.remove(collected)
            await self._release_if_unused(session, opened_here, demand_mark)
        return self.status

    async def _release_if_unused(self, session: _Session, opened_here: bool, demand_mark: float) -> None:
        """Close a session this call opened, unless somebody else needs it now.

        Somebody else = a stream is running or another user took the session
        (its ``last_demand`` moved on since ``demand_mark``).
        """
        if opened_here and not session.live_mask and session.last_demand == demand_mark:
            await self.async_close()  # nobody else needs it: free the slot

    def _status_requests(self) -> list[tuple[int, int]]:
        """Reads of one poll: SD card, power, Wi-Fi and settings always, device info until known."""
        # The SD card record goes first: it is not awaited (a camera without SD support must not
        # delay the poll), but being first its answer normally arrives before the awaited ones.
        requests = [
            (CLASS_SD, SUB_SD_READ),
            (CLASS_POWER, SUB_POWER_READ),
            (CLASS_WIFI, SUB_WIFI),
            (CLASS_SETTINGS, SUB_SETTINGS_READ),
        ]
        if self.status.hardware is None or self.status.firmware is None:
            requests.append((CLASS_DEVICE_INFO, SUB_DEVICE_INFO))
        return requests

    @staticmethod
    async def _wait_for_status(
        session: _Session,
        collected: list[ControlRecord],
        timeout: float,
        awaited: list[tuple[int, int]],
    ) -> None:
        """Wait for the ``awaited`` answers and a battery push, at most ``timeout`` s.

        A battery push that arrived before the poll registered its collector
        counts too (it is already merged into the status).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            seen = {(r.cls, r.sub) for r in collected}
            if session.battery_seen and all(a in seen for a in awaited):
                return
            await asyncio.sleep(0.05)

    async def async_send_raw(
        self, cls: int, sub: int, payload: bytes = b"", wait: float = 2.0
    ) -> list[ControlRecord]:
        """Send an arbitrary control command and collect what comes back.

        Class 0x22 / sub 5 (request sleep) is refused with ``ValueError``: the
        camera would stop answering on the LAN and cannot be woken from here. So are the
        commands that change the SD card or the night-vision schedule (class 0x0f subs 1 / 3 /
        4 / 6 / 8 and 0x13 / 2): they are only sent by the dedicated guarded methods below.

        Returns every control record (type 1 and 2) the camera sent within
        ``wait`` seconds, heartbeat answers excluded unless ``cls`` is the
        heartbeat class. Meant for decoding the app's commands.
        """
        if is_blocked_command(cls, sub):
            raise ValueError(f"command 0x{cls:x} / 0x{sub:x} is blocked (puts the camera to sleep)")
        if is_credential_command(cls, sub):
            raise ValueError("credential commands cannot be sent as raw commands")
        if (cls, sub) == (CLASS_DEVICE, SUB_OTA_TRIGGER):
            raise ValueError("the firmware flash command cannot be sent as a raw command")
        if is_guarded_command(cls, sub):
            raise ValueError("SD card and IR schedule writes have their own guarded entities, not the raw command")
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

    async def async_send_setting(
        self,
        cls: int,
        sub: int,
        payload: bytes = b"",
        *,
        toggle: bool = False,
        confirm: Callable[[CameraStatus], bool] | None = None,
        assume: CameraStatus | None = None,
    ) -> bool:
        """Send one allow-listed settings command (see :mod:`.settings`).

        ``ValueError`` for a command outside the allow-list (checked before any
        session is opened). Writes are serialised. The command is sent once;
        when no acknowledgement (type 2 record of the same class) arrives within
        :data:`ACK_WAIT`, an idempotent command is sent a second time after
        :data:`RESEND_AFTER`. A toggle (flip / mirror, ``toggle`` or
        :func:`is_toggle_command`) is **never** resent, as that would undo it.
        Without acknowledgement :class:`SettingNotAcknowledged` is raised.

        ``assume`` is merged into :attr:`status` once the command was
        acknowledged (for values the camera does not report back at once).
        ``confirm`` is a predicate on the status: the pushed settings record is
        awaited for :data:`CONFIRM_WAIT`, then the record is read once. The
        return value says whether the predicate holds (True without ``confirm``).
        """
        build_setting_command(0, cls, sub, payload)  # allow-list check, no session yet
        if is_blocked_command(cls, sub):  # second guard, independent of the allow-list
            raise ValueError(f"command 0x{cls:x} / 0x{sub:x} is blocked (puts the camera to sleep)")
        toggle = toggle or is_toggle_command(cls, sub)
        async with self._write_lock:
            opened_here = not self.connected
            session = await self._async_session()  # also refreshes last_demand
            demand_mark = session.last_demand
            collected: list[ControlRecord] = []
            session.collectors.append(collected)
            try:
                raw = build_setting_command(session.id, cls, sub, payload)
                self._log_control("tx", parse_control(RECORD_CONTROL, raw))
                await self._send_and_wait_ack(session, collected, raw, cls, toggle)
                if assume is not None:
                    self._merge_status(assume)
                return await self._confirm(session, confirm)
            finally:
                if collected in session.collectors:
                    session.collectors.remove(collected)
                await self._release_if_unused(session, opened_here, demand_mark)

    async def async_trigger_ota(self, url: str) -> None:
        """Tell the camera to download and flash the firmware at ``url`` (class 0x1a / sub 3).

        The trigger is sent exactly once (never resent) and must be acknowledged,
        otherwise :class:`SettingNotAcknowledged` is raised. The camera downloads
        the image on its own afterwards; whether it accepts and applies it is not
        reported back. UNVALIDATED on real hardware (see :mod:`.firmware`): a bad
        flash can brick the camera. The caller is responsible for the user's
        confirmation and for serving a verified image at ``url``.
        """
        payload = build_ota_trigger_payload(url)  # FirmwareError for a URL that does not fit
        async with self._write_lock:
            opened_here = not self.connected
            session = await self._async_session()
            demand_mark = session.last_demand
            collected: list[ControlRecord] = []
            session.collectors.append(collected)
            try:
                raw = build_control(session.id, CLASS_DEVICE, SUB_OTA_TRIGGER, payload)
                self._log_control("tx", parse_control(RECORD_CONTROL, raw))
                await self._send_and_wait_ack(session, collected, raw, CLASS_DEVICE, True)
            finally:
                if collected in session.collectors:
                    session.collectors.remove(collected)
                await self._release_if_unused(session, opened_here, demand_mark)

    # -------------------------------------------------------- SD card and schedule

    @asynccontextmanager
    async def _sd_session(self) -> AsyncIterator[tuple[_Session, list[ControlRecord]]]:
        """Open (or reuse) a session and collect its control records; release it afterwards.

        A session this call opened is closed again unless somebody else needs it by then.
        """
        opened_here = not self.connected
        session = await self._async_session()  # also refreshes last_demand
        demand_mark = session.last_demand
        collected: list[ControlRecord] = []
        session.collectors.append(collected)
        try:
            yield session, collected
        finally:
            if collected in session.collectors:
                session.collectors.remove(collected)
            await self._release_if_unused(session, opened_here, demand_mark)

    @staticmethod
    def _payload_record(collected: list[ControlRecord], cls: int, sub: int, start: int = 0) -> ControlRecord | None:
        """The first record of (cls, sub) WITH a payload at or after ``start``.

        The camera answers an SD read with a type 1 record carrying the data and an empty type 2
        acknowledgement: only a record with a payload is the answer.
        """
        for rec in collected[start:]:
            if (rec.cls, rec.sub) == (cls, sub) and rec.payload:
                return rec
        return None

    async def _read_sd_record(self, session: _Session, collected: list[ControlRecord], wait: float) -> SdConfig:
        """Request 0x0f/0 and return the decoded record; the read is resent once.

        Raises :class:`SettingNotAcknowledged` when the camera does not answer.
        """
        start = len(collected)
        request = build_guarded(session.id, CLASS_SD, SUB_SD_READ)
        for attempt in range(2):
            session.send(request)
            slice_ = min(RESEND_AFTER, wait) if attempt == 0 else wait
            found: list[ControlRecord] = []

            def got(found=found, start=start) -> bool:
                rec = self._payload_record(collected, CLASS_SD, SUB_SD_READ, start)
                if rec is not None:
                    found.append(rec)
                return rec is not None

            if await self._wait_until(got, slice_):
                return parse_sd_config(found[0].payload)
        raise SettingNotAcknowledged("camera did not answer the SD card read")

    async def async_list_sd_files(self, wait: float = LIST_WAIT) -> list[SdFile]:
        """Read the recordings list (class 0x0f / sub 2).

        ``wait`` is the hard cap of the whole read; it ends earlier when no new fragment arrived for
        :data:`LIST_STALL` seconds. The request is repeated every few seconds until a complete reply
        arrived; the camera delivers it in reliable frames that the session acknowledges and reassembles.
        A camera that only answers with the empty acknowledgement has no recordings (an empty list) when
        the card shows no used space; on a card with used space that is an error. Raises
        :class:`SdListError` when nothing usable arrived within ``wait`` seconds and
        :class:`PlaybackBusyError` while a recording is played (its frames use the same reliable layer).
        """
        if self.playback_active:
            raise PlaybackBusyError("a recording is being played")
        async with self._sd_session() as (session, collected):
            request = build_guarded(session.id, CLASS_SD, SUB_SD_LIST)
            deadline = time.monotonic() + wait
            next_send = 0.0
            partial: tuple[int, int] | None = None  # (entries, announced) of the best datagram so far
            last_stored, last_progress = session.reliable.stored, time.monotonic()
            while True:
                if time.monotonic() >= next_send:
                    session.send(request)
                    next_send = time.monotonic() + LIST_RESEND
                await asyncio.sleep(min(LIST_POLL, max(deadline - time.monotonic(), 0.0)))
                # Every complete list datagram that arrived (a long list is ONE datagram in several
                # reliable frames, re-sent until acknowledged): complete when it holds all the entries
                # its header announces.
                for rec in collected:
                    if (rec.cls, rec.sub) == (CLASS_SD, SUB_SD_LIST) and rec.payload:
                        files, declared = parse_sd_files(rec.payload)
                        if len(files) >= declared:
                            return files
                        if partial is None or len(files) >= partial[0]:
                            partial = (len(files), declared)
                if session.reliable.stored != last_stored:  # new fragments keep arriving: keep waiting
                    last_stored, last_progress = session.reliable.stored, time.monotonic()
                if time.monotonic() >= deadline or time.monotonic() - last_progress > LIST_STALL:
                    break
            if partial is not None:
                raise SdListError(f"recordings list incomplete: only {partial[0]} of {partial[1]} entries arrived")
            if any((r.cls, r.sub) == (CLASS_SD, SUB_SD_LIST) for r in collected):
                # Only the empty acknowledgement arrived. That is an empty list only when the card
                # shows no used space; otherwise a lost list would look like "0 recordings".
                try:
                    card = await self._read_sd_record(session, collected, SD_READ_WAIT)
                except SettingNotAcknowledged as err:
                    raise SdListError("no list arrived and the card state is unknown") from err
                if card.card_present and card.total_mib > card.free_mib:
                    raise SdListError("the card holds data but no list arrived")
                return []
            raise SdListError("camera did not deliver the recordings list")

    async def async_reboot(self) -> None:
        """Restart the camera (class 0x50 / sub 0, empty), sent twice 200 ms apart; no answer comes.

        The camera restarts and its UDP session port changes: the session is closed here and the next
        use searches again. Rebooting is harmless, the camera recovers on its own.
        """
        async with self._write_lock:
            session = await self._async_session()
            request = build_guarded(session.id, CLASS_REBOOT, SUB_REBOOT)
            self._log_control("tx", parse_control(RECORD_CONTROL, request))
            session.send(request)
            await asyncio.sleep(REBOOT_GAP)
            session.send(request)
            await self.async_close()  # the session is gone with the reboot
            self.camera_info = None  # the port will be a new one: search again

    @property
    def transfer_active(self) -> bool:
        """True while a recording is being downloaded."""
        return self._transfer_lock.locked()

    @property
    def playback_active(self) -> bool:
        """True while a recording is played (it excludes a download and a list read)."""
        return self._playing

    @asynccontextmanager
    async def async_play_sd_file(
        self,
        name: str,
        *,
        start: int = 0,
        before_start: Callable[[], None] | None = None,
        first_frame_wait: float | None = None,
        end_after: float | None = None,
        max_seconds: float | None = None,
    ) -> AsyncIterator[PlaybackSession]:
        """Play the recording ``name``: the camera streams its pictures, ``PlaybackSession.frames()`` yields them.

        Class 0x0f / sub 3 op 3 on the shared session, under the transfer lock (a download, another
        playback and a format exclude each other; :class:`PlaybackBusyError` when it is taken). A live
        stream on the session is switched off first: the camera does one or the other on one session.
        The request is sent again once after ``first_frame_wait`` and then :class:`PlaybackNoDataError`
        is raised (a camera build without playback). Leaving the context ALWAYS stops the camera (op 5,
        sent twice), also after an error or a cancellation. The pictures end after ``end_after`` seconds
        of silence (the recording is over) or after ``max_seconds``.
        """
        build_sd_play(0, PLAY_OP_PLAY, start, name)  # validates the name before anything else happens
        if self._transfer_lock.locked():
            raise PlaybackBusyError("a download or another playback is running")
        first_frame_wait = PLAY_FIRST_FRAME_WAIT if first_frame_wait is None else first_frame_wait
        end_after = PLAY_END_AFTER if end_after is None else end_after
        async with self._transfer_lock:
            if before_start is not None:
                before_start()
            async with self._sd_session() as (session, _collected):
                first_demand = last_bump = session.last_demand
                sink = session.playback = PlaybackSink(session.id)
                self._playing = True
                try:
                    await self.async_stop_stream()  # one session: playback and live do not mix
                    first = await self._start_playback(session, sink, name, start, first_frame_wait)
                    playing = PlaybackSession(session, sink, first, end_after, max_seconds)
                    yield playing
                finally:
                    session.playback = None
                    self._playing = False
                    last_bump = session.last_demand
                    try:
                        await self._stop_playback(session)
                    finally:
                        if session.last_demand == last_bump:  # nobody else used it: let the session be released
                            session.last_demand = first_demand

    @staticmethod
    async def _start_playback(
        session: _Session, sink: PlaybackSink, name: str, start: int, first_frame_wait: float
    ) -> bytes:
        """Send the play request and return the first picture (the request is repeated once)."""
        for _attempt in range(2):
            session.send(build_sd_play(session.id, PLAY_OP_PLAY, start, name))
            first = await sink.next(first_frame_wait)
            if first is not None:
                return first
        raise PlaybackNoDataError("the camera does not deliver a playback stream")

    @staticmethod
    async def _stop_playback(session: _Session) -> None:
        """Tell the camera to stop streaming: op 5 twice, 100 ms apart (the second also when cancelled)."""
        request = build_sd_play(session.id, PLAY_OP_STOP)
        session.send(request)
        try:
            await asyncio.sleep(PLAY_STOP_GAP)
        finally:
            session.send(request)

    async def async_download_sd_file(
        self,
        name: str,
        write: Callable[[bytes], Awaitable[None]],
        progress: Callable[[int, int], None] | None = None,
        *,
        before_start: Callable[[], None] | None = None,
        on_total: Callable[[int], Awaitable[None]] | None = None,
        max_bytes: int | None = None,
        timeout: float | None = None,
    ) -> int:
        """Read the recording ``name`` chunk by chunk and return the number of bytes written.

        The request is class 0x0f / sub 6 ``{name, offset}``; the camera answers with ONE chunk
        (class 0x0f / sub 7, ``{name, offset, len, data}``) per request, so the next offset
        (``offset += len``) is requested. The ``Size`` of the recordings list is NOT the file length (it is
        far too small and the camera keeps delivering beyond it): the length is the RIFF size in the AVI
        header of the first chunk (+ 8). If that is not usable (no RIFF, 0, larger than ``max_bytes``, a clip
        still being recorded) the end is the first chunk of length 0 (EOF). ``max_bytes`` is a hard cap
        (:class:`SdDownloadTooLarge`), ``timeout`` caps the whole transfer. ``on_total`` is awaited once with
        the announced length (it may raise to refuse the download, e.g. when it does not fit the cache);
        ``progress`` gets ``(done, total)``, total 0 while unknown. ``write`` receives the data in order.
        A chunk that does not arrive is asked for again (:data:`CHUNK_RETRIES` times);
        :class:`SdDownloadNoData` when the first chunk never comes, :class:`SdDownloadStalled` later or
        when the time cap ran out. Read-only towards the card; one download at a time. ``before_start`` is
        called inside the transfer lock, before a session is opened (it may raise to refuse the download,
        e.g. during a format).
        """
        build_sd_download(0, name, 0)  # validates the name before a session is opened
        max_bytes = max_bytes or DOWNLOAD_MAX_BYTES  # (the defaults are read now so that tests can change them)
        deadline = time.monotonic() + (timeout or DOWNLOAD_TIMEOUT)
        async with self._transfer_lock:
            if before_start is not None:
                before_start()
            return await self._download_locked(name, write, progress, on_total, max_bytes, deadline)

    async def _download_locked(
        self,
        name: str,
        write: Callable[[bytes], Awaitable[None]],
        progress: Callable[[int, int], None] | None,
        on_total: Callable[[int], Awaitable[None]] | None,
        max_bytes: int,
        deadline: float,
    ) -> int:
        """The chunk loop of :meth:`async_download_sd_file` (the transfer lock is held)."""
        async with self._sd_session() as (session, collected):
            done = total = 0
            first_demand = last_bump = session.last_demand
            try:
                while total == 0 or done < total:
                    if done >= max_bytes:
                        raise SdDownloadTooLarge(f"the recording did not end within {max_bytes} bytes")
                    chunk = await self._fetch_chunk(session, collected, name, done, deadline)
                    if chunk is None:
                        if done == 0:
                            raise SdDownloadNoData("the camera does not deliver the recording")
                        raise SdDownloadStalled(f"the download stalled at {done} bytes")
                    if not chunk:  # EOF: the file ends here
                        if done == 0:
                            raise SdDownloadNoData("the recording is empty")
                        break
                    if done == 0:
                        total = riff_total(chunk, max_bytes)
                        if total and on_total is not None:
                            await on_total(total)
                    if total:
                        chunk = chunk[: total - done]  # do not write past the announced end
                    await write(chunk)
                    done += len(chunk)
                    session.last_demand = last_bump = time.monotonic()  # a long transfer keeps the session open
                    if progress is not None:
                        progress(done, total)
            finally:
                if session.last_demand == last_bump:  # nobody else used the session: let it be released
                    session.last_demand = first_demand
            return done

    async def _fetch_chunk(
        self, session: _Session, collected: list[ControlRecord], name: str, offset: int, deadline: float
    ) -> bytes | None:
        """Request the chunk at ``offset`` and return its data; None when it never arrives."""
        collected.clear()  # only this chunk's answer matters (and the list must not grow with the file)
        found: list[bytes] = []

        def got() -> bool:
            for rec in collected:
                if (rec.cls, rec.sub) == (CLASS_SD, SUB_SD_CHUNK):
                    parsed = parse_sd_chunk(rec.payload, name)
                    if parsed is not None and parsed[0] == offset:
                        found.append(parsed[1])
                        return True
            return False

        for _ in range(CHUNK_RETRIES + 1):
            session.send(build_sd_download(session.id, name, offset))
            if await self._wait_until(got, min(CHUNK_WAIT, max(deadline - time.monotonic(), 0.0))):
                return found[0]
            if time.monotonic() >= deadline:
                break
        return None

    async def async_set_sd_config(self, change: SdMutation) -> SdConfig:
        """Change record settings by read-modify-write and return the config read back.

        The current record is read, only the settings named by ``change`` are replaced (everything
        else is echoed), the full 120 bytes are sent once (and once more when nothing answered, the
        write is idempotent) and the camera's re-sent record decides. The caller compares the result
        with :meth:`SdMutation.matches` (a mismatch is not an error here). Derived from static
        analysis, not verified on real hardware. Raises :class:`SdValueError` / :class:`SdNoCardError`
        before anything is sent, :class:`SettingNotAcknowledged` when the camera stays silent.
        """
        change.validate()
        async with self._write_lock, self._sd_session() as (session, collected):
            current = await self._read_sd_record(session, collected, SD_READ_WAIT)
            payload = with_changes(current, change)
            request = build_guarded(session.id, CLASS_SD, SUB_SD_WRITE, payload)
            self._log_control("tx", parse_control(RECORD_CONTROL, request))
            start = len(collected)
            observed: SdConfig | None = None
            for attempt in range(2):
                session.send(request)
                step = RESEND_AFTER if attempt == 0 else SD_VERIFY_WAIT
                seen: list[ControlRecord] = []

                def pushed(seen=seen, start=start) -> bool:
                    rec = self._payload_record(collected, CLASS_SD, SUB_SD_READ, start)
                    if rec is not None:
                        seen.append(rec)
                    return rec is not None

                if await self._wait_until(pushed, step):
                    observed = parse_sd_config(seen[0].payload)
                    break
            if observed is None:  # no re-sent record: ask once before giving up
                observed = await self._read_sd_record(session, collected, SD_READ_WAIT)
            if not change.matches(observed):
                await asyncio.sleep(SD_SETTLE)  # the camera may need a moment to apply the values
                observed = await self._read_sd_record(session, collected, SD_READ_WAIT)
            return observed

    async def async_format_sd(
        self,
        *,
        confirm_erase: bool = False,
        poll_timeout: float = FORMAT_POLL_TIMEOUT,
        poll_interval: float = FORMAT_POLL_INTERVAL,
    ) -> tuple[SdConfig, SdConfig]:
        """ERASE the SD card (class 0x0f / sub 4) and return the records before and after.

        Without ``confirm_erase`` this raises before a session is opened or any record is built.
        Refuses with :class:`SdNoCardError` when no card is present. The empty format record is sent
        exactly twice 100 ms apart, then the card is polled until the free space equals the
        capacity; :class:`SdFormatNotVerified` when it never does within ``poll_timeout``.
        The caller (the guarded button) is responsible for the user's arming.
        """
        build_guarded(0, CLASS_SD, SUB_SD_FORMAT, confirm_erase=confirm_erase)  # refuses without confirmation
        async with self._write_lock, self._sd_session() as (session, collected):
            before = await self._read_sd_record(session, collected, SD_READ_WAIT)
            if not before.card_present:
                raise SdNoCardError("no SD card present")
            request = build_guarded(session.id, CLASS_SD, SUB_SD_FORMAT, confirm_erase=confirm_erase)
            self._log_control("tx", parse_control(RECORD_CONTROL, request))
            session.send(request)  # the one place that sends the format record: twice, as documented
            await asyncio.sleep(FORMAT_GAP)
            session.send(request)
            deadline = time.monotonic() + poll_timeout
            after = before
            while time.monotonic() < deadline:
                await asyncio.sleep(poll_interval)
                try:
                    after = await self._read_sd_record(session, collected, SD_READ_WAIT)
                except SettingNotAcknowledged:
                    continue  # busy camera: keep polling until the deadline
                if after.card_present and after.free_raw == after.size_raw:
                    return before, after
            raise SdFormatNotVerified("the card did not report all space free after the format")

    async def _read_ir_record(self, session: _Session, collected: list[ControlRecord], wait: float) -> IrSchedule:
        """Request the settings record (0x13 / 1) and decode its schedule.

        Raises :class:`SettingNotAcknowledged` when the camera does not answer.
        """
        start = len(collected)
        session.send(build_status_request(session.id, CLASS_SETTINGS, SUB_SETTINGS_READ))
        found: list[ControlRecord] = []

        def got() -> bool:
            rec = self._latest_payload_record(collected, CLASS_SETTINGS, SUB_SETTINGS_READ, start)
            if rec is not None:
                found.append(rec)
            return rec is not None

        if not await self._wait_until(got, wait):
            raise SettingNotAcknowledged("camera did not answer the settings read")
        return parse_ir_schedule(found[0].payload)

    async def async_read_ir_schedule(self) -> IrSchedule:
        """Read the night-vision schedule (the settings record 0x13 / 1)."""
        async with self._sd_session() as (session, collected):
            return await self._read_ir_record(session, collected, SD_READ_WAIT)

    async def async_set_ir_schedule(self, change: IrChange) -> IrSchedule:
        """Set the night-vision schedule by read-modify-write and return the schedule read back.

        The settings record the camera reported is sent back as 0x13 / 2 with only the mode and the
        three mask words replaced; the write is acknowledged by the camera and verified through its
        pushed record or an explicit read. Idempotent: resent once when not acknowledged. The caller
        compares the result with :meth:`IrChange.matches`. Derived from static analysis, not
        verified on real hardware.
        """
        change.validate()  # before anything is sent
        async with self._write_lock, self._sd_session() as (session, collected):
            current = await self._read_ir_record(session, collected, SD_READ_WAIT)
            mode, words = change.target(current)
            request = build_guarded(session.id, CLASS_IR, SUB_IR_SET, ir_with_schedule(current, mode, words))
            self._log_control("tx", parse_control(RECORD_CONTROL, request))
            mark = len(collected)

            def acked() -> bool:
                return any(r.type == RECORD_CONTROL_RESPONSE and r.cls == CLASS_SETTINGS for r in collected[mark:])

            session.send(request)
            if not await self._wait_until(acked, RESEND_AFTER):
                session.send(request)  # idempotent: a lost datagram is retried once
                if not await self._wait_until(acked, ACK_WAIT - RESEND_AFTER):
                    raise SettingNotAcknowledged("camera did not acknowledge the schedule write")
            # The camera pushes the settings record after a write: give it a moment, else read once.
            await self._wait_until(
                lambda: self._latest_payload_record(collected, CLASS_SETTINGS, SUB_SETTINGS_READ, mark) is not None,
                SD_VERIFY_WAIT,
            )
            pushed = self._latest_payload_record(collected, CLASS_SETTINGS, SUB_SETTINGS_READ, mark)
            observed = (
                parse_ir_schedule(pushed.payload)
                if pushed is not None
                else await self._read_ir_record(session, collected, SD_READ_WAIT)
            )
            if not change.matches(observed):
                await asyncio.sleep(SD_SETTLE)  # the camera may need a moment to apply the schedule
                observed = await self._read_ir_record(session, collected, SD_READ_WAIT)
            return observed

    @staticmethod
    def _latest_payload_record(
        collected: list[ControlRecord], cls: int, sub: int, start: int
    ) -> ControlRecord | None:
        """The last record of (cls, sub) with a payload at or after ``start``."""
        for rec in reversed(collected[start:]):
            if (rec.cls, rec.sub) == (cls, sub) and rec.payload:
                return rec
        return None

    def set_password(self, password: str | None) -> None:
        """Use ``password`` for every later login (in place, the session is kept).

        ``None`` forgets the accepted password, so the factory default 8888 and
        the empty password are tried again. Used after a password change and for
        its rollback; the running session stays valid (the camera keeps it).
        """
        self._password = password
        self.accepted_password = password

    async def async_change_password(self, new: str) -> None:
        """Change the camera password from the accepted one to ``new``.

        Sends the class 0x12 / sub 1 record twice (0 and +100 ms) and waits
        for the acknowledgement. The running session
        and its subscribers are not touched. Does **not** call
        :meth:`set_password`: the caller decides after verifying the result, so
        a failed attempt cannot corrupt the client.

        Raises ``ValueError`` (a validation key such as ``password_empty``, no
        value), :class:`AuthError` when the current password is unknown and
        :class:`SettingNotAcknowledged` when the camera did not answer (its
        state is unknown). Neither passwords nor payloads are logged.
        """
        async with self._write_lock:
            session = await self._async_session()  # also learns accepted_password
            old = self.accepted_password
            if old is None:
                raise AuthError("the current camera password is unknown")
            error = validate_new_password(new, old)
            if error is not None:
                raise ValueError(error)
            collected: list[ControlRecord] = []
            session.collectors.append(collected)
            try:
                command = change_password_command(old, new)
                raw = build_setting_command(session.id, command.cls, command.sub, command.payload)
                self._log_control("tx", parse_control(RECORD_CONTROL, raw))
                session.send(raw)
                await asyncio.sleep(PASSWORD_RESEND_GAP)
                session.send(raw)  # identical duplicate; harmless once the change is applied

                def acked() -> bool:
                    return any(r.type == RECORD_CONTROL_RESPONSE and r.cls == CLASS_PASSWORD for r in collected)

                if not await self._wait_until(acked, ACK_WAIT):
                    raise SettingNotAcknowledged("camera did not acknowledge the password change")
            finally:
                if collected in session.collectors:
                    session.collectors.remove(collected)

    async def _send_and_wait_ack(
        self, session: _Session, collected: list[ControlRecord], raw: bytes, cls: int, toggle: bool
    ) -> None:
        """Send ``raw`` and wait for its acknowledgement; see :meth:`async_send_setting`."""

        def acked() -> bool:
            return any(r.type == RECORD_CONTROL_RESPONSE and r.cls == cls for r in collected)

        session.send(raw)
        first_wait = ACK_WAIT if toggle else RESEND_AFTER
        if await self._wait_until(acked, first_wait):
            return
        if not toggle:
            session.send(raw)  # idempotent: a lost datagram is retried once
            if await self._wait_until(acked, ACK_WAIT - RESEND_AFTER):
                return
        raise SettingNotAcknowledged(
            f"camera did not acknowledge command 0x{cls:x}; its state is unknown"
        )

    async def _confirm(self, session: _Session, confirm: Callable[[CameraStatus], bool] | None) -> bool:
        """Wait for the status to satisfy ``confirm`` (push first, then one read)."""
        if confirm is None:
            return True
        if await self._wait_until(lambda: confirm(self.status), CONFIRM_WAIT):
            return True
        session.send(build_status_request(session.id, CLASS_SETTINGS, SUB_SETTINGS_READ))
        await self._wait_until(lambda: confirm(self.status), CONFIRM_READ_WAIT)
        return confirm(self.status)

    @staticmethod
    async def _wait_until(condition: Callable[[], bool], timeout: float) -> bool:
        """Poll ``condition`` until it holds or ``timeout`` seconds passed."""
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_POLL_STEP)
        return True

    def _log_control(self, direction: str, record: ControlRecord) -> None:
        """Append a control record to the diagnostics log.

        The payload of the Wi-Fi record (neighbouring WLAN names) and of every
        credential command (passwords) is dropped; only its length is kept.
        """
        length = len(record.payload)
        if direction == "tx" and is_credential_command(record.cls, record.sub):
            # Passwords: keep class, sub and length, never the payload (or the raw record).
            record = ControlRecord(record.type, record.session, record.cls, record.sub, b"", b"")
        if direction == "rx" and not self.log_private and (record.cls, record.sub) in _PRIVATE_RECORDS:
            record = ControlRecord(record.type, record.session, record.cls, record.sub, b"", b"")
        self.control_log.append(LoggedControl(time.time(), direction, record, length))


def local_ip_for(dst: str) -> str | None:
    """Local address the OS uses to reach ``dst`` (UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((dst, 9))
            return s.getsockname()[0]
    except OSError:
        return None
