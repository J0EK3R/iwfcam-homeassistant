# SD card and night-vision schedule

The integration reads the SD card of the camera (capacity, free space, recording state, the list of recordings),
changes the recording settings, formats the card on explicit request and reads and sets the weekly night-vision
(IR LED) schedule. It talks to the camera over the normal LAN session; nothing leaves the local network.

## What is verified and what is not

| Function | Status |
| --- | --- |
| Capacity, free space, recording state, record settings (read) | Observed on real cameras, with and without card. |
| Recordings list | Observed on a real camera. |
| Format | Observed on a real camera (the card reported all space free after about 2 s). **Destructive.** |
| Night-vision schedule (read) | Observed on real cameras. |
| **Change** record mode, audio, loop, clip length | **Derived from static analysis, not verified on hardware.** |
| **Change** the night-vision schedule (switch and the two time entities) | **Derived from static analysis, not verified on hardware.** |

The two unverified writes are enabled by default. They are always a read-modify-write: the current record is read
from the camera, only the addressed fields are replaced, every other byte is sent back unchanged, and the result is
read back. If the camera acknowledges but reports other values the action fails with "did not report the new
state" instead of showing a value that is not true. The matching entities carry the attribute `verification:
unverified` (translated), and the service description says the same.

## Entities

| Entity | Notes |
| --- | --- |
| `sensor` SD card capacity / free space | In **MiB** (the camera's "MB" is binary: a 32 GB card reports 30434). Unavailable without a card. |
| `sensor` SD card used | Percent, derived from capacity and free space. |
| `sensor` Recording resolution | Read-only text such as `640x480`; the camera ignores resolution requests. |
| `sensor` Recordings | State = number of recordings; attributes: the newest 20 (`name`, `start`, `end`, `duration_s`, `size_bytes`), `total_size_bytes`, `newest_start`, `oldest_start`, `truncated`. Refreshed every 15 minutes and by the refresh button. |
| `switch` Night vision schedule | On = schedule active (mode 2), off = mode 0. Turning it off keeps the window; turning it on uses the window the camera holds, or writes 19:15-05:15 if there is none. **Unverified write.** |
| `time` Night vision schedule start / end | ON and OFF time of the daily window, decoded from the camera's 96 slot mask. Setting one recomputes the mask from both times and writes it, keeping the mode. Times are rounded to the 15 minute grid; equal times are refused. If the camera holds no single window the entity shows the last time it saw, or unknown. **Unverified write.** |
| `binary_sensor` SD card | On when the camera reports a capacity. |
| `binary_sensor` Recording | On while a recording is in progress. |
| `select` Recording mode | `Off` (does not record), `On motion` (records on motion or alarm), `On schedule` (records only inside the recording schedule window; a window around the clock is continuous recording). The attribute `help` explains the current mode (translated). **Unverified write.** |
| `time` Recording schedule start / end | The window of the recording schedule, the same on all 7 days, on a 15 minute grid. The camera stores a mask per weekday; these entities show a window when all 7 days are the same single window, **00:00 to 00:00 means the whole day (continuous recording, the camera's default)**. Setting one time rewrites the schedule of all 7 days from both times; only the schedule block of the record is changed, every other field is echoed, and the read-back must agree. The mode is not changed: set `On schedule` for the window to take effect. If the days differ (set in the camera app) the entities show the last time seen, or unknown. **Unverified write (derived from static analysis, not verified on hardware).** |
| `button` Reboot camera | Restarts the camera (control class 0x50, sent twice). Its session port changes, so entities are unavailable for a short time until the integration finds it again; no confirmation is needed. The raw command service refuses class 0x50. |
| `switch` Record audio, Overwrite oldest recordings | **Unverified writes.** |
| `number` Recording clip length | 1..30 minutes. **Unverified write.** |
| `switch` Allow SD card format | Arms the format for 60 seconds, then switches itself off. Off after every restart. |
| `button` Format SD card | **ERASES the card.** Refused unless armed, not busy and a card is present. |
| `button` Refresh recordings | Reads the list now. |

A camera that has no card reports `0 / 0`: the capacity sensors become unavailable (not 0), `SD card` is off and
`Recordings` is 0. A camera that does not answer the SD record at all keeps these entities unavailable; the rest of
the status poll is not delayed by it.

## Recordings list and format result

A long list is ONE control datagram that the camera splits into reliable frames of at most 1032 payload bytes (a list of 67
recordings is 8 frames, only 9 entries fit into the first one). Each frame has the session id of the connection (not a fixed channel), the message
id and the fragment index in the pktid, its own length, the fragment count and the total length. The integration
acknowledges every frame and collects the fragments of the own session. The camera repeats the whole set (with a new message
id) until it is acknowledged, and a few fragments are lost in every repetition (425 recordings are 46 fragments), so the
fragments are merged by index across the repetitions of the same list; the list is taken when all fragments are there
and add up to the total. The read may take up to 120 s (a card with ~440 recordings needed about a minute) and gives
up earlier when no new fragment arrives for 10 s; it runs in the background, so it does not delay the setup, so the `Recordings` count equals the announced count. If the datagram stays incomplete until the time limit, the read fails (the sensor becomes unavailable)
instead of showing a short list.

A list that only gets the camera's empty acknowledgement is an empty list when the card shows no used space. On a card
with used space the missing list is an error: the `Recordings` sensor becomes unavailable instead of showing 0 (a clip
that is being written already counts as used space).

After a format the integration checks that the card reports all space free (free space equals capacity). On a card that
was already empty this holds at once, so it shows the card state, not that data was erased.

## Recordings in the media browser

Open **Media** in Home Assistant and choose **iWFCam**: camera, then day, then recording (newest first, times are the
camera's local clock). Playing a recording downloads it from the card into a cache on the Home Assistant host
(`<config>/iwfcam_recordings/<camera>/`) and plays it as MP4 (see "Playback" below) with `Range` support; the next play uses the cached files. The download is read-only towards the card: the camera sends one chunk of about 900 bytes per request, so the
integration asks chunk by chunk until the end of the file. The `Size` in the recordings list is in KiB (1024 bytes, so
`50878` is about 52 MB; the sensor attributes `size_bytes` / `total_size_bytes` and the media titles show it multiplied) and
only approximate: NOT the exact length of the file (stopping there would end a clip after about a second). The real length comes from the header of the first
chunk (RIFF size at offset 4, plus 8); if that value is implausible (0, huge, or a clip still being recorded) the
integration reads until the camera answers a chunk with length 0 (end of file). A hard cap of 200 MB and a timeout of
30 minutes stop a camera that never ends. It then checks the AVI header and only then moves the file into place. A failed or interrupted
download leaves nothing behind; one download runs at a time (a request for ANOTHER recording meanwhile is refused with a message and can be repeated when
the first is done), concurrent requests for the same file join the running download, and a
format in progress refuses it (and a running download refuses a format).

**Fresh recordings.** The list is read every 15 minutes by default (option **Recordings list interval**, 1 to 120 minutes) and
when the refresh button is pressed. Opening the media browser (the root or a camera) also reads it in the background when
the last read is older than 30 seconds, so new clips show up on the next open without flooding the camera.

**Link from a dashboard.** The device page has no link to the media browser (the camera has no web interface). To open the
recordings from a dashboard, add a Markdown card with:

```markdown
[iWFCam Aufnahmen](/media-browser)
```

Clicking a recording waits at most 10 minutes for the download and the conversion; then Home Assistant shows an error
("still being prepared") instead of an endless spinner. The work goes on in the background, so clicking the same recording
again a little later joins it. Nothing incomplete is ever played: a failed or too large download is reported as an error.

The cache size is the option **Recording cache size** (default 1024 MB, 100 to 20000): when it is full the least recently
used recordings are deleted; a recording larger than the whole cache is refused. A cached recording counts only when it is complete (file size = RIFF size in its header + 8). Incomplete files (from
0.21.0 / 0.21.1, which stopped early) and the MP4s made from them are deleted at setup or when they are asked for, and the
recording is fetched again. Removing the camera from Home Assistant
deletes its cached recordings.

**Instant playback (since 0.22.0).** In the default mode (option **Playback mode** = `stream`) a click on a recording does
not download it: the camera plays it (control class 0x0f / sub 3, the stream of Motion-JPEG pictures the vendor app also
uses), the integration pipes the pictures into ffmpeg (the binary of Home Assistant's ffmpeg integration; H.264,
`ultrafast`, 15 fps) and serves a fragmented MP4 in one chunked response at `/api/iwfcam/playback/<entry>/<name>`
(Home Assistant login or a signed path). The picture starts within a few seconds and runs in real time. Limits:

- One playback per camera; a new click takes over (the old one is stopped). A download, a format and a recordings list read
  exclude it (a message says so); the list keeps its old content meanwhile.
- A live stream of the same camera is switched off while a recording plays (the camera does one on a session).
- The stream cannot be sought (no `Range`); a recording whose MP4 is already in the cache plays from there instead (seekable).
- Needs ffmpeg; without it, with a camera that does not deliver a playback stream, or with **Playback mode** = `download`
  the download-and-convert path below is used. The `iwfcam.download_recording` service always downloads.
- Closing the player stops ffmpeg and tells the camera to stop (twice); Home Assistant stopping or the entry being unloaded
  does the same. Safari / iOS and Cast may not accept a progressive MP4 without ranges (HLS is not implemented yet).

Hardware checklist (to be confirmed on a real camera): time to the first picture; a full 3 minute clip plays steadily;
closing the tab mid-play stops the camera (a second play works at once); playing while the live camera is open; playing while the
vendor app is connected; ffmpeg flags (`playback_ffmpeg_args`) on the real picture sizes; CPU load on a weak host.

**Download and convert (since 0.21.0).** The recordings are Motion-JPEG in an AVI container, which browsers and most players cannot
play. When you play a recording the integration therefore transcodes the AVI **once** to H.264 / MP4 with ffmpeg
(`libx264`, `yuv420p`, `+faststart`, the first audio track if there is one) and serves the MP4 as `video/mp4` with `Range`
support. The ffmpeg binary is the one configured for Home Assistant's ffmpeg integration. The MP4 is kept in the cache
next to the AVI (it counts against the cache size and is reused, so a recording is transcoded only once; a transcode runs
at most one at a time and uses CPU). **Without ffmpeg on the host, or if a transcode fails, the AVI itself is delivered**
and the log says "Playback needs ffmpeg; AVI/MJPEG is not playable in a browser" (no crash, but the player will not show
a picture). The `iwfcam.download_recording` service and the URL of the AVI still give the original file.

**Limits.** Throughput is limited by the one-chunk-per-request transfer, and a long recording takes a while to download
and transcode before it starts. There are **no thumbnails**: the camera firmware tested does not implement the thumbnail
request. Streaming a recording straight from the card is not part of the Home Assistant integration (the bridge can do it
with `sdcard play`).

## Services

- `iwfcam.download_recording` (`config_entry_id`, `name`): downloads a recording into the cache and returns `name`,
  `size_bytes`, `cached`, `path` and `url`.
- `iwfcam.list_recordings` (`config_entry_id`): reads the list and returns **all** recordings (`count`,
  `total_size_bytes`, `recordings`: name, start, end, duration_s, size_bytes, newest first).

There is deliberately no format service: service data would bypass the visible confirmation. The generic
`iwfcam.send_raw_command` service refuses every class 0x0f sub command except the reads 0 and 2 (an allow-list) and class 0x13 sub 2, so the
dedicated entities are the only way to change the card or the schedule.

## Format safety

1. Switch on `Allow SD card format`. It switches itself off after 60 seconds.
2. Press `Format SD card` within that time. The press is refused if the switch is off, another format is running, or no
   card is present.
3. The switch is turned off after every attempt, whether it worked or not, so each format needs its own confirmation.

After a format the integration waits until the camera reports all space free (up to 15 seconds) and then refreshes the
status and the list. A warning is written to the log ("SD card format requested"); no file names or identifiers are
logged.

## Time stamps

Start and end of a recording are the camera's **local wall clock** as seconds since 1970, with no time zone. They are
shown as naive local ISO strings (`2026-12-09T08:20:14`) and never converted. If the camera clock is wrong, the times
are wrong; use the `Sync time` button.

## Protocol

The record layouts are described in [docs/sdcard.md of iwfcam-bridge](https://github.com/J0EK3R/iwfcam-bridge/blob/main/docs/sdcard.md);
the bridge command line (`sdcard` and `ir`) can be used to try the writes outside Home Assistant.
