# Decoding the app's commands

The integration knows the commands the bridge needs (search, login, live, heartbeat, time sync). Everything else the
iWFCam app can do still has to be decoded. Very likely all settings use the same control record as the known commands:

```
2TEG | u16 type 1 | u16 length | u32 session | u32 class | u32 sub | u32 n | u32 0 | payload[n]
```

So for every function we need: class, sub command and the meaning of the payload, plus the answer (type 2) of the
camera. One short capture per function is enough.

## 1. Capture the app's traffic

The app has to talk to the camera on the LAN (block the camera's internet access at the router, as for the bridge,
then the app cannot use the vendor server either).

**Android: PCAPdroid (no root, recommended).** Install PCAPdroid from F-Droid or the Play Store, select "Target apps"
-> iWFCam, dump mode "PCAP file", start. Afterwards share the `.pcap` file.

**Router capture.** A FRITZ!Box can capture on the Wi-Fi interface (`http://fritz.box/html/capture.html`), OpenWrt
with `tcpdump -i br-lan -w app.pcap host <camera-ip>`. Wireshark on a PC only sees the phone's traffic with a
mirror port.

### Procedure per function

1. Start the capture.
2. Open the camera in the app, wait about 5 s.
3. Change exactly **one** setting, wait 5 s, change it back, wait 5 s. Write down the order (for example
   "IR on, IR off").
4. Stop the capture and name the file after the function, for example `ir_on_off.pcap`.

Useful captures, in this order:

| File | What to do in the app |
| --- | --- |
| `app_start.pcap` | Only open the camera and its settings page. Shows how the app reads the current settings and the device information. |
| `ir_on_off.pcap` | IR light / night vision: every mode once (auto, on, off). |
| `sleep_mode.pcap` | Sleep mode on and off. |
| `flip_mirror.pcap` | Flip and mirror the picture. |
| `password_change.pcap` | Change the camera password to a test value and back. |
| `reboot.pcap` | Restart the camera (if the app offers it). |
| further pages | Motion detection, SD card, resolution, volume, ... |

Screenshots of the app's settings pages help to match the values.

## 2. Decode the capture

```sh
python3 tools/decode_capture.py ir_on_off.pcap --camera 192.168.1.50
```

The output lists every search, login and control record in time order with direction, class, sub command and payload
(hex and text). Media and ACK records are only counted, heartbeats are hidden (`--heartbeats` shows them). The
password field of the login is never printed. `--json` writes the same as JSON.

## 3. Try the command

With the `iwfcam.send_raw_command` service (Developer tools -> Actions) the decoded command can be sent from Home
Assistant. The response shows the camera's answer. The integration's diagnostics download additionally contains all
control records the camera sent unprompted (device information, Wi-Fi list, stream parameters).

Once a command is confirmed it is added to `protocol/control.py` and becomes an entity (switch, select, button,
sensor).

## Known so far

| Function | Class / sub | Payload | Source |
| --- | --- | --- | --- |
| Live on/off | 0 / 1 | `u32 channel (0)`, `u32 mask` (bit 0 video, bit 1 audio, 0 = stop) | bridge |
| Stream parameters (camera -> client) | 0 / 8 .. 0xb (`8 \| live mask`) | 640x480, 20 fps, `MJPG`, audio 8000 Hz | bridge |
| Heartbeat | 2 / 0 | `u32 0`, `u16 counter`, `u16 0` | bridge |
| Time sync | 0x15 / 2 | eight u32: year, month, day, hour, minute, second, unix time, 0 | bridge |
| Logout | 3 / 1 | none; sent twice before every new login and when the app leaves the camera (same session port afterwards, so no reboot) | app capture |
| Battery push (camera -> client, every ~2 s) | 0xd / 9 | 20 bytes, see "Status records" | probe output |
| Read power / sleep configuration | 0x22 / 0 | none; answer 88 bytes | probe output |
| Read Wi-Fi status and scan list | 0xe / 2 | none; answer 12 + n x 36 bytes | probe output |
| Read device / network information | 0x1a / 0 | none; answer 132 bytes | probe output |
| Settings (write) | 0x13, 0x8, 0x6, 0x7 | see "Settings commands" | LAN test |
| Change password | 0x12 / 1 | 68 bytes plain text, see "Change password" | LAN test |
| Request sleep (do not send) | 0x22 / 5 | camera stops answering on the LAN | - |
| Set Wi-Fi (station mode) | 0xe / 3 | 130 bytes: SSID char[64], Wi-Fi password char[64], 2 more bytes; plain text | app capture |

## Status records (read-only)

Decoded from the output of `tools/probe_commands.py` (firmware `1.5.12 A BH&C`). Offsets are payload offsets, all
integers little endian, bit 0 is the least significant bit. Confidence: **certain** = confirmed by a second
independent source, **likely** = consistent layout and plausible value but not yet confirmed by a state change,
**guess** = interpretation only.

General behaviour:

- A read request gets the data as a type 1 record with the same class and sub, followed by an empty type 2 record
  (acknowledgement). `0xf/2` and `0x22/4` only return the empty acknowledgement.
- After the login (and the time sync) the camera pushes unprompted: `0x15/0`, `0x13/1`, `0x1a/0`, `0xe/2` and
  `0xd/9`. The payloads equal the answers to explicit requests.
- `0xd/9` repeats about every 2 s as long as the session is open.
- **Never send `0x22` / sub `5`: it puts the camera to sleep, it then no longer answers on the LAN.** The integration
  reads only `0x22/0`, `0xe/2`, `0x1a/0` and `0x13/1`, writes only the commands of "Settings commands" (and the password change) and refuses
  `0x22/5` everywhere, also in the raw command service.

### 0xd / 9 - battery push (20 bytes)

| Offset | Size | Type | Meaning | Confidence |
| --- | --- | --- | --- | --- |
| 0x00 | 4 | u32 | version (0) | likely |
| 0x04 | 4 | u32 | device type (0) | guess |
| 0x08 | 4 | u32 | report type, 16 = battery / power | likely |
| 0x0c | 4 | u32 | bits 0-7 battery percent (coarse: 100 % still shown at about 4.14 V); bit 8 charging / external power, cleared when USB power is unplugged (can lag about 30 s) | likely / certain |
| 0x10 | 4 | u32 | battery voltage in mV (drops from about 4.7-4.9 V to about 4.1-4.2 V when USB power is unplugged) | certain |

### 0x22 / 0 - power and sleep configuration (88 bytes)

| Offset | Size | Type | Meaning | Confidence |
| --- | --- | --- | --- | --- |
| 0x00 | 1 | u8 | version | likely |
| 0x01 | 1 | u8 | last wake-up reason | guess |
| 0x02 | 1 | u8 | battery percent | likely |
| 0x03 | 1 | u8 | PIR wake-up level | guess |
| 0x04 | 2 | u16 | battery voltage in mV | likely |
| 0x06 | 2 | u16 | idle time before sleep in s | likely |
| 0x08 | 4 | u32 | flags: bit 0 sleep mode enabled, bit 2 sleep when the link is idle | likely / guess |
| 0x0c | 4 | u32 | wake-up timer | guess |
| 0x10 | 4 | u32 | wake-up capabilities (bit 1 external power detection) | guess |
| 0x14 | 4 | u32 | wake-up capabilities 2 | guess |
| 0x18 | 64 | - | reserved (zero) | likely |

### 0xe / 2 - Wi-Fi status and scan list (12 + n x 36 bytes)

| Offset | Size | Type | Meaning | Confidence |
| --- | --- | --- | --- | --- |
| 0x00 | 4 | u32 | status bits: bit 0 connected, bit 1 active, bit 2 access point mode | likely |
| 0x04 | 4 | IPv4 | station address | certain |
| 0x08 | 4 | u32 | entry count | certain / open |
| 0x0c + 36 k | 32 | char[32] | network name, NUL padded | certain |
| +0x20 | 1 | u8 | authentication mode | guess |
| +0x21 | 1 | u8 | encryption mode | guess |
| +0x22 | 1 | u8 | signal quality in percent (a percentage, not dBm) | likely |
| +0x23 | 1 | u8 | 1 = the connected network | likely |

The entry count was 7 while only 6 entries (228 bytes) were present: a parser has to trust the payload length, not the
count. A mesh network appears once per access point, all of them flagged as connected. The integration takes the best
signal of the flagged entries and never reads or stores the network names.

### 0x1a / 0 - device and network information (132 bytes)

| Offset | Size | Type | Meaning | Confidence |
| --- | --- | --- | --- | --- |
| 0x00 | 32 | char[32] | camera name | certain |
| 0x20 | 4 | u32 | status LED mode (0 off, 1 on, 2 flashing) | likely / guess |
| 0x28 | 2 | u16 BE | UDP session port | certain |
| 0x2b | 1 | u8 | DHCP enabled | likely |
| 0x2c | 4 | IPv4 | address | certain |
| 0x30 | 4 | IPv4 | netmask | certain |
| 0x34 | 4 | IPv4 | gateway | certain |
| 0x38 | 4 | IPv4 | DNS server | likely |
| 0x3c | 4 | 4 x u8 | hardware version, e.g. `1.2.0.0` | likely |
| 0x40 | 4 | 4 x u8 | firmware version, e.g. `1.5.12.0` | certain |
| 0x44 | 1 | u8 | capability bits | guess |
| 0x4c | 1 | u8 | extended capability (sleep supported?) | guess |

## Findings from the first app captures (PCAPdroid, December 2026)

Two captures of the app during setup (camera in access point mode, camera address 192.168.10.1, phone
192.168.10.100):

- **Answers of the camera are missing.** The login tells the camera the phone's real Wi-Fi address; the camera sends
  all session records there, past PCAPdroid's VPN interface. Only the search and login answers were captured. The
  commands below are therefore known without their answers. Next step: send them from Home Assistant with
  `iwfcam.send_raw_command`, which shows the answer.
- **Commands without payload the app sends while a settings page is open** (probably "get" requests, the even/odd
  sub numbers look like get/set pairs: `0x15/0` get time - `0x15/2` set time, `0xe/2` - `0xe/3` set Wi-Fi):
  `0xd/1`, `0xe/2`, `0xf/0`, `0xf/2`, `0x13/1`, `0x15/0`, `0x1a/0`, `0x22/0`, `0x22/4`. The settings page polls them
  every 2 s together with `0/1` (live, mask 0).
- In the live view the app sends `0x15/2` (time) twice per second and every 3 s a type 3 record with subtype 3
  (60 bytes, app -> camera), purpose unknown.
- **Second discovery protocol on UDP 17900.** Besides the TEG search (10104) the app broadcasts 8-byte requests
  `00 00 <seq> <02|03> 08 00 00 00`. The camera answers with 240 bytes `05 00 <seq> 00 f0 00 00 00` followed by:
  IPv4 address (0x14), netmask (0x18), gateway (0x20), MAC (0x24), firmware string (0x2c, e.g. `1.5.12 A BH&C`),
  four vendor server names/addresses (0x3c, 0x5c, 0x7c, 0x9c; `*.ismartol.com`), UID (0xbc) and at 0xe2 a short
  string that equals the factory password. Without any login. Useful for firmware/MAC sensors; a security weakness.
- **The app sends the Wi-Fi password in plain text** (`0xe/3`) and the app itself registers with vendor servers
  (`0TEG`/`1TEG` to UDP 10101/10102 on several Alibaba cloud addresses). Do not publish raw captures.

## Settings commands

Tested over the LAN on two cameras (each command sent once, effect checked on the pictures of both cameras and on
the answers). One send is enough on the LAN. Every command is acknowledged with an empty type 2 record of the
request's class (sub 0).

| Function | Class / sub | Payload | State |
| --- | --- | --- | --- |
| Night vision on / off | 0x13 / 3, 0x13 / 4 | none | settings record `0x13/1`, pushed after the command |
| Status LED | 0x13 / 5 | 12 bytes `ff00 VV00 ff000000 00000000` | settings record `0x13/1`, pushed after the command |
| Flip vertical (**toggle**) | 0x8 / 1 | none | not readable |
| Mirror horizontal (**toggle**) | 0x8 / 2 | none | not readable |
| Brightness | 0x6 / value (0..100) | none | stream parameters `0x0/8..0xb` |
| Contrast | 0x7 / value (0..100) | none | stream parameters `0x0/8..0xb` |
| Resolution | 0x4 / (width << 16 \| height), then 0xc / 1 | none | **no effect**: the picture stays 640x480 |

- Status LED: `VV` = 1 switches the LEDs off, `VV` = 0 on (seen on the other camera's picture). The other bytes are
  constant.
- Night vision: the IR LEDs glow, the picture turns grey and the frame rate drops for a moment. Night vision is
  switched manually only: "off" means day mode, the camera does not switch to night vision by itself.
- Flip and mirror: the same command twice restores the picture. A camera may be mounted upside down; the state is not
  readable, so the integration offers buttons.
- The value of brightness and contrast is the sub command itself.

### Change password (0x12 / 1)

Payload (68 bytes, plain text, not hashed):

| Offset | Size | Content |
| --- | --- | --- |
| 0x00 | 32 | old password, NUL padded |
| 0x20 | 32 | new password, NUL padded (at most 15 characters) |
| 0x40 | 4 | u32 0 |

- The record is sent twice, 100 ms apart; each copy is acknowledged with an empty type 2 record `0x12/0`.
- The running session stays open and keeps streaming. New logins need the new password, the old one is rejected at
  once (login result 3). The duplicate after a successful change is acknowledged and has no effect.
- Allow-list: exactly `0x12/1` with a structurally valid 68 byte payload (old field 0..15 printable ASCII characters,
  new field 1..15, NUL padding only, zero tail). Every other `0x12` variant is refused. The command is a credential
  command: it is never logged, and the control log keeps only its length.
- Tested over the LAN on one camera: change to a test password and back, both directions confirmed by logins.

### 0x13 / 1 - settings record (40 bytes)

A plain read request (no payload) is answered with this record as type 1; it is also pushed after every `0x13`
command and after the login. Used offsets only.

| Offset | Size | Meaning | Confidence |
| --- | --- | --- | --- |
| 0x08 | u16 | IR LEDs: 0 = off, 1 = on | certain |
| 0x0a | u16 | IR cut filter, follows the IR LEDs (0 / 1) | certain |
| 0x0c | u32 | flag word: `0x09` = status LEDs on, bit 4 (`0x10`) set = status LEDs off | certain |

### 0 / 8 .. 0xb - stream parameters (84 bytes)

Answer to a live request; the sub command is `8 | mask`. A live request with mask 0 (no video, no audio) is answered
with sub 8, so brightness and contrast can be read without starting a stream. **Never send mask 0 while a stream
runs: it stops the stream.**

| Offset | Size | Meaning | Confidence |
| --- | --- | --- | --- |
| 0x10 | u32 | width (640) | certain |
| 0x14 | u32 | height (480) | certain |
| 0x18 | u32 | frame rate (20) | likely |
| 0x1c | u32 | brightness 0..100 | certain |
| 0x20 | u32 | contrast 0..100 | certain |
| 0x3c | char[4] | video codec `MJPG` | certain |

## Audio

With live mask bit 1 the camera sends audio records (media type 3, subtype 1) next to the video: `u32` id at 0x10,
`u32` length at 0x14, `u32` camera time in ms at 0x18, data from 0x1c. The data is one IMA-ADPCM block of 516 bytes
(`int16` LE predictor, `u8` step index, one reserved byte, then 512 bytes with two 4-bit codes each, low nibble first)
that decodes to 1025 samples at 8 kHz (about 128 ms); a block arrives every 120-140 ms. Every block is
self-contained. Measured on two cameras. The built-in stream source converts the blocks to PCMU, see
[streaming.md](streaming.md).
