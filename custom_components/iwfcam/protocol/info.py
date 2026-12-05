"""Second discovery service of the camera on UDP 17900 (device information).

Found in captures of the official app. The app sends 8-byte requests
``00 00 <seq> <type> 08 00 00 00`` (type 2 or 3) from and to port 17900; the
camera answers without any login with a 240-byte record::

    0x00 u8 5 | 0x02 u8 seq | 0x04 u32 length (0xf0)
    0x14 IPv4 address | 0x18 netmask | 0x20 gateway | 0x24 MAC (6 bytes)
    0x2c firmware string (e.g. "1.5.12 A BH&C")
    0x3c, 0x5c, 0x7c, 0x9c vendor servers (32 bytes each)
    0xbc UID (32 bytes) | 0xe2 a short string equal to the factory password

The MAC address lets Home Assistant merge the camera device with the device of
the router integration (e.g. FRITZ!Box Tools), which knows the camera by MAC.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from dataclasses import dataclass

_LOGGER = logging.getLogger(__name__)

INFO_PORT = 17900
INFO_REPLY_LEN = 0xF0  # 240 bytes

# Request: seq 1, type 3, length 8 (as sent by the app).
_REQUEST = bytes([0x00, 0x00, 0x01, 0x03, 0x08, 0x00, 0x00, 0x00])


@dataclass(slots=True, frozen=True)
class DeviceDetails:
    """Decoded fields of the 17900 answer."""

    ip: str
    netmask: str
    gateway: str
    mac: str  # lower case, colon separated (Home Assistant's format)
    firmware: str
    uid: str
    servers: tuple[str, ...]


def parse_device_info(data: bytes) -> DeviceDetails:
    """Decode a 17900 answer; raises ValueError for anything else."""
    if len(data) < INFO_REPLY_LEN or data[0] != 0x05:
        raise ValueError("not a device info record")

    def ip(off: int) -> str:
        return ".".join(str(b) for b in data[off : off + 4])

    def text(off: int, length: int) -> str:
        return data[off : off + length].split(b"\x00")[0].decode("ascii", "replace").strip()

    return DeviceDetails(
        ip=ip(0x14),
        netmask=ip(0x18),
        gateway=ip(0x20),
        mac=":".join(f"{b:02x}" for b in data[0x24:0x2A]),
        # The string ends with a separator on the tested camera ("1.5.12 A BH&C,").
        firmware=text(0x2C, 16).rstrip(","),
        uid=text(0xBC, 32),
        servers=tuple(s for s in (text(o, 32) for o in (0x3C, 0x5C, 0x7C, 0x9C)) if s),
    )


class _InfoProtocol(asyncio.DatagramProtocol):
    """Resolves a future with the first device info answer from the host."""

    def __init__(self, host: str, future: asyncio.Future) -> None:
        self._host = host
        self._future = future

    def datagram_received(self, data: bytes, addr) -> None:
        if addr[0] != self._host or self._future.done():
            return
        try:
            self._future.set_result(parse_device_info(data))
        except ValueError:
            pass  # foreign datagram


async def async_query_device_info(
    host: str, *, port: int = INFO_PORT, timeout: float = 2.0, attempts: int = 3
) -> DeviceDetails:
    """Ask the camera for its device information (no login needed).

    The app uses 17900 as source port; the request is sent from an ephemeral
    port first and, without answer, from port 17900 (if that port is free).
    Raises TimeoutError when the camera does not answer.
    """
    loop = asyncio.get_running_loop()
    for local_port in (0, port):
        future: asyncio.Future = loop.create_future()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("0.0.0.0", local_port))
        except OSError as err:
            sock.close()
            _LOGGER.debug("cannot bind UDP %d: %s", local_port, err)
            continue
        transport, _ = await loop.create_datagram_endpoint(
            lambda f=future: _InfoProtocol(host, f), sock=sock
        )
        try:
            for _ in range(attempts):
                transport.sendto(_REQUEST, (host, port))
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout / attempts)
                except TimeoutError:
                    continue
        finally:
            transport.close()
    raise TimeoutError(f"no device info from {host}")
