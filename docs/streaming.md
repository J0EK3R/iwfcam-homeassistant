# Built-in stream source (WebRTC with sound, no bridge needed)

Since 0.5.0 the integration can feed Home Assistant's own go2rtc directly. The camera dialog and dashboard cards then
show the live picture over WebRTC **with sound**, without the separate
[iwfcam-bridge](https://github.com/J0EK3R/iwfcam-bridge). The bridge stays a separate project and is still the right
tool for other consumers (Frigate, an external go2rtc, other hosts).

## How it works

```
camera --UDP--> integration (one session per camera)
                    |  MJPEG frames + ADPCM audio
                    v
          RTSP server 127.0.0.1:<random port>/<token>
             RTP/JPEG (payload type 26) + PCMU (payload type 0)
                    |  TCP, loopback only
                    v
          go2rtc (Home Assistant)  --ffmpeg-->  H.264 + Opus  --WebRTC-->  browser
```

* The camera only delivers MJPEG and IMA-ADPCM audio. The integration converts the audio to PCMU (G.711 mu-law,
  8 kHz) and puts both into a small RTSP server. The JPEG data itself is not re-encoded.
* The entity reports `ffmpeg:rtsp://127.0.0.1:<port>/<token>#video=h264#audio=opus` as its stream source. go2rtc
  starts its `ffmpeg` to transcode MJPEG to H.264, because browsers cannot play MJPEG over WebRTC.
* The camera session is opened when go2rtc starts playing and shared with pictures, status polling and the controls:
  there is always at most **one session per camera**. After the last viewer left, the session is closed after the idle
  timeout (default 30 s).
* Nothing runs while nobody watches. Several cameras can be watched in parallel (one transcode per watched camera).

## Requirements

* Home Assistant's go2rtc must be loaded (it is part of the default configuration). Without go2rtc the integration
  reports no stream source and the camera behaves as before (pictures and MJPEG only).
* An `ffmpeg` binary that go2rtc can find. Home Assistant OS and the container image contain it. The software
  H.264 encode of a 640x480 stream costs some CPU, but only while somebody watches.
* go2rtc must run on the same machine as Home Assistant (the managed go2rtc of Home Assistant does). A go2rtc on
  another host or in another container cannot reach `127.0.0.1` of Home Assistant: use the *Stream for an external
  go2rtc* option (below, since 0.6.0) or the *Stream source* option with the bridge there.

## Options

In the options menu choose "Stream and session" for these settings.

* **Built-in stream for Home Assistant** (default on): offer the source to go2rtc.
* **Stream source**: if set, it always overrides the built-in source (for example the H.264 stream of the bridge,
  an external go2rtc or Frigate).

## Security (built-in stream)

* The server listens on `127.0.0.1` only and closes connections from other addresses. No HTTP endpoint is added
  to Home Assistant: nothing new is reachable through its port or through remote access.
* Every camera has its own random 128 bit path token, created on first use and kept in the config entry. A request
  with another path gets `404`. The token is never written to the log and is redacted in the diagnostics.
* Requests are size and time limited (8 KiB, 5 s), at most 4 clients per camera and 16 in total, writes have a
  2 s timeout so a stalled client is dropped. The server only streams out; nothing a client sends reaches the camera.
* The camera password is not part of any URL.

## External go2rtc (since 0.6.0)

A go2rtc outside Home Assistant (the go2rtc app with host network, go2rtc on another VM, Frigate) can use the camera as
a source **through the integration**. The integration stays the only client of the camera: the external stream is a
second RTSP listener on a fixed port that serves the same session as everything else, so there is still at most one
camera session. Replaces running the bridge next to the integration.

The listener is **off by default**. Switch it on in the options of the camera (*Stream for an external go2rtc*):

| Option | Meaning |
| --- | --- |
| Listen address | `0.0.0.0` (default for new cameras): all network cards, so a go2rtc app in its own container reaches it. This makes the stream reachable in your local network; it stays protected by the login (Digest) and the secret path, and only the allowed client addresses may connect. `127.0.0.1`: same host only (go2rtc app with host network), or the address of one network card. Existing cameras keep their saved value. IP literals only. |
| Port | Fixed TCP port, 1024-65535, default 8560. **Every camera needs its own port**; the form suggests the next free one and rejects a port another camera uses. |
| Allowed client addresses | IPs or CIDR networks separated by comma or space (default `127.0.0.1`). Everybody else is disconnected before a single byte is read. |
| Login | *Digest* (default), *Basic* or *None*. *None* is only accepted for a loopback listener, or when every allowed network is /24 (IPv6 /64) or narrower. |
| User name / password | User `iwfcam`; the password is generated (24 characters). Type your own (at least 12 characters) to replace it. |
| Secret path | On (default): the path is a random 128 bit token. Off: the path is `/live`. |
| Generate new password and path | Replaces both; update the source line in go2rtc afterwards. |

After saving, a dialog shows the ready-to-paste source line (also at the top of the options form while the stream is on),
for example:

```
rtsp://iwfcam:<password>@192.0.2.20:8560/<token>
```

The line is shown only there. It is never written to the log, the diagnostics or a repair notice (the diagnostics list
the settings without password and path). The password is stored in the config entry in plain text, because Digest needs
it on the server side.

The stream is the same MJPEG + PCMU stream as the built-in one, so a consumer that needs H.264 and Opus (browsers, Home
Assistant cards) lets go2rtc transcode it:

```yaml
# go2rtc.yaml
streams:
  cam1:
    - ffmpeg:rtsp://iwfcam:<password>@192.0.2.20:8560/<token>#video=h264#audio=opus
```

Which setup fits:

* **go2rtc app on the same host as Home Assistant** (host network): listen `127.0.0.1`, allow `127.0.0.1`, Digest.
  Nothing is reachable from the network.
* **go2rtc on another VM**: listen on the LAN address of the Home Assistant host (or `0.0.0.0`), allow exactly the
  address of that VM, open the port for it in the firewall (one rule per camera).
* **Frigate**: the same, with the line under `go2rtc: streams:` (or as a camera input). Frigate keeps its RTSP
  connection open all the time, so the camera session stays open permanently while Frigate runs. The camera has a limited
  number of session slots; prefer on-demand consumers where possible.

Security notes:

* RTSP is **not encrypted**. Digest keeps the password off the wire but does not hide the stream or the path. Use the
  listener only in a trusted network or VLAN and restrict it to the consumer's address.
* Every request except `OPTIONS` needs the login, also for unknown paths (a client without credentials cannot find out
  which path exists). Five wrong logins within a minute ban that address for a minute; a wrong login is answered after
  one second.
* Connections from addresses that are not allowed are closed immediately and logged at most once per address and five
  minutes (address only). At most 4 clients per camera and 8 per listener; requests are size and time limited as for the
  built-in stream, and nothing a client sends reaches the camera.
* If the port cannot be opened (already in use, address not on this host) the camera still loads, the built-in stream
  keeps working and a repair issue names the address and port.
* Changing any of these options reloads the camera entry.

## Details and limits

* Video: RFC 2435 RTP/JPEG with quantisation tables in the first packet of every frame. JPEGs RTP/JPEG cannot carry
  (progressive, not 8 bit, size not a multiple of 8) are dropped with a rate limited warning.
* Audio: one 516 byte ADPCM block becomes 1025 samples, sent as 20 ms packets. The camera sends audio whenever the
  live request asks for it; the room may simply be quiet.
* Time stamps are monotonic across camera sessions: when the session was lost, the stream continues after a short
  gap and go2rtc does not have to reconnect.
* Only RTSP over TCP (interleaved) is offered; UDP transport requests are answered with `461` and clients retry
  with TCP.
