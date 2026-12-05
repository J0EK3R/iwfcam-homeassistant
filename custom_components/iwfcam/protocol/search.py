"""LAN device search (UDP port 10104).

The 20-byte request is sent unicast and/or broadcast every 500 ms until the
camera answers. The 76-byte reply announces the UDP port of the session
service, which changes whenever the camera restarts, therefore a search is done
before every login. Port of ``internal/protocol/search.go``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import struct
from dataclasses import dataclass

from .packet import (
    CMD_SEARCH_REPLY,
    CMD_SEARCH_REQUEST,
    DEFAULT_SEARCH_PORT,
    MAGIC_LOGIN,
    ShortPacketError,
    build_login_header,
    c_string,
)

_LOGGER = logging.getLogger(__name__)

# Offsets inside a search reply datagram (absolute) and of the first item.
_ITEM_OFFSET = 0x10  # first item starts after header(8) + u32 1 + u32 count
_ITEM_LEN = 0x3C  # 60 bytes; 68 when the extension flag at +0x3b is set
_REPLY_MIN = _ITEM_OFFSET + _ITEM_LEN


class CameraNotFoundError(Exception):
    """Raised when no matching camera answered the search."""


@dataclass(slots=True, frozen=True)
class CameraInfo:
    """One search reply item."""

    version: int  # item +0x00: format version (>= 0x100 means hash_level is valid)
    id1: int  # item +0x04: server id 1 (0 while never logged in to a vendor server)
    id2: int  # item +0x08: server id 2; both ids are echoed in the login request
    port: int  # item +0x12 (BE): UDP port of the session service
    ip: str  # item +0x14: LAN IPv4 address of the camera
    uid: str  # item +0x18: 32-byte NUL terminated device id
    http_port: int  # item +0x38 (BE): advertised second port (closed on tested camera)
    hash_level: int  # item +0x3a: non-zero when the hashed password is understood


async def resolve_host(host: str) -> str:
    """Return the IPv4 address of ``host``.

    An IPv4 literal passes through unchanged; anything else is looked up
    (for example ``MiniCAM1.fritz.box``). The camera protocol is IPv4 only.
    Raises ``OSError`` (``socket.gaierror``) when the name cannot be resolved.
    """
    try:
        ipaddress.IPv4Address(host)
        return host  # already an address, no lookup needed
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_DGRAM)
    return infos[0][4][0]


def build_search_request() -> bytes:
    """Return the 20-byte request: header (cmd 0x000b, length 12) + u32 1, 0, 0."""
    packet = build_login_header(CMD_SEARCH_REQUEST, 12)
    packet += struct.pack("<III", 1, 0, 0)
    return bytes(packet)


def parse_search_reply(datagram: bytes) -> CameraInfo:
    """Parse a search reply (cmd 0x000c) and return its first item.

    Raises :class:`ShortPacketError` for anything that is not a valid reply.
    """
    if (
        len(datagram) < _REPLY_MIN
        or datagram[:4] != MAGIC_LOGIN
        or struct.unpack_from("<H", datagram, 4)[0] != CMD_SEARCH_REPLY
    ):
        raise ShortPacketError("not a search reply")
    if struct.unpack_from("<I", datagram, 0x0C)[0] == 0:  # item count
        raise ShortPacketError("search reply without item")
    item = datagram[_ITEM_OFFSET:]
    version, id1, id2 = struct.unpack_from("<III", item, 0x00)
    (port,) = struct.unpack_from(">H", item, 0x12)  # network byte order
    ip = str(ipaddress.IPv4Address(item[0x14:0x18]))
    uid = c_string(item[0x18:0x38])
    (http_port,) = struct.unpack_from(">H", item, 0x38)
    hash_level = item[0x3A] if version >= 0x100 else 0
    return CameraInfo(version, id1, id2, port, ip, uid, http_port, hash_level)


class _SearchProtocol(asyncio.DatagramProtocol):
    """Collects search replies and hands matching ones to a callback."""

    def __init__(self, on_reply) -> None:
        self._on_reply = on_reply

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D401
        try:
            info = parse_search_reply(data)
        except ShortPacketError:
            return  # foreign datagram: ignore
        self._on_reply(info, addr[0])


async def async_search(
    host: str | None = None,
    *,
    uid: str | None = None,
    port: int = DEFAULT_SEARCH_PORT,
    broadcast: str = "255.255.255.255",
    timeout: float = 5.0,
    interval: float = 0.5,
    broadcast_after: float = 2.0,
    collect_all: bool = False,
) -> list[CameraInfo]:
    """Search for cameras.

    * ``host`` may be an IPv4 address or a host name (resolved on every call,
      the address may change with DHCP).
    * With ``host`` the request is sent unicast every ``interval`` and, after
      ``broadcast_after`` seconds, additionally as broadcast (the camera may
      have changed its address). Only replies from that host are accepted.
    * Without ``host`` only the broadcast is used; ``uid`` filters the replies.
    * With ``collect_all`` the search runs for the whole ``timeout`` and returns
      every camera that answered (used by the config flow); otherwise it returns
      as soon as the first matching camera answered.

    Raises :class:`CameraNotFoundError` when nothing matched.
    """
    if host:
        try:
            host = await resolve_host(host)
        except OSError as err:
            raise CameraNotFoundError(f"cannot resolve host {host!r}: {err}") from err
    loop = asyncio.get_running_loop()
    found: dict[str, CameraInfo] = {}
    first = loop.create_future()

    def on_reply(info: CameraInfo, src_ip: str) -> None:
        # Accept the reply when it comes from (or describes) the configured host,
        # or - without host - when the UID filter matches.
        if host:
            if src_ip != host and info.ip != host:
                return
        elif uid and info.uid != uid:
            return
        found[info.uid or info.ip] = info
        if not first.done():
            first.set_result(info)

    # An ordinary ephemeral port is enough: the camera answers to the sender.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", 0))
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _SearchProtocol(on_reply), sock=sock
    )
    request = build_search_request()
    start = loop.time()
    try:
        while True:
            elapsed = loop.time() - start
            if elapsed >= timeout:
                break
            if host:
                _send(transport, request, (host, port))
            if not host or elapsed >= broadcast_after:
                _send(transport, request, (broadcast, port))
            wait = min(interval, timeout - elapsed)
            if collect_all:
                await asyncio.sleep(wait)
                continue
            try:
                await asyncio.wait_for(asyncio.shield(first), wait)
                break  # first matching reply arrived
            except TimeoutError:
                continue  # resend
    finally:
        transport.close()
    if not found:
        raise CameraNotFoundError(f"no camera answered (host={host!r}, uid={uid!r})")
    return list(found.values())


def _send(transport: asyncio.DatagramTransport, data: bytes, addr: tuple[str, int]) -> None:
    """Send one datagram; errors are only logged because the next round retries."""
    try:
        transport.sendto(data, addr)
    except OSError as err:
        _LOGGER.debug("search request to %s failed: %s", addr, err)
