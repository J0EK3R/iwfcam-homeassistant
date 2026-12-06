#!/usr/bin/env python3
"""Serve one camera as an access-controlled RTSP stream without Home Assistant.

Runs the integration's own client and external RTSP listener, so go2rtc, ffmpeg
or Frigate can be tested against a real camera on the bench: allow list, Digest /
Basic login, secret path and the shared camera session. Every 10 seconds (``--status-period``) the
status is read as well (like the integration's poll) to show that it joins the
open session instead of logging in again.

    python3 tools/serve_rtsp.py --host 192.0.2.50 --password 8888 \\
        --listen 127.0.0.1 --port 8560 --allow 127.0.0.1 \\
        --auth digest --user iwfcam --pass 'a-long-password'

The log shows the camera login count and whether a session is open, never the
password or the path. ``--print-url`` prints the full ready-to-paste line (it
contains the secrets). No Home Assistant instance is needed, but the integration
package is imported, so run it with the Python environment of the tests
(requirements_test.txt); stop with Ctrl+C.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import secrets
import sys
from pathlib import Path

# Import the integration as a package (its parts use relative imports); stream/manager.py is not needed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.iwfcam.const import AUTH_MODES, OPEN_STREAM_PATH  # noqa: E402
from custom_components.iwfcam.protocol import IWFCamClient  # noqa: E402
from custom_components.iwfcam.stream import access  # noqa: E402
from custom_components.iwfcam.stream.rtsp import RtspServer  # noqa: E402

_LOGGER = logging.getLogger("serve_rtsp")


def parse_args() -> argparse.Namespace:
    """Command line options."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", required=True, help="camera address or host name")
    parser.add_argument("--password", help="camera password (default: try 8888 and the empty password)")
    parser.add_argument("--listen", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=8560, help="TCP port to listen on")
    parser.add_argument("--allow", default="127.0.0.1", help="allowed client IPs / networks, comma separated")
    parser.add_argument("--auth", choices=AUTH_MODES, default="digest", help="login mode")
    parser.add_argument("--user", default="iwfcam", help="stream user name")
    parser.add_argument("--pass", dest="stream_password", help="stream password (default: random, not printed)")
    parser.add_argument("--no-secret-path", action="store_true", help=f"serve under /{OPEN_STREAM_PATH}")
    parser.add_argument("--idle-timeout", type=float, default=30.0, help="camera session idle timeout in seconds")
    parser.add_argument("--status-period", type=float, default=10.0, help="seconds between the status reads")
    parser.add_argument("--print-url", action="store_true", help="print the full URL including the secrets")
    return parser.parse_args()


async def poll_status(client: IWFCamClient, period: float) -> None:
    """Read the status periodically and log the session counters (proves the session is shared)."""
    while True:
        await asyncio.sleep(period)
        try:
            await client.async_read_status()
        except (OSError, TimeoutError, ConnectionError) as err:
            _LOGGER.warning("status poll failed: %s", type(err).__name__)
        _LOGGER.info(
            "camera logins=%d connected=%s streaming=%s",
            client.stats.sessions, client.connected, client.streaming,
        )


async def main() -> None:
    """Start the listener and serve until interrupted."""
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    password = args.stream_password or secrets.token_urlsafe(18)
    options = {
        "external_listen": args.listen, "external_port": args.port, "external_allowed": args.allow,
        "external_auth": args.auth, "external_username": args.user, "external_password": password,
        "external_secret_path": not args.no_secret_path, "external_token": access.new_path_token(),
    }
    policy = access.policy_from_options(options)
    client = IWFCamClient(args.host, args.password, idle_timeout=args.idle_timeout)
    server = RtspServer(args.listen, args.port, policy, max_clients=8)
    await server.async_start()
    server.register(access.stream_path(options), client)
    if args.print_url:
        print(access.build_source_line(options, args.listen))  # the only place the secrets are shown
    _LOGGER.info(
        "serving on %s:%d, auth=%s, allowed=%s, secret path=%s",
        args.listen, server.port, args.auth, args.allow, not args.no_secret_path,
    )
    poller = asyncio.create_task(poll_status(client, args.status_period))
    try:
        await asyncio.Event().wait()
    finally:
        poller.cancel()
        await server.async_stop()
        await client.async_close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
