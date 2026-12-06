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
  another host or in another container cannot reach `127.0.0.1` of Home Assistant: use the *Stream source* option
  with the bridge there.

## Options

* **Built-in stream for Home Assistant** (default on): offer the source to go2rtc.
* **Stream source**: if set, it always overrides the built-in source (for example the H.264 stream of the bridge,
  an external go2rtc or Frigate).

## Security

* The server listens on `127.0.0.1` only and closes connections from other addresses. No HTTP endpoint is added
  to Home Assistant: nothing new is reachable through its port or through remote access.
* Every camera has its own random 128 bit path token, created on first use and kept in the config entry. A request
  with another path gets `404`. The token is never written to the log and is redacted in the diagnostics.
* Requests are size and time limited (8 KiB, 5 s), at most 4 clients per camera and 16 in total, writes have a
  2 s timeout so a stalled client is dropped. The server only streams out; nothing a client sends reaches the camera.
* The camera password is not part of any URL.

## Details and limits

* Video: RFC 2435 RTP/JPEG with quantisation tables in the first packet of every frame. JPEGs RTP/JPEG cannot carry
  (progressive, not 8 bit, size not a multiple of 8) are dropped with a rate limited warning.
* Audio: one 516 byte ADPCM block becomes 1025 samples, sent as 20 ms packets. The camera sends audio whenever the
  live request asks for it; the room may simply be quiet.
* Time stamps are monotonic across camera sessions: when the session was lost, the stream continues after a short
  gap and go2rtc does not have to reconnect.
* Only RTSP over TCP (interleaved) is offered; UDP transport requests are answered with `461` and clients retry
  with TCP.
