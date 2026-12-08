"""Firmware helpers: model string parsing, RBL image check, OTA trigger and the vendor update query.

This is a Python port of the firmware part of
https://github.com/J0EK3R/iwfcam-bridge (``internal/vendorfw``, ``internal/rbl`` and
``internal/protocol/ota.go``). It has no Home Assistant dependency.

IMPORTANT LIMITATIONS

* The vendor update service answers with the **single latest** upgrade for the
  installed version it is asked about. It has no endpoint that lists releases,
  so only "the latest official firmware" can be shown or installed, never an
  arbitrary older one.
* The OTA trigger (class ``0x1a`` / sub ``3``) was reconstructed from static
  firmware analysis and has only been exercised against a simulator. Flashing a
  real camera is unvalidated and can brick it (no A/B partition, recovery only
  over the hardware UART).

The model string the camera reports on UDP 17900 looks like ``1.5.12 A BH&C``:
``<version> <middle token> <model tag>``. Stock images carry the middle token
``A``; a patched image reports another one (see :func:`is_custom_model`).

No firmware is shipped with this repository and no camera identifier (UID, MAC)
is part of any request.
"""

from __future__ import annotations

import binascii
import struct
from dataclasses import dataclass, replace

import aiohttp

# Default update server: a dotted IP on port 808. The service answers a host name
# in the Host header with a 403 filing block, so the Host header must be the
# dotted IP without the port (see :func:`_host_header`).
DEFAULT_UPDATE_URL = "http://47.105.85.47:808"

# User-Agent the update service is queried with.
USER_AGENT = "iWFCam App"

# Size of the RBL OTA header and the offsets of its fields (all little endian).
RBL_HEADER_LEN = 96

# Memory-safety cap for one download (64 MiB). The real partition size is unknown;
# the camera checks it itself, so this only stops an unbounded server answer.
MAX_IMAGE_BYTES = 64 * 1024 * 1024

# Layout of the OTA trigger record (control class 0x1a, sub 3).
CLASS_DEVICE = 0x1A
SUB_OTA_TRIGGER = 3
_OTA_PAYLOAD_LEN = 0xCC  # total payload length
_OTA_URL_OFFSET = 4  # the URL starts after the opcode byte and 3 reserved bytes
_OTA_URL_FIELD_LEN = 0x98  # size of the URL field (incl. the terminating NUL)
_OTA_OPCODE_START = 0x01  # byte 0: start the download (0x00 would be a status poll)

# The middle token of a stock model string.
STOCK_MIDDLE_TOKEN = "A"

# Installed version the "latest regardless of installed version" query pretends
# to run (1.5.0). It must be non-zero (the service answers 204 to CurrVer 0) and
# below every real release; 1.5.0 is known to be answered with the latest offer.
BASELINE_VERSION = (1 << 24) | (5 << 16)

_MAX_MODEL_LEN = 60  # the vendor client cuts the model string head here
_MAX_TAG_LEN = 7  # characters of the model tag that are used


class FirmwareError(Exception):
    """A firmware operation failed (bad model string, bad image, server error)."""


@dataclass(frozen=True, slots=True)
class UpdateParams:
    """Identifiers the update server keys its answer on (derived from the model string only)."""

    upk_type: int  # numeric model family
    type_string: str  # model family string, e.g. "bk30w_unk_BH"
    curr_ver: int  # installed version packed a<<24 | b<<16 | c<<8 | d


@dataclass(frozen=True, slots=True)
class Offer:
    """The latest official upgrade the server offers for a version."""

    id: int  # server side record id, needed for the download
    ver_code: int  # packed version of the offered firmware
    file_name: str  # original file name of the image
    memo: str  # release note
    release_time: str  # release time as sent by the server

    @property
    def version(self) -> str:
        """Offered version as dotted text, e.g. ``1.5.12``."""
        return format_version(self.ver_code)


def parse_version(text: str) -> int:
    """Pack a dotted version ``a.b.c[.d]`` into ``a<<24 | b<<16 | c<<8 | d``.

    Parts may carry trailing non-digits (ignored); missing parts are 0.
    ``FirmwareError`` when there is no usable first part.
    """
    value = 0
    parts = 0
    for index, part in enumerate(text.split(".")[:4]):
        digits = ""
        for ch in part:
            if not ch.isdigit():
                break
            digits += ch
        if not digits or int(digits) > 255:
            break
        value |= int(digits) << (24 - 8 * index)
        parts += 1
    if parts == 0:
        raise FirmwareError(f"model string has no parsable version: {text!r}")
    return value


def format_version(value: int) -> str:
    """Render a packed version as dotted text without a trailing zero fourth part."""
    a, b, c, d = value >> 24, (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF
    return f"{a}.{b}.{c}" if d == 0 else f"{a}.{b}.{c}.{d}"


def _model_head(model: str) -> str:
    """The model string without a trailing ``,...`` part, cut to the vendor's length limit."""
    return model.split(",", 1)[0][:_MAX_MODEL_LEN].strip()


def installed_version(model: str) -> str:
    """Dotted installed version from a model string such as ``1.5.12 A BH&C``."""
    return format_version(parse_version(_model_head(model).split(" ", 1)[0]))


def is_custom_model(model: str) -> bool | None:
    """True when the middle token of the model string differs from the stock token ``A``.

    Patched images report e.g. ``1.5.12 B BH&C``. No particular letter is
    treated as "ours": anything other than ``A`` counts as custom. ``None``
    when the string has no middle token (fewer than three words), so the
    answer is unknown.
    """
    words = _model_head(model).split()
    if len(words) < 3:
        return None
    return words[1] != STOCK_MIDDLE_TOKEN


def model_token(model: str) -> str | None:
    """The middle token of a model string such as ``1.5.12 A BH&C`` (``A``), any length.

    Patched builds may report a multi-character token (for example ``C01``), so
    the word is returned as is. ``None`` when the string has no middle token
    (empty, or fewer than three words), the same rule as :func:`is_custom_model`.
    """
    words = _model_head(model).split()
    return words[1] if len(words) >= 3 else None


def parse_model(model: str) -> UpdateParams:
    """Derive the update query parameters from the model string.

    The part before the first space is the version; the last word, cut to 7
    characters, is the model tag. A tag starting ``B9`` selects type 101 /
    ``ipc_bk30w_b9``, any other tag type 99 / ``bk30w_unk_<tag>`` (the tag is cut
    at a ``&``: the vendor client sends it unescaped, so the server only sees
    the part before it). A string without a space selects type 100 /
    ``ipc_bk30w_comm``.
    """
    head = _model_head(model)
    version_text, _, rest = head.partition(" ")
    curr_ver = parse_version(version_text)
    if not rest.strip():
        return UpdateParams(100, "ipc_bk30w_comm", curr_ver)
    tag = rest.strip().split(" ")[-1][:_MAX_TAG_LEN]
    if tag.startswith("B9"):
        return UpdateParams(0x65, "ipc_bk30w_b9", curr_ver)
    return UpdateParams(99, "bk30w_unk_" + tag.split("&", 1)[0], curr_ver)


def verify_rbl(image: bytes) -> None:
    """Run the camera's download-time checks on an image; ``FirmwareError`` on the first failure.

    Checks: header CRC32 (with the magic normalised to ``RBL\\0``), body length
    against the header and body CRC32. The partition-size check is not applied:
    the real partition size is unknown and the camera checks it itself.
    """
    if len(image) < RBL_HEADER_LEN:
        raise FirmwareError(f"image of {len(image)} bytes is shorter than the {RBL_HEADER_LEN} byte header")
    header = b"RBL\x00" + image[4:RBL_HEADER_LEN]
    (want_header_crc,) = struct.unpack_from("<I", header, 92)
    if binascii.crc32(header[:92]) != want_header_crc:
        raise FirmwareError("header CRC32 mismatch")
    (body_crc,) = struct.unpack_from("<I", header, 76)
    (pkg_size,) = struct.unpack_from("<I", header, 88)
    body = image[RBL_HEADER_LEN:]
    if pkg_size != len(body):
        raise FirmwareError(f"length mismatch: {len(body)} / {pkg_size}")
    if binascii.crc32(body) != body_crc:
        raise FirmwareError("body CRC32 mismatch")


def build_ota_trigger_payload(url: str) -> bytes:
    """Payload of the OTA trigger (0xcc bytes): opcode, reserved bytes, URL at offset 4.

    Layout: byte 0 = ``0x01`` (start), bytes 1..3 = 0, the NUL terminated ASCII
    URL at offset 4 (field of 0x98 bytes), the rest zero. ``FirmwareError`` when
    the URL does not fit the URL field (152 bytes including the terminating NUL).
    Only camera firmware builds that implement URL-based OTA act on it.
    """
    raw = url.encode("ascii")
    if len(raw) + 1 > _OTA_URL_FIELD_LEN:
        raise FirmwareError(f"OTA URL too long: at most {_OTA_URL_FIELD_LEN - 1} bytes fit")
    head = bytes([_OTA_OPCODE_START, 0, 0, 0])
    return (head + raw).ljust(_OTA_PAYLOAD_LEN, b"\x00")


def _host_header(base_url: str) -> str:
    """Host header value: the host part of the server address WITHOUT the port."""
    netloc = base_url.split("://", 1)[-1].split("/", 1)[0]
    return netloc.rsplit(":", 1)[0] if ":" in netloc else netloc


def _query(params: UpdateParams) -> dict[str, str]:
    """Query values shared by the query and the download call."""
    return {
        "UPKType": str(params.upk_type),
        "UPKTypeString": params.type_string,
        "CurrVer": str(params.curr_ver),
    }


def _headers(base_url: str) -> dict[str, str]:
    """The fixed header set of the vendor client."""
    return {"Host": _host_header(base_url), "User-Agent": USER_AGENT, "Accept-Language": "en"}


async def async_query_latest(
    session: aiohttp.ClientSession, params: UpdateParams, base_url: str = DEFAULT_UPDATE_URL
) -> Offer | None:
    """Ask the update service for the latest official upgrade newer than ``params.curr_ver``.

    Returns ``None`` when the service has nothing newer (status 204). Because
    the service has no listing endpoint this is all there is: the latest
    official firmware, not a history. ``FirmwareError`` for server problems.
    """
    try:
        async with session.get(
            f"{base_url}/upk/queryUpgrade",
            params={**_query(params), "lng": "en"},
            headers=_headers(base_url),
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status != 200:
                raise FirmwareError(f"update query: HTTP status {resp.status}")
            reply = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise FirmwareError(f"update query failed: {err}") from err
    status = reply.get("statusCode")
    if status == 204:
        return None
    data = reply.get("data") or {}
    if status != 200 or not data.get("Id") or not data.get("FileOriginName"):
        raise FirmwareError(f"update query: unexpected answer (statusCode {status})")
    return Offer(
        id=int(data["Id"]),
        ver_code=int(data.get("UpkVerCode") or 0),
        file_name=str(data["FileOriginName"]),
        memo=str(data.get("UpkMemo") or ""),
        release_time=str(data.get("ReleaseTime") or ""),
    )


async def async_download(
    session: aiohttp.ClientSession, params: UpdateParams, offer: Offer, base_url: str = DEFAULT_UPDATE_URL
) -> bytes:
    """Download the image of ``offer`` and verify it (:func:`verify_rbl`) before returning it."""
    try:
        async with session.get(
            f"{base_url}/upk/download",
            params={**_query(params), "id": str(offer.id)},
            headers=_headers(base_url),
            timeout=aiohttp.ClientTimeout(total=300),
        ) as resp:
            if resp.status != 200:
                raise FirmwareError(f"firmware download: HTTP status {resp.status}")
            image = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                image += chunk
                if len(image) > MAX_IMAGE_BYTES:
                    raise FirmwareError("firmware download: image larger than the safety cap")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise FirmwareError(f"firmware download failed: {err}") from err
    verify_rbl(bytes(image))
    return bytes(image)


async def async_query_latest_official(
    session: aiohttp.ClientSession,
    params: UpdateParams,
    base_url: str = DEFAULT_UPDATE_URL,
    *,
    skip_normal: bool = False,
) -> tuple[Offer, UpdateParams] | None:
    """Find the latest official offer whatever version the camera runs.

    The normal query (:func:`async_query_latest`) answers 204 for a camera that
    is already up to date. In that case the query is repeated with the
    installed version replaced by :data:`BASELINE_VERSION`, which makes the
    service offer the latest release. The other parameters (model family) stay
    those derived from the camera's model string.

    Returns the offer together with the parameters of the query that produced
    it (the download must be made with the same parameters), or ``None`` when
    neither query yields an offer. ``skip_normal`` omits the first query for a
    caller that has just made it and got 204. ``FirmwareError`` for server problems.
    """
    if not skip_normal:
        offer = await async_query_latest(session, params, base_url)
        if offer is not None:
            return offer, params
    lowered = replace(params, curr_ver=BASELINE_VERSION)
    if lowered.curr_ver == params.curr_ver:
        return None  # the camera already reports the baseline: nothing lower to ask with
    offer = await async_query_latest(session, lowered, base_url)
    return (offer, lowered) if offer is not None else None
