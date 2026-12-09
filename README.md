# iWFCam for Home Assistant

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=J0EK3R&repository=iwfcam-homeassistant&category=integration)
[![Open your Home Assistant instance and start setting up the iWFCam integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=iwfcam)

Custom integration for iWFCam cameras (UDP "TEG" protocol). It talks to the camera on the local network only, so the
camera can stay blocked from the internet. The protocol is a Python port of
[iwfcam-bridge](https://github.com/J0EK3R/iwfcam-bridge); no binary, no cloud account and no extra Python packages
are needed (the optional firmware feature contacts the vendor's update service, see [docs/firmware.md](docs/firmware.md)).

**Status: early.** Picture, availability, time sync, the status values (battery, sleep mode, Wi-Fi signal, versions)
and the image controls (night vision, status LED, flip, mirror, brightness, contrast) work. Other settings (camera
password, sleep mode, ...) are not decoded yet; the integration contains the tools to decode them, see
[docs/reverse-engineering.md](docs/reverse-engineering.md).

## Features

| Entity / function | What it does |
| --- | --- |
| Camera | MJPEG picture straight from the camera (snapshot and MJPEG stream). With Home Assistant's go2rtc also a WebRTC live view **with sound**, no bridge needed (see [docs/streaming.md](docs/streaming.md)). The camera session is opened on demand, shared by everything, and closed after the idle timeout (default 30 s). |
| External go2rtc stream (option) | Optional access-controlled RTSP stream per camera for a go2rtc outside Home Assistant or Frigate: own port, allowed addresses, Digest / Basic login, secret path; the integration stays the only client of the camera (see [docs/streaming.md](docs/streaming.md)). Off by default. |
| Connectivity (binary sensor) | On while the camera answers the LAN search (polled every 30 s). |
| Session (sensor) | `idle`, `connected` or `streaming`. Session port and frame counter are available as disabled diagnostic sensors. |
| Battery (sensor) | Battery level in percent. |
| Charging (binary sensor) | Charging / external power. Confirmed by unplugging USB power on two cameras. The flag can lag by about 30 s, and the battery percentage is coarse: it still showed 100 % at about 4.14 V. |
| Battery voltage (sensor) | In mV; diagnostic, disabled by default. |
| Sleep mode (binary sensor) | Diagnostic: on when sleep mode is enabled in the camera. A repair issue (warning) asks you to switch it off in the camera app; the integration does not change the sleep mode itself. |
| Wi-Fi signal (sensor) | Signal quality of the connected network in percent; diagnostic. |
| Night vision (switch) | Switches the IR LEDs and the IR cut filter (picture turns grey, the LEDs glow dark red). Shows the state the camera reports. Night vision is switched manually only: "off" means day mode, the camera does not switch to night vision by itself. |
| Status LED (switch) | The red status LEDs of the camera; configuration entity. Shows the state the camera reports. |
| Flip vertical / Mirror horizontal (buttons) | Turn the picture upside down / left to right. The camera only offers a **toggle** and does not report the state, so these are buttons: each press sends exactly one command (never repeated), a second press restores the picture. |
| Brightness / Contrast (numbers) | Sliders 0..100 (configuration entities). The camera only acknowledges a change; the value is read back with the status poll or at stream start, so the slider shows the value you set until the next poll corrects it (for example after a change in the camera app). |
| SD card and recordings (sensors, controls, services) | Capacity, free space and used share (MiB), recording state and settings, the recordings list (`Recordings` sensor, `list_recordings` service), a media browser that downloads and plays recordings (AVI, no conversion; `download_recording` service), a recording mode and recording schedule window (start/end times), a Reboot camera button, a guarded SD card format (needs the `Allow SD card format` switch, 60 s) and the night-vision schedule (`Night vision schedule` switch plus start and end time entities). **Changing the record settings and the night-vision schedule is derived from static analysis, not verified on hardware.** See [docs/sdcard.md](docs/sdcard.md). |
| Firmware (update), Custom firmware (binary sensor), Firmware version / Latest official firmware version / Firmware model / Firmware variant (diagnostic sensors, always visible), Firmware source (select), Saved firmware image (diagnostic sensor), Download firmware (button), Flash firmware (button), Allow firmware flashing (switch) | Shows the installed firmware next to the latest **official** one and installs it; restores a saved stock image or flashes an image of your own. **Unvalidated on real hardware, can brick the camera, at your own risk**; flashing needs the confirmation switch. A model string with a middle token other than `A` marks a custom firmware. Only the latest official version is available (no history); it is also kept on disk (since 0.12.0), see the Saved firmware image sensor, and **Latest official firmware** flashes that saved image in one click, no path needed, even when the camera is already up to date (since 0.13.0). The firmware entities are grouped on a linked "Firmware" device under the camera. See [docs/firmware.md](docs/firmware.md). |
| Sync time (button) | Sets the camera clock to the Home Assistant time (also done at the start of every session). |
| `iwfcam.send_raw_command` (service) | Sends any control command (class, sub command, hex payload) and returns the camera's answers. For decoding the app's commands. |
| Diagnostics download | Contains the last 200 control records the camera sent (hex and text). |
| Device | Firmware and hardware version, MAC address (firmware and MAC from the camera's info service on UDP 17900, versions also from the status records). With the MAC, Home Assistant merges the camera with the device of a router integration (FRITZ!Box Tools, UniFi, ...) automatically. |
| Config flow | IP address or host name, or network search, password (empty = try `8888` and the empty password), re-authentication when the password changes. |

The status values are read once a minute with a short session (a few seconds, closed again right away; an open
session is reused and left open). While somebody watches the picture the camera's own status pushes update them about
every 2 s. A camera with sleep mode on goes dark after its idle time and then stops answering, so all entities become
unavailable; the sleep mode entity and the repair issue can only show up while the camera is awake.

Controls only ever send the commands of a fixed allow-list (night vision, status LED, flip, mirror, brightness,
contrast, password change) plus, only after the explicit confirmation switch, the firmware flash command. The raw command service stays available for experiments; the "request sleep" command and
the password class are blocked there.
A control action opens a short session when none is open and closes it right after; an open session (picture, status
poll) is shared. Resolution is not offered: the camera ignores the command.

The camera password can be changed in the options (see "Change the camera password").

Planned, once decoded from captures: switching sleep mode (the current state is read-only today),
reboot.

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

- **IP address or host name**: the camera's address, for example `192.168.1.50` or `camera1.local`. A host
  name is looked up on every search, so a changing DHCP address is followed. Leave it empty to search the network by
  broadcast.
- **Password**: the camera password (at most 15 characters). Leave it empty to try the factory password `8888` and
  the empty password; the password the camera accepts is stored.

Requirements, the same as for the bridge:

- Home Assistant and the camera are in the same IP network (no NAT in between): the login tells the camera where to
  send the media.
- The camera's sleep mode is disabled in its app. A sleeping camera does not answer and cannot be woken over the LAN.
- The camera has 8 session slots. The integration uses one only while somebody watches the picture or a command runs.

### Several cameras

Add the integration once per camera. Every camera gets its own config entry (identified by its UID), its own device
and its own entities; nothing is shared between them. With a host name as address the entry is titled
`iWFCam <first label of the name>` (for example `iWFCam camera1`), with an IP address `iWFCam <UID>`.

### Options

Configure opens a menu: **Stream and session** (the options below) and **Change camera password** (see further down).

- **Built-in stream for Home Assistant** (default on): offers the camera to Home Assistant's go2rtc as a local stream
  source (WebRTC with sound, needs `ffmpeg`, see [docs/streaming.md](docs/streaming.md)).
- **Stream source**: optional RTSP URL that overrides the built-in stream, for example the H.264 stream of the go2rtc
  bridge (`rtsp://127.0.0.1:8554/cam1_h264`, see the bridge's
  [go2rtc docs](https://github.com/J0EK3R/iwfcam-bridge/blob/main/docs/go2rtc.md)). Use it with an external go2rtc, Frigate
  or a pre-transcoded stream.
- **Stream for an external go2rtc** (default off): a second RTSP listener on a fixed port with allowed client addresses,
  Digest / Basic login and a secret path, for a go2rtc on another host or Frigate. The options dialog shows the
  ready-to-paste source line. RTSP is not encrypted: see the security notes in
  [docs/streaming.md](docs/streaming.md#external-go2rtc-since-060).
- **Session idle timeout**: seconds without viewers before the camera session is closed (10-600, default 30).

### Firmware update and restore (since 0.8.0)

Configure -> **Firmware: local image** uploads an own firmware image (or, as a fallback, sets its host path) for the
`file` source of the Flash firmware button. Everything about checking, updating, restoring and the warnings is in
[docs/firmware.md](docs/firmware.md). The integration contacts the vendor's update service only for this feature.

### Change the camera password

Settings -> Devices & services -> iWFCam -> Configure -> **Change camera password** (since 0.7.0; the camera must be connected).
Enter the new password twice: 1 to 15 printable ASCII characters (no umlauts, no leading or trailing space), different
from the current one.

What happens: the new password is sent to the camera (twice, 100 ms apart, the camera acknowledges it), stored in the
config entry at once and verified with a fresh login. A running stream is not interrupted and the entry is not
reloaded. The result is one of three messages:

- **changed**: the camera accepts the new password.
- **not applied**: the camera kept the old password; the old one is restored, nothing changed.
- **unverified**: the new password was sent but could not be confirmed (for example the camera went away). The new
  password stays stored; if it is wrong, Home Assistant starts the usual re-authentication, where you enter the real one.

Other clients need the new password afterwards: a go2rtc with a direct camera URL, other apps and the bridge.

There is deliberately no service or action for this: data of a service call is visible on the event bus, in automation
traces and in the logbook. The form of the options dialog is neither. Passwords are never logged; diagnostics redact
the stored one and the control log shows only the length of the change command.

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
The command class `0x22` / sub `5` is refused: it puts the camera to sleep, and a sleeping camera cannot be woken over
the LAN. The class `0x12` (password change) is refused as well; use the options dialog for it.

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
