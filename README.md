# iWFCam for Home Assistant

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=J0EK3R&repository=iwfcam-homeassistant&category=integration)
[![Open your Home Assistant instance and start setting up the iWFCam integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=iwfcam)

Custom integration for iWFCam cameras (UDP "TEG" protocol). It talks to the camera on the local network only, so the
camera can stay blocked from the internet. The protocol is a Python port of
[iwfcam-bridge](https://github.com/J0EK3R/iwfcam-bridge); no binary, no cloud account and no extra Python packages
are needed.

**Status: early.** Picture, availability and time sync work. The app's settings (IR light, password, sleep mode, ...)
are not decoded yet; the integration contains the tools to decode them, see
[docs/reverse-engineering.md](docs/reverse-engineering.md).

## Features

| Entity / function | What it does |
| --- | --- |
| Camera | MJPEG picture straight from the camera (snapshot and MJPEG stream). The camera session is opened on demand and closed after the idle timeout (default 30 s). |
| Connectivity (binary sensor) | On while the camera answers the LAN search (polled every 30 s). |
| Session (sensor) | `idle`, `connected` or `streaming`. Session port and frame counter are available as disabled diagnostic sensors. |
| Sync time (button) | Sets the camera clock to the Home Assistant time (also done at the start of every session). |
| `iwfcam.send_raw_command` (service) | Sends any control command (class, sub command, hex payload) and returns the camera's answers. For decoding the app's commands. |
| Diagnostics download | Contains the last 200 control records the camera sent (hex and text). |
| Device | Firmware version and MAC address from the camera's info service (UDP 17900). With the MAC, Home Assistant merges the camera with the device of a router integration (FRITZ!Box Tools, UniFi, ...) automatically. |
| Config flow | IP address or network search, password (empty = try `8888` and the empty password), re-authentication when the password changes. |

Planned, once decoded from captures: IR light / night vision, camera password, sleep mode, flip/mirror, image
settings, reboot, Wi-Fi signal.

## Installation

The integration icon is shipped in `custom_components/iwfcam/brand/` (source: `docs/brand/icon.svg`). Home Assistant
2026.3 and newer shows it automatically; older versions show the generic placeholder.

### HACS (custom repository)

Click the button to open the repository in HACS (adds it as a custom repository if needed):

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=J0EK3R&repository=iwfcam-homeassistant&category=integration)

Or by hand:

1. HACS -> three-dot menu -> Custom repositories -> `https://github.com/J0EK3R/iwfcam-homeassistant`, type
   Integration.
2. Install "iWFCam" and restart Home Assistant.

### Manual

Copy `custom_components/iwfcam` into the `custom_components` folder of your Home Assistant configuration and
restart.

## Setup

Settings -> Devices & services -> Add integration -> iWFCam, or:

[![Open your Home Assistant instance and start setting up the iWFCam integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=iwfcam)

- **IP address**: the camera's address. Leave it empty to search the network by broadcast.
- **Password**: the camera password (at most 15 characters). Leave it empty to try the factory password `8888` and
  the empty password; the password the camera accepts is stored.

Requirements, the same as for the bridge:

- Home Assistant and the camera are in the same IP network (no NAT in between): the login tells the camera where to
  send the media.
- The camera's sleep mode is disabled in its app. A sleeping camera does not answer and cannot be woken over the LAN.
- The camera has 8 session slots. The integration uses one only while somebody watches the picture or a command runs.

### Options

- **Stream source**: optional RTSP URL, for example the H.264 stream of the go2rtc bridge
  (`rtsp://127.0.0.1:8554/cam1_h264`, see the bridge's
  [go2rtc docs](https://github.com/J0EK3R/iwfcam-bridge/blob/main/docs/go2rtc.md)). With it, the camera dialog uses
  WebRTC/HLS (with audio) instead of MJPEG.
- **Session idle timeout**: seconds without viewers before the camera session is closed (10-600, default 30).

## Raw command service

```yaml
action: iwfcam.send_raw_command
data:
  config_entry_id: 0123456789abcdef0123456789abcdef
  command_class: 0
  sub_command: 1
  payload: "00 00 00 00 01 00 00 00"
  wait: 2
```

The response lists every control record the camera sent within `wait` seconds (`type` 1 = camera originated command,
2 = answer). Unknown commands can change camera settings, so try commands from captures, not random values.

## Development

```sh
pip install -r requirements_test.txt
ruff check .
pytest -q
```

The tests run the protocol client and the integration against an in-process fake camera on 127.0.0.1.
`tools/decode_capture.py` decodes pcap/pcapng captures of the app, `tools/probe_commands.py <camera-ip>` sends the
app's read requests to a camera and prints the answers (both need no extra packages).

## License

MIT, see [LICENSE](LICENSE).
