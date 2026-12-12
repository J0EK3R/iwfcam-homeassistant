"""Pure access control helpers: networks, option validation, Basic / Digest, throttle, source line."""

from __future__ import annotations

import base64
import hashlib
import ipaddress

import pytest

from custom_components.iwfcam.const import (
    AUTH_BASIC,
    AUTH_DIGEST,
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
)
from custom_components.iwfcam.stream import access
from custom_components.iwfcam.stream.access import AccessPolicy, AuthThrottle

HOST = "192.0.2.10"


def _opts(**kw) -> dict:
    """Valid external options (loopback, Digest), overridden by ``kw``."""
    return {**access.external_defaults(), CONF_EXTERNAL_ENABLED: True, **kw}


def _errors(options: dict, others: tuple = ()) -> dict:
    """Validation result of the options next to the options of other cameras."""
    return access.validate_external(options, others)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()  # noqa: S324 - the test computes Digest independently


# --------------------------------------------------------------- networks


def test_unwrap_peer_maps_ipv4_and_strips_zone() -> None:
    assert access.unwrap_peer("::ffff:192.0.2.7") == ipaddress.ip_address("192.0.2.7")
    assert access.unwrap_peer("fe80::1%eth0") == ipaddress.ip_address("fe80::1")
    assert access.unwrap_peer("not an ip") is None


def test_policy_matches_networks_by_family() -> None:
    policy = AccessPolicy(access.parse_networks("192.0.2.0/24, 2001:db8::/32"), AUTH_NONE)
    assert policy.allows(ipaddress.ip_address("192.0.2.77"))
    assert policy.allows(ipaddress.ip_address("2001:db8::5"))
    assert not policy.allows(ipaddress.ip_address("192.0.3.1"))
    assert not policy.allows(ipaddress.ip_address("2001:db9::1"))


@pytest.mark.parametrize("text", ["", "  ", "0.0.0.0/0", "::/0", "192.0.2.1 nonsense", "192.0.2.256"])
def test_parse_networks_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        access.parse_networks(text)


def test_parse_networks_accepts_separators_and_host_bits() -> None:
    nets = access.parse_networks("192.0.2.5/24 ,198.51.100.1,\n2001:db8::1")
    assert [str(n) for n in nets] == ["192.0.2.0/24", "198.51.100.1/32", "2001:db8::1/128"]


# ------------------------------------------------------------- validation


def test_disabled_is_always_valid() -> None:
    assert _errors({CONF_EXTERNAL_ENABLED: False, CONF_EXTERNAL_PORT: 1}) == {}


def test_defaults_are_valid_and_secure() -> None:
    assert _errors(_opts()) == {}
    defaults = access.external_defaults()
    assert defaults[CONF_EXTERNAL_LISTEN] == "0.0.0.0" and defaults[CONF_EXTERNAL_AUTH] == AUTH_DIGEST
    assert defaults[CONF_EXTERNAL_PORT] == 8560 and defaults[CONF_EXTERNAL_SECRET_PATH] is True


@pytest.mark.parametrize(
    ("changes", "field", "key"),
    [
        ({CONF_EXTERNAL_LISTEN: "camera.example"}, CONF_EXTERNAL_LISTEN, "invalid_listen"),
        ({CONF_EXTERNAL_LISTEN: ""}, CONF_EXTERNAL_LISTEN, "invalid_listen"),
        ({CONF_EXTERNAL_PORT: 80}, CONF_EXTERNAL_PORT, "invalid_port"),
        ({CONF_EXTERNAL_PORT: 70000}, CONF_EXTERNAL_PORT, "invalid_port"),
        ({CONF_EXTERNAL_ALLOWED: ""}, CONF_EXTERNAL_ALLOWED, "invalid_network"),
        ({CONF_EXTERNAL_ALLOWED: "0.0.0.0/0"}, CONF_EXTERNAL_ALLOWED, "invalid_network"),
        ({CONF_EXTERNAL_USERNAME: "a b"}, CONF_EXTERNAL_USERNAME, "invalid_username"),
        ({CONF_EXTERNAL_USERNAME: "x" * 33}, CONF_EXTERNAL_USERNAME, "invalid_username"),
        ({CONF_EXTERNAL_AUTH: "ntlm"}, CONF_EXTERNAL_AUTH, "invalid_auth_mode"),
    ],
)
def test_validation_errors(changes: dict, field: str, key: str) -> None:
    assert _errors(_opts(**changes)) == {field: key}


def test_auth_none_rule() -> None:
    # Loopback listener: no login is fine, whatever the networks are.
    assert _errors(_opts(**{CONF_EXTERNAL_AUTH: AUTH_NONE})) == {}
    reachable = {CONF_EXTERNAL_AUTH: AUTH_NONE, CONF_EXTERNAL_LISTEN: "0.0.0.0"}
    # A reachable listener needs every allowed network to be /24 or narrower.
    assert _errors(_opts(**reachable, **{CONF_EXTERNAL_ALLOWED: "192.0.2.0/24, 198.51.100.7"})) == {}
    wide = _errors(_opts(**reachable, **{CONF_EXTERNAL_ALLOWED: "192.0.2.0/24, 10.0.0.0/8"}))
    assert wide == {CONF_EXTERNAL_AUTH: "open_without_auth"}
    wide6 = _errors(_opts(**reachable, **{CONF_EXTERNAL_ALLOWED: "2001:db8::/48"}))
    assert wide6 == {CONF_EXTERNAL_AUTH: "open_without_auth"}
    # A login makes any network list acceptable.
    assert _errors(_opts(**{CONF_EXTERNAL_LISTEN: "0.0.0.0", CONF_EXTERNAL_ALLOWED: "10.0.0.0/8"})) == {}


def test_port_conflict_between_cameras() -> None:
    other = _opts(**{CONF_EXTERNAL_PORT: 8561})
    assert _errors(_opts(**{CONF_EXTERNAL_PORT: 8561}), [other]) == {CONF_EXTERNAL_PORT: "port_in_use"}
    assert _errors(_opts(**{CONF_EXTERNAL_PORT: 8562}), [other]) == {}
    # A wildcard listener collides with a specific address on the same port; two different addresses do not.
    wildcard = _opts(**{CONF_EXTERNAL_PORT: 8561, CONF_EXTERNAL_LISTEN: "0.0.0.0"})
    assert _errors(_opts(**{CONF_EXTERNAL_PORT: 8561}), [wildcard]) == {CONF_EXTERNAL_PORT: "port_in_use"}
    lan = _opts(**{CONF_EXTERNAL_PORT: 8561, CONF_EXTERNAL_LISTEN: "192.0.2.1"})
    loopback = _opts(**{CONF_EXTERNAL_PORT: 8561, CONF_EXTERNAL_LISTEN: "127.0.0.1"})
    assert _errors(loopback, [lan]) == {}
    # A disabled camera does not hold its port.
    off = {**other, CONF_EXTERNAL_ENABLED: False}
    assert _errors(_opts(**{CONF_EXTERNAL_PORT: 8561}), [off]) == {}


def test_suggest_port_skips_used_ports() -> None:
    assert access.suggest_port([]) == 8560
    assert access.suggest_port([_opts(), _opts(**{CONF_EXTERNAL_PORT: 8561})]) == 8562
    assert access.suggest_port([{CONF_EXTERNAL_ENABLED: False}]) == 8560


def test_password_length_rule() -> None:
    assert access.password_too_short("short")
    assert not access.password_too_short("long enough pw")
    assert not access.password_too_short("")  # empty = keep / generate


def test_generated_secrets_are_random() -> None:
    assert access.new_password() != access.new_password() and len(access.new_password()) >= 24
    assert len(access.new_path_token()) == 32


# ---------------------------------------------------------- source line


def test_source_line_with_login_and_secret_path() -> None:
    options = _opts(**{CONF_EXTERNAL_PORT: 8560, CONF_EXTERNAL_PASSWORD: "pw", CONF_EXTERNAL_TOKEN: "ab" * 16})
    assert access.build_source_line(options, HOST) == f"rtsp://iwfcam:pw@{HOST}:8560/{'ab' * 16}"


def test_source_line_escapes_special_characters() -> None:
    options = _opts(**{CONF_EXTERNAL_USERNAME: "a.b", CONF_EXTERNAL_PASSWORD: "p@ss:w/rd#?%", CONF_EXTERNAL_TOKEN: "t"})
    assert access.build_source_line(options, HOST) == f"rtsp://a.b:p%40ss%3Aw%2Frd%23%3F%25@{HOST}:8560/t"


def test_source_line_open_path_no_login_and_ipv6() -> None:
    options = _opts(**{CONF_EXTERNAL_AUTH: AUTH_NONE, CONF_EXTERNAL_SECRET_PATH: False})
    assert access.build_source_line(options, "2001:db8::1") == "rtsp://[2001:db8::1]:8560/live"


# ------------------------------------------------------------ Basic / Digest


def _policy(mode: str) -> AccessPolicy:
    return AccessPolicy(access.LOOPBACK_NETWORKS, mode, "iwfcam", "secret pw")


def test_basic() -> None:
    policy = _policy(AUTH_BASIC)

    def header(user: str, pw: str) -> str:
        return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()

    assert access.is_authorized(header("iwfcam", "secret pw"), "DESCRIBE", "n", policy)
    assert not access.is_authorized(header("iwfcam", "wrong"), "DESCRIBE", "n", policy)
    assert not access.is_authorized(header("other", "secret pw"), "DESCRIBE", "n", policy)
    assert not access.is_authorized("Basic !!!", "DESCRIBE", "n", policy)
    assert not access.is_authorized(None, "DESCRIBE", "n", policy)
    assert not access.is_authorized(header("iwfcam", "secret pw").replace("Basic", "Digest"), "DESCRIBE", "n", policy)


def _digest_header(nonce: str, qop: bool, password: str = "secret pw", method: str = "DESCRIBE") -> str:
    """Authorization header of an independent Digest client (RFC 2069 / RFC 2617)."""
    uri = "rtsp://127.0.0.1:8560/live"
    ha1, ha2 = _md5(f"iwfcam:iWFCam:{password}"), _md5(f"{method}:{uri}")
    head = f'Digest username="iwfcam", realm="iWFCam", nonce="{nonce}", uri="{uri}"'
    if qop:
        response = _md5(f"{ha1}:{nonce}:00000001:abcdef:auth:{ha2}")
        return f'{head}, response="{response}", qop=auth, nc=00000001, cnonce="abcdef", algorithm=MD5'
    return f'{head}, response="{_md5(f"{ha1}:{nonce}:{ha2}")}"'


@pytest.mark.parametrize("qop", [False, True])
def test_digest_accepts_rfc2069_and_qop_auth(qop: bool) -> None:
    policy = _policy(AUTH_DIGEST)
    assert access.is_authorized(_digest_header("n0nce", qop), "DESCRIBE", "n0nce", policy)
    assert not access.is_authorized(_digest_header("n0nce", qop, password="bad"), "DESCRIBE", "n0nce", policy)
    assert not access.is_authorized(_digest_header("n0nce", qop), "PLAY", "n0nce", policy)  # method is part of it
    assert not access.is_authorized(_digest_header("old", qop), "DESCRIBE", "n0nce", policy)  # foreign nonce


def test_digest_response_helper_and_challenge() -> None:
    nonce = access.new_nonce()
    assert access.digest_response("iwfcam", "secret pw", "GET", "/x", nonce) == _md5(
        f"{_md5('iwfcam:iWFCam:secret pw')}:{nonce}:{_md5('GET:/x')}"
    )
    assert access.challenge(AUTH_DIGEST, "abc") == 'Digest realm="iWFCam", nonce="abc", algorithm=MD5'
    assert access.challenge(AUTH_BASIC, "abc") == 'Basic realm="iWFCam"'


def test_no_auth_policy_accepts_everything() -> None:
    assert access.is_authorized(None, "DESCRIBE", "n", _policy(AUTH_NONE))


# ---------------------------------------------------------------- throttle


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_five_failures_ban_for_a_minute() -> None:
    clock = Clock()
    throttle = AuthThrottle(clock)
    assert [throttle.failure("192.0.2.1") for _ in range(4)] == [False] * 4
    assert not throttle.banned("192.0.2.1")
    assert throttle.failure("192.0.2.1")
    assert throttle.banned("192.0.2.1") and not throttle.banned("192.0.2.2")
    clock.now += 59
    assert throttle.banned("192.0.2.1")
    clock.now += 2
    assert not throttle.banned("192.0.2.1")


def test_old_failures_expire() -> None:
    clock = Clock()
    throttle = AuthThrottle(clock)
    for _ in range(4):
        throttle.failure("192.0.2.1")
    clock.now += 61  # outside the window
    assert not throttle.failure("192.0.2.1")


def test_throttle_state_is_bounded() -> None:
    throttle = AuthThrottle(Clock())
    for i in range(access.MAX_TRACKED_PEERS + 50):
        throttle.failure(f"peer{i}")
        throttle.should_log(f"peer{i}")
    assert len(throttle._failures) == len(throttle._logged) == access.MAX_TRACKED_PEERS


def test_rejection_log_is_rate_limited() -> None:
    clock = Clock()
    throttle = AuthThrottle(clock)
    assert throttle.should_log("192.0.2.1") and not throttle.should_log("192.0.2.1")
    clock.now += 301
    assert throttle.should_log("192.0.2.1")
