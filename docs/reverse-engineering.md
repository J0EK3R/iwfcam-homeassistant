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
| Stream parameters (camera -> client) | 0 / 0x0b | 640x480, 20 fps, `MJPG`, audio 8000 Hz | bridge |
| Heartbeat | 2 / 0 | `u32 0`, `u16 counter`, `u16 0` | bridge |
| Time sync | 0x15 / 2 | eight u32: year, month, day, hour, minute, second, unix time, 0 | bridge |
| Logout | 3 / 1 | none; sent twice before every new login and when the app leaves the camera (same session port afterwards, so no reboot) | app capture |
| Set Wi-Fi (station mode) | 0xe / 3 | 130 bytes: SSID char[64], Wi-Fi password char[64], 2 more bytes; plain text | app capture |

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
