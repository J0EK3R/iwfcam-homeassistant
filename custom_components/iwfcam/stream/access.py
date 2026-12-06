"""Access control of the RTSP listener that serves an external go2rtc.

Everything in here is pure (no sockets, no Home Assistant), so it can be tested
on its own:

* :class:`AccessPolicy`: which peers may connect and how they authenticate,
* option parsing and validation (:func:`validate_external`),
* RTSP Basic and Digest (MD5, RFC 2069 / RFC 2617 ``qop=auth``) helpers,
* :class:`AuthThrottle` (ban a peer after repeated failed logins),
* :func:`build_source_line`, the line a user pastes into go2rtc.

The password is compared in constant time. RTSP itself is not encrypted: the
policy limits who may connect, it does not hide the stream on the wire.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from ..const import (
    AUTH_BASIC,
    AUTH_DIGEST,
    AUTH_MODES,
    AUTH_NONE,
    CONF_EXTERNAL_ALLOWED,
    CONF_EXTERNAL_AUTH,
    CONF_EXTERNAL_ENABLED,
    CONF_EXTERNAL_LISTEN,
    CONF_EXTERNAL_PASSWORD,
    CONF_EXTERNAL_PORT,
    CONF_EXTERNAL_SECRET_PATH,
    CONF_EXTERNAL_TOKEN,
    CONF_EXTERNAL_USERNAME,
    DEFAULT_EXTERNAL_ALLOWED,
    DEFAULT_EXTERNAL_AUTH,
    DEFAULT_EXTERNAL_ENABLED,
    DEFAULT_EXTERNAL_LISTEN,
    DEFAULT_EXTERNAL_PORT,
    DEFAULT_EXTERNAL_SECRET_PATH,
    DEFAULT_EXTERNAL_USERNAME,
    MAX_EXTERNAL_PORT,
    MIN_EXTERNAL_PASSWORD,
    MIN_EXTERNAL_PORT,
    OPEN_STREAM_PATH,
)

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

REALM = "iWFCam"
LOOPBACK_NETWORKS: tuple[IPNetwork, ...] = (ipaddress.ip_network("127.0.0.1/32"), ipaddress.ip_network("::1/128"))

# "none" on a non-loopback listener needs allowed networks at least this narrow.
MAX_OPEN_PREFIX_V4 = 24
MAX_OPEN_PREFIX_V6 = 64

BAN_FAILURES = 5  # failed logins ...
BAN_WINDOW = 60.0  # ... within this many seconds ...
BAN_DURATION = 60.0  # ... ban the peer address for this long
MAX_TRACKED_PEERS = 256  # bound of every per-peer table

_USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
_AUTH_PARAM_RE = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')


@dataclass(frozen=True, slots=True)
class AccessPolicy:
    """Who may connect and how a client has to authenticate."""

    networks: tuple[IPNetwork, ...] = LOOPBACK_NETWORKS
    auth: str = AUTH_NONE
    username: str = ""
    password: str = ""

    def allows(self, peer: IPAddress) -> bool:
        """True when the peer address belongs to one of the allowed networks."""
        return any(peer in net for net in self.networks if net.version == peer.version)


def unwrap_peer(host: str) -> IPAddress | None:
    """Peer address of a socket: IPv4-mapped IPv6 becomes IPv4, a zone id is dropped; None if unparsable."""
    try:
        addr = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


# ------------------------------------------------------------------ options


def parse_networks(text: str) -> tuple[IPNetwork, ...]:
    """Parse a comma / space separated list of IPs and CIDR networks (ValueError if empty or invalid).

    A network with host bits (``192.0.2.5/24``) is accepted and normalised; ``/0`` is refused.
    """
    items = [item for item in re.split(r"[,\s]+", text.strip()) if item]
    if not items:
        raise ValueError("empty list")
    networks = []
    for item in items:
        net = ipaddress.ip_network(item, strict=False)
        if net.prefixlen == 0:
            raise ValueError("a /0 network allows everybody")
        networks.append(net)
    return tuple(networks)


def _is_loopback(listen: str) -> bool:
    """True for a loopback listen address."""
    return ipaddress.ip_address(listen).is_loopback


def _is_narrow(net: IPNetwork) -> bool:
    """True for a network of /24 (IPv4) or /64 (IPv6) or narrower."""
    return net.prefixlen >= (MAX_OPEN_PREFIX_V4 if net.version == 4 else MAX_OPEN_PREFIX_V6)


def _addresses_overlap(first: str, second: str) -> bool:
    """True when two listen addresses collide: the same address or one of them is a wildcard."""
    try:
        a, b = ipaddress.ip_address(first), ipaddress.ip_address(second)
    except ValueError:
        return False
    return a == b or a.is_unspecified or b.is_unspecified


def external_defaults() -> dict[str, Any]:
    """Option values of a camera whose external stream was never configured."""
    return {
        CONF_EXTERNAL_ENABLED: DEFAULT_EXTERNAL_ENABLED,
        CONF_EXTERNAL_LISTEN: DEFAULT_EXTERNAL_LISTEN,
        CONF_EXTERNAL_PORT: DEFAULT_EXTERNAL_PORT,
        CONF_EXTERNAL_ALLOWED: DEFAULT_EXTERNAL_ALLOWED,
        CONF_EXTERNAL_AUTH: DEFAULT_EXTERNAL_AUTH,
        CONF_EXTERNAL_USERNAME: DEFAULT_EXTERNAL_USERNAME,
        CONF_EXTERNAL_SECRET_PATH: DEFAULT_EXTERNAL_SECRET_PATH,
    }


def suggest_port(other_options: Iterable[Mapping[str, Any]]) -> int:
    """First port at or above the default that no other enabled camera uses."""
    used = {
        int(o.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT))
        for o in other_options
        if o.get(CONF_EXTERNAL_ENABLED)
    }
    port = DEFAULT_EXTERNAL_PORT
    while port in used:
        port += 1
    return port


def validate_external(options: Mapping[str, Any], other_options: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Check the external stream options; returns ``{field: error key}`` (empty = valid).

    ``other_options`` are the options of the other camera entries (only the
    enabled ones matter, for the port conflict check). A disabled external
    stream is always valid.
    """
    if not options.get(CONF_EXTERNAL_ENABLED):
        return {}
    errors: dict[str, str] = {}
    listen = str(options.get(CONF_EXTERNAL_LISTEN, DEFAULT_EXTERNAL_LISTEN)).strip()
    try:
        ipaddress.ip_address(listen)
    except ValueError:
        errors[CONF_EXTERNAL_LISTEN] = "invalid_listen"
    port = options.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not MIN_EXTERNAL_PORT <= port <= MAX_EXTERNAL_PORT:
        errors[CONF_EXTERNAL_PORT] = "invalid_port"
    elif CONF_EXTERNAL_LISTEN not in errors and any(
        o.get(CONF_EXTERNAL_ENABLED)
        and int(o.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT)) == port
        and _addresses_overlap(listen, str(o.get(CONF_EXTERNAL_LISTEN, DEFAULT_EXTERNAL_LISTEN)))
        for o in other_options
    ):
        errors[CONF_EXTERNAL_PORT] = "port_in_use"
    try:
        networks = parse_networks(str(options.get(CONF_EXTERNAL_ALLOWED, DEFAULT_EXTERNAL_ALLOWED)))
    except ValueError:
        networks = None
        errors[CONF_EXTERNAL_ALLOWED] = "invalid_network"
    auth = options.get(CONF_EXTERNAL_AUTH, DEFAULT_EXTERNAL_AUTH)
    if auth not in AUTH_MODES:
        errors[CONF_EXTERNAL_AUTH] = "invalid_auth_mode"
    elif auth == AUTH_NONE and CONF_EXTERNAL_LISTEN not in errors and networks is not None:
        # No password on a reachable listener is only allowed for a small, named group of hosts.
        if not _is_loopback(listen) and not all(_is_narrow(net) for net in networks):
            errors[CONF_EXTERNAL_AUTH] = "open_without_auth"
    if not _USERNAME_RE.fullmatch(str(options.get(CONF_EXTERNAL_USERNAME, DEFAULT_EXTERNAL_USERNAME))):
        errors[CONF_EXTERNAL_USERNAME] = "invalid_username"
    return errors


def password_too_short(password: str | None) -> bool:
    """True for a typed-in password that is set but shorter than the minimum."""
    return bool(password) and len(password) < MIN_EXTERNAL_PASSWORD


def new_password() -> str:
    """A fresh random password (24 URL-safe characters)."""
    return secrets.token_urlsafe(18)


def new_path_token() -> str:
    """A fresh random path token (128 bit, 32 hex characters)."""
    return secrets.token_hex(16)


def stream_path(options: Mapping[str, Any]) -> str:
    """Path (without the leading slash) the external listener serves the camera under."""
    if options.get(CONF_EXTERNAL_SECRET_PATH, DEFAULT_EXTERNAL_SECRET_PATH):
        return str(options.get(CONF_EXTERNAL_TOKEN) or "")
    return OPEN_STREAM_PATH


def policy_from_options(options: Mapping[str, Any]) -> AccessPolicy:
    """Access policy of validated external options."""
    return AccessPolicy(
        networks=parse_networks(str(options.get(CONF_EXTERNAL_ALLOWED, DEFAULT_EXTERNAL_ALLOWED))),
        auth=str(options.get(CONF_EXTERNAL_AUTH, DEFAULT_EXTERNAL_AUTH)),
        username=str(options.get(CONF_EXTERNAL_USERNAME, DEFAULT_EXTERNAL_USERNAME)),
        password=str(options.get(CONF_EXTERNAL_PASSWORD) or ""),
    )


def build_source_line(options: Mapping[str, Any], host: str) -> str:
    """The URL for go2rtc: ``rtsp://user:password@host:port/path`` (no user info without authentication).

    ``host`` is what the client has to connect to; the caller knows it better
    than the bind address (which may be a wildcard). The result contains
    secrets: show it only in the options dialog, never log it.
    """
    port = options.get(CONF_EXTERNAL_PORT, DEFAULT_EXTERNAL_PORT)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literal
    userinfo = ""
    if options.get(CONF_EXTERNAL_AUTH, DEFAULT_EXTERNAL_AUTH) != AUTH_NONE:
        user = quote(str(options.get(CONF_EXTERNAL_USERNAME, DEFAULT_EXTERNAL_USERNAME)), safe="")
        password = quote(str(options.get(CONF_EXTERNAL_PASSWORD) or ""), safe="")
        userinfo = f"{user}:{password}@"
    return f"rtsp://{userinfo}{host}:{port}/{stream_path(options)}"


# ------------------------------------------------------------- authentication


def _md5(text: str) -> str:
    """Hex MD5 as used by RTSP Digest (not a security boundary of its own)."""
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


def new_nonce() -> str:
    """A fresh random Digest nonce."""
    return secrets.token_hex(16)


def challenge(mode: str, nonce: str) -> str:
    """Value of the ``WWW-Authenticate`` header for the mode."""
    if mode == AUTH_BASIC:
        return f'Basic realm="{REALM}"'
    return f'Digest realm="{REALM}", nonce="{nonce}", algorithm=MD5'


def _equal(first: str, second: str) -> bool:
    """Constant time string comparison."""
    return secrets.compare_digest(first.encode(), second.encode())


def _check_basic(value: str, policy: AccessPolicy) -> bool:
    """Verify the payload of an ``Authorization: Basic`` header."""
    try:
        user, sep, password = base64.b64decode(value.strip(), validate=True).decode().partition(":")
    except ValueError:  # bad base64 or not UTF-8
        return False
    # Both parts are always compared, so the time does not tell which one was wrong.
    user_ok = _equal(user, policy.username)
    pass_ok = _equal(password, policy.password)
    return bool(sep) and user_ok and pass_ok


def _check_digest(value: str, method: str, nonce: str, policy: AccessPolicy) -> bool:
    """Verify the parameters of an ``Authorization: Digest`` header (MD5, with or without ``qop=auth``)."""
    params = {m[1].lower(): m[2] or m[3] for m in _AUTH_PARAM_RE.finditer(value)}
    # ``uri`` is only an input of the hash (the client signs the URL it requested) and ``nc`` / ``cnonce`` are
    # not tracked: the nonce is per connection and the connection is closed on a ban, so replaying a captured
    # response elsewhere does not work, and an own replay on the same connection only repeats the same request.
    uri, response = params.get("uri"), params.get("response")
    if uri is None or response is None or params.get("nonce") != nonce:
        return False
    if params.get("realm", REALM) != REALM or params.get("algorithm", "MD5").upper() != "MD5":
        return False
    ha1 = _md5(f"{params.get('username', '')}:{REALM}:{policy.password}")
    ha2 = _md5(f"{method}:{uri}")
    if params.get("qop", "").lower() == "auth":
        expected = _md5(f"{ha1}:{nonce}:{params.get('nc', '')}:{params.get('cnonce', '')}:auth:{ha2}")
    else:
        expected = _md5(f"{ha1}:{nonce}:{ha2}")
    return _equal(response.lower(), expected) and _equal(params.get("username", ""), policy.username)


def is_authorized(header: str | None, method: str, nonce: str, policy: AccessPolicy) -> bool:
    """True when the ``Authorization`` header satisfies the policy (always True without authentication)."""
    if policy.auth == AUTH_NONE:
        return True
    if not header:
        return False
    scheme, _, value = header.partition(" ")
    if policy.auth == AUTH_BASIC and scheme.lower() == "basic":
        return _check_basic(value, policy)
    if policy.auth == AUTH_DIGEST and scheme.lower() == "digest":
        return _check_digest(value, method, nonce, policy)
    return False


def digest_response(username: str, password: str, method: str, uri: str, nonce: str) -> str:
    """Digest response of a client without ``qop`` (RFC 2069); for tests and tools."""
    return _md5(f"{_md5(f'{username}:{REALM}:{password}')}:{nonce}:{_md5(f'{method}:{uri}')}")


# ------------------------------------------------------------------ throttle


class AuthThrottle:
    """Bans a peer address after repeated failed logins and rate limits log lines.

    State is bounded (:data:`MAX_TRACKED_PEERS` addresses, oldest dropped), so a
    scan from many addresses cannot grow it without limit.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._failures: dict[str, list[float]] = {}  # peer -> times of recent failures
        self._banned: dict[str, float] = {}  # peer -> end of the ban
        self._logged: dict[str, float] = {}  # peer -> time of the last "rejected" log line

    def banned(self, peer: str) -> bool:
        """True while the peer is banned."""
        until = self._banned.get(peer)
        if until is None:
            return False
        if self._clock() >= until:
            del self._banned[peer]
            return False
        return True

    def failure(self, peer: str) -> bool:
        """Record a failed login; True when this failure banned the peer."""
        now = self._clock()
        recent = [t for t in self._failures.get(peer, []) if now - t < BAN_WINDOW] + [now]
        self._failures.pop(peer, None)
        if len(recent) >= BAN_FAILURES:
            self._remember(self._banned, peer, now + BAN_DURATION)
            return True
        self._remember(self._failures, peer, recent)
        return False

    def should_log(self, peer: str, every: float = 300.0) -> bool:
        """True at most once per ``every`` seconds per peer (for the "rejected connection" warning)."""
        now = self._clock()
        last = self._logged.get(peer)
        if last is not None and now - last < every:
            return False
        self._remember(self._logged, peer, now)
        return True

    @staticmethod
    def _remember[V](table: dict[str, V], peer: str, value: V) -> None:
        """Store a value, dropping the oldest peers beyond the bound."""
        table.pop(peer, None)
        table[peer] = value
        while len(table) > MAX_TRACKED_PEERS:
            del table[next(iter(table))]
