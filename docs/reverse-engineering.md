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
