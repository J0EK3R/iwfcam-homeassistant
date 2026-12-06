"""The external RTSP listener: allow list, login (Digest / Basic / none), path, throttle and limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re

import pytest

from custom_components.iwfcam.const import AUTH_BASIC, AUTH_DIGEST, AUTH_NONE
from custom_components.iwfcam.stream import access
from custom_components.iwfcam.stream import rtsp as rtsp_mod
from custom_components.iwfcam.stream.access import AccessPolicy
from custom_components.iwfcam.stream.rtsp import RtspServer

from .test_rtsp import FakeSource, RtspClient, _eventually

PATH = "c" * 32
USER, PASSWORD = "iwfcam", "p4ss/word+x"
LOOPBACK = access.parse_networks("127.0.0.1")


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()  # noqa: S324 - independent Digest client


class AuthClient(RtspClient):
    """Test client that answers a ``401`` challenge like go2rtc / ffmpeg (Digest with or without qop, Basic)."""

    mode: str = AUTH_DIGEST
    qop: bool = False
    username: str = USER
    password: str = PASSWORD
    nonce: str | None = None
    basic: bool = False
    stats = {"challenges": 0}

    def _authorization(self, method: str, url: str) -> str | None:
        if self.basic:
            return "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        if self.nonce is None:
            return None
        ha1, ha2 = _md5(f"{self.username}:iWFCam:{self.password}"), _md5(f"{method}:{url}")
        head = f'Digest username="{self.username}", realm="iWFCam", nonce="{self.nonce}", uri="{url}"'
        if self.qop:
            response = _md5(f"{ha1}:{self.nonce}:00000001:cafe:auth:{ha2}")
            return f'{head}, response="{response}", qop=auth, nc=00000001, cnonce="cafe"'
        return f'{head}, response="{_md5(f"{ha1}:{self.nonce}:{ha2}")}"'

    async def request(self, method, url, **headers):
        """Send with credentials when known; on a 401 learn the challenge and retry once."""
        auth = self._authorization(method, url)
        result = await super().request(method, url, **headers, **({"Authorization": auth} if auth else {}))
        if result[0] != 401 or self.mode == AUTH_NONE:
            return result
        challenge = result[1]["www-authenticate"]
        if challenge.startswith("Basic"):
            self.basic = True
        else:
            self.nonce = re.search(r'nonce="([^"]+)"', challenge).group(1)
        auth = self._authorization(method, url)
        return await super().request(method, url, **headers, Authorization=auth)


async def _connect(server: RtspServer, cls=RtspClient, host: str = "127.0.0.1", local: str | None = None):
    """Client connected to the server, optionally from another loopback source address."""
    reader, writer = await asyncio.open_connection(host, server.port, local_addr=(local, 0) if local else None)
    return cls(reader, writer, server.port)


def _server(auth: str = AUTH_DIGEST, networks: str = "127.0.0.1", **kw) -> RtspServer:
    policy = AccessPolicy(access.parse_networks(networks), auth, USER, PASSWORD)
    return RtspServer("127.0.0.1", 0, policy, **kw)


@pytest.fixture
def no_delay(monkeypatch):
    """Failed logins are answered at once in tests."""
    monkeypatch.setattr(rtsp_mod, "AUTH_FAILURE_DELAY", 0.0)


async def _closed(client: RtspClient) -> bool:
    """True when the server closed the connection without sending anything (EOF or reset)."""
    try:
        return await asyncio.wait_for(client.reader.read(100), 3) == b""
    except ConnectionError:
        return True


async def _run(server: RtspServer, path: str = PATH) -> FakeSource:
    await server.async_start()
    src = FakeSource()
    server.register(path, src)
    return src


# -------------------------------------------------------------- allow list


async def test_peer_outside_the_allow_list_is_closed_without_a_byte(caplog) -> None:
    server = _server(networks="127.0.0.9")
    await _run(server)
    caplog.set_level(logging.DEBUG)
    c = await _connect(server)
    c.writer.write(b"OPTIONS rtsp://x/ RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    assert await _closed(c)  # closed, nothing answered
    assert "rejected connection from 127.0.0.1" in caplog.text
    await server.async_stop()


async def test_rejection_is_logged_once_per_peer(caplog) -> None:
    server = _server(networks="127.0.0.9")
    await _run(server)
    caplog.set_level(logging.WARNING)
    for _ in range(3):
        c = await _connect(server)
        assert await _closed(c)
    assert caplog.text.count("rejected connection") == 1
    await server.async_stop()


async def test_allowed_peers_by_network_and_other_source_address(no_delay) -> None:
    server = _server(auth=AUTH_NONE, networks="127.0.0.2/32, 127.0.0.3")
    await _run(server)
    for local in ("127.0.0.2", "127.0.0.3"):
        c = await _connect(server, local=local)
        assert (await c.request("DESCRIBE", c.url(PATH)))[0] == 200
    refused = await _connect(server, local="127.0.0.4")
    assert await _closed(refused)
    await server.async_stop()


def test_ipv4_mapped_peers_match_the_ipv4_network() -> None:
    server = _server(networks="192.0.2.0/24")
    assert server._admit(("::ffff:192.0.2.9", 5000, 0, 0)) == "192.0.2.9"
    assert server._admit(("::ffff:198.51.100.9", 5000, 0, 0)) is None
    assert server._admit(None) is None


# ------------------------------------------------------------------- login


async def test_no_credentials_get_401_for_every_path_and_method() -> None:
    server = _server()
    await _run(server)
    c = await _connect(server)
    for method, url in (("DESCRIBE", c.url(PATH)), ("DESCRIBE", c.url("unknown")), ("SETUP", c.url("x/trackID=0")),
                        ("PLAY", c.url(PATH)), ("TEARDOWN", c.url("unknown"))):
        status, hdrs, _ = await c.request(method, url)
        assert status == 401, (method, url)  # an unknown path is not revealed as 404
        assert hdrs["www-authenticate"].startswith('Digest realm="iWFCam", nonce="')
    await server.async_stop()


async def test_options_needs_no_login() -> None:
    server = _server()
    await _run(server)
    c = await _connect(server)
    status, hdrs, _ = await c.request("OPTIONS", c.url(PATH))
    assert status == 200 and "DESCRIBE" in hdrs["public"]
    await server.async_stop()


@pytest.mark.parametrize("qop", [False, True])
async def test_digest_client_can_play(qop: bool) -> None:
    server = _server(AUTH_DIGEST)
    src = await _run(server)
    c = await _connect(server, AuthClient)
    c.qop = qop
    await c.play(PATH)
    await _eventually(lambda: src.subs)
    src.feed(2)
    assert (await c.frame())[0] in (0, 2)
    await server.async_stop()


async def test_basic_client_can_play() -> None:
    server = _server(AUTH_BASIC)
    src = await _run(server)
    c = await _connect(server, AuthClient)
    await c.play(PATH)
    await _eventually(lambda: src.subs)
    status, hdrs, _ = await (await _connect(server)).request("DESCRIBE", c.url(PATH))
    assert status == 401 and hdrs["www-authenticate"] == 'Basic realm="iWFCam"'
    await server.async_stop()


async def test_mode_none_needs_no_login() -> None:
    server = _server(AUTH_NONE)
    src = await _run(server)
    c = await _connect(server)
    await c.play(PATH)
    await _eventually(lambda: src.subs)
    await server.async_stop()


@pytest.mark.parametrize("mode", [AUTH_DIGEST, AUTH_BASIC])
async def test_wrong_password_and_wrong_user_are_refused(mode: str, no_delay) -> None:
    server = _server(mode)
    await _run(server)
    for field, value in (("password", "wrong"), ("username", "other")):
        c = await _connect(server, AuthClient)
        setattr(c, field, value)
        assert (await c.request("DESCRIBE", c.url(PATH)))[0] == 401
    await server.async_stop()


async def test_digest_nonce_is_per_connection() -> None:
    server = _server(AUTH_DIGEST)
    await _run(server)
    first = await _connect(server, AuthClient)
    assert (await first.request("DESCRIBE", first.url(PATH)))[0] == 200
    stolen = await _connect(server, AuthClient)
    stolen.nonce = first.nonce  # a response computed for another connection's nonce
    status, hdrs, _ = await RtspClient.request(stolen, "DESCRIBE", stolen.url(PATH),
                                               Authorization=stolen._authorization("DESCRIBE", stolen.url(PATH)))
    assert status == 401 and first.nonce not in hdrs["www-authenticate"]
    await server.async_stop()


# -------------------------------------------------------------------- path


async def test_valid_login_with_wrong_path_is_404() -> None:
    server = _server()
    await _run(server)
    c = await _connect(server, AuthClient)
    assert (await c.request("DESCRIBE", c.url("d" * 32)))[0] == 404
    assert (await c.request("DESCRIBE", c.url(PATH)))[0] == 200
    await server.async_stop()


async def test_open_path_live() -> None:
    server = _server(AUTH_NONE)
    await _run(server, "live")
    c = await _connect(server)
    assert (await c.request("DESCRIBE", c.url("live")))[0] == 200
    await server.async_stop()


# ---------------------------------------------------------------- throttle


async def test_five_failures_ban_the_peer_then_it_may_return(no_delay) -> None:
    now = [1000.0]
    server = _server(clock=lambda: now[0])
    await _run(server)
    c = await _connect(server, AuthClient)
    c.password = "wrong"
    statuses = []
    for _ in range(5):
        try:
            statuses.append((await c.request("DESCRIBE", c.url(PATH)))[0])
        except (ConnectionError, asyncio.IncompleteReadError):
            break
    # The wrong login is answered 401 twice per request (challenge, then the refusal); the ban comes quickly.
    assert set(statuses) <= {401}
    assert await _closed(c)  # disconnected
    banned = await _connect(server, AuthClient)
    assert await _closed(banned)  # banned peers are closed at once
    now[0] += 61
    again = await _connect(server, AuthClient)
    assert (await again.request("DESCRIBE", again.url(PATH)))[0] == 200
    await server.async_stop()


async def test_wrong_login_is_delayed(monkeypatch) -> None:
    monkeypatch.setattr(rtsp_mod, "AUTH_FAILURE_DELAY", 0.3)
    server = _server()
    await _run(server)
    c = await _connect(server, AuthClient)
    c.password = "wrong"  # the retry after the challenge uses the connection's own nonce: a real failure
    start = asyncio.get_running_loop().time()
    assert (await c.request("DESCRIBE", c.url(PATH)))[0] == 401
    assert asyncio.get_running_loop().time() - start >= 0.3
    await server.async_stop()


# ------------------------------------------------------------------ limits


async def test_listener_client_limit_and_per_camera_limit() -> None:
    server = _server(AUTH_NONE, max_clients=2)
    await _run(server)
    clients = [await _connect(server) for _ in range(2)]
    for c in clients:
        assert (await c.request("DESCRIBE", c.url(PATH)))[0] == 200
    third = await _connect(server)
    assert await _closed(third)
    assert server.client_count == 2
    await server.async_stop()


async def test_per_camera_limit_answers_453(monkeypatch) -> None:
    monkeypatch.setattr(rtsp_mod, "MAX_CLIENTS_PER_CAMERA", 1)
    server = _server(AUTH_NONE)
    await _run(server)
    first, second = await _connect(server), await _connect(server)
    transport = {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"}
    assert (await first.request("SETUP", first.url(PATH, "/trackID=0"), **transport))[0] == 200
    assert (await second.request("SETUP", second.url(PATH, "/trackID=0"), **transport))[0] == 453
    await server.async_stop()


# --------------------------------------------------------------- lifecycle


async def test_bind_failure_raises_and_port_is_reusable_after_stop() -> None:
    first = RtspServer("127.0.0.1", 0, AccessPolicy())
    await first.async_start()
    clash = RtspServer("127.0.0.1", first.port, AccessPolicy())
    with pytest.raises(OSError):
        await clash.async_start()
    port = first.port
    await first.async_stop()
    again = RtspServer("127.0.0.1", port, AccessPolicy())
    await again.async_start()  # reuse_address: no TIME_WAIT problem after a reload
    assert again.port == port and again.url_for(PATH) == f"rtsp://127.0.0.1:{port}/{PATH}"
    await again.async_stop()


# ------------------------------------------------------- stale nonce, cold PLAY


async def test_stale_nonce_gets_a_fresh_challenge_without_delay_or_ban(monkeypatch) -> None:
    monkeypatch.setattr(rtsp_mod, "AUTH_FAILURE_DELAY", 5.0)  # a counted failure would stall the test
    server = _server(AUTH_DIGEST, clock=lambda: 1000.0)
    await _run(server)
    for _ in range(6):  # a client that replays the challenge of an earlier connection on every reconnect
        c = await _connect(server, AuthClient)
        c.nonce = "nonce-of-an-older-connection"
        status, hdrs, _ = await asyncio.wait_for(
            RtspClient.request(c, "DESCRIBE", c.url(PATH), Authorization=c._authorization("DESCRIBE", c.url(PATH))), 2
        )
        assert status == 401 and "nonce-of-an-older-connection" not in hdrs["www-authenticate"]
        fresh = AuthClient(c.reader, c.writer, c.port)  # same connection, now with the new challenge
        fresh.nonce = re.search(r'nonce="([^"]+)"', hdrs["www-authenticate"]).group(1)
        assert (await fresh.request("DESCRIBE", fresh.url(PATH)))[0] == 200
    assert not server._throttle.banned("127.0.0.1")
    await server.async_stop()


async def test_play_is_answered_while_a_cold_camera_session_is_still_opening(monkeypatch) -> None:
    monkeypatch.setattr(rtsp_mod, "PLAY_REPLY_WAIT", 0.2)
    server = _server(AUTH_NONE)
    src = await _run(server)
    real = src.async_subscribe_media

    async def slow(audio: bool = True):
        await asyncio.sleep(0.8)  # the camera login takes a moment
        return await real(audio)

    src.async_subscribe_media = slow
    c = await _connect(server)
    await c.play(PATH)  # PLAY is answered before the subscription is there
    assert not src.subs
    await _eventually(lambda: src.subs)
    src.feed(2)
    assert (await c.frame())[0] in (0, 2)
    await c.close()
    await _eventually(lambda: not src.subs)  # released again
    await server.async_stop()
