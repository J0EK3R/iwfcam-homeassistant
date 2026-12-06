#!/usr/bin/env python3
"""Send the app's "get" requests to an iWFCam camera and print the answers.

The PCAPdroid captures of the app contain these requests but not the camera's
answers (the camera sends them past PCAPdroid). This script logs in with the
integration's protocol client, sends every request once, collects all control
records the camera sends back and prints them as hex and text. It also queries
the second discovery service on UDP 17900 (MAC, firmware).

Only requests without payload are sent: they read settings, they do not change
any. No vendor server is contacted. Needs Python 3.11+ and nothing else.

    python3 tools/probe_commands.py 192.168.1.50 --password 8888
    python3 tools/probe_commands.py 192.168.1.50 --json > probe.json

The output can contain the Wi-Fi name and other private settings of the camera:
check it before sharing it publicly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

# Use the protocol package of the integration without Home Assistant.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "iwfcam"))

from protocol import IWFCamClient  # noqa: E402
from protocol.info import async_query_device_info  # noqa: E402

# Requests seen in the app captures while a settings page is open (class, sub).
GET_REQUESTS: list[tuple[int, int]] = [
    (0x0D, 1),
    (0x0E, 2),
    (0x0F, 0),
    (0x0F, 2),
    (0x13, 1),
    (0x15, 0),
    (0x1A, 0),
    (0x22, 0),
    (0x22, 4),
]

def printable(data: bytes) -> str:
    """Bytes as text, non-printable characters as dots."""
    return "".join(chr(b) if 32 <= b < 127 else "." for b in data)


async def probe(host: str, password: str | None, wait: float, info_port: int = 17900) -> dict:
    """Log in, send every request, return what came back."""
    client = IWFCamClient(host, password, idle_timeout=120, log_private=True)
    result: dict = {"host": host, "requests": []}
    try:
        details = await async_query_device_info(host, port=info_port)  # UDP 17900, no login
        result["device_info"] = asdict(details)
    except TimeoutError:
        result["device_info"] = None
    try:
        info = await client.async_search(timeout=5)
        result["search"] = {"uid": info.uid, "session_port": info.port, "hash_level": info.hash_level}
        await client.async_sync_time()  # opens the session (login)
        await asyncio.sleep(1.5)  # let the camera's unsolicited records arrive
        result["unsolicited"] = [
            _record(e.record) for e in client.control_log if e.direction == "rx"
        ]
        for cls, sub in GET_REQUESTS:
            records = await client.async_send_raw(cls, sub, b"", wait=wait)
            result["requests"].append(
                {"class": f"0x{cls:x}", "sub": f"0x{sub:x}", "answers": [_record(r) for r in records]}
            )
    finally:
        await client.async_close()  # stream off + logout
    return result


def _record(rec) -> dict:
    return {
        "type": rec.type,
        "class": f"0x{rec.cls:x}",
        "sub": f"0x{rec.sub:x}",
        "len": len(rec.payload),
        "hex": rec.payload.hex(" "),
        "text": printable(rec.payload),
    }


def _print_record(r: dict) -> None:
    """Print one record: header line, hex, text."""
    print(f"  type={r['type']} class={r['class']} sub={r['sub']} len={r['len']}")
    print(f"    {r['hex']}")
    print(f"    {r['text']}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="IP address of the camera")
    ap.add_argument("--password", help="camera password (default: try 8888 and the empty password)")
    ap.add_argument("--wait", type=float, default=1.5, help="seconds to collect answers per request")
    ap.add_argument("--json", action="store_true", help="print JSON")
    args = ap.parse_args()

    result = asyncio.run(probe(args.host, args.password, args.wait))

    if args.json:
        json.dump(result, sys.stdout, indent=1)
        print()
        return 0
    print("search:", result.get("search"))
    print("device info (udp 17900):", result["device_info"])
    print("\nunsolicited records after login:")
    for r in result["unsolicited"]:
        _print_record(r)
    for req in result["requests"]:
        print(f"\nrequest class={req['class']} sub={req['sub']}: {len(req['answers'])} answer(s)")
        for r in req["answers"]:
            _print_record(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
