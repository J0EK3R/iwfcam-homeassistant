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
| `select` Recording mode | `off`, `event`, `schedule`. **Unverified write.** |
| `switch` Record audio, Overwrite oldest recordings | **Unverified writes.** |
| `number` Recording clip length | 1..30 minutes. **Unverified write.** |
| `switch` Allow SD card format | Arms the format for 60 seconds, then switches itself off. Off after every restart. |
| `button` Format SD card | **ERASES the card.** Refused unless armed, not busy and a card is present. |
| `button` Refresh recordings | Reads the list now. |

A camera that has no card reports `0 / 0`: the capacity sensors become unavailable (not 0), `SD card` is off and
`Recordings` is 0. A camera that does not answer the SD record at all keeps these entities unavailable; the rest of
the status poll is not delayed by it.

## Recordings list and format result

A long list arrives in several packs. The integration keeps collecting until every entry announced in the list header
is there (packs are merged by recording name), so the `Recordings` count equals the announced count. If the camera
delivers only part of the list within the time limit, the read fails (the sensor becomes unavailable) instead of
showing a short list.

A list that only gets the camera's empty acknowledgement is an empty list when the card shows no used space. On a card
with used space the missing list is an error: the `Recordings` sensor becomes unavailable instead of showing 0 (a clip
that is being written already counts as used space).

After a format the integration checks that the card reports all space free (free space equals capacity). On a card that
was already empty this holds at once, so it shows the card state, not that data was erased.

## Services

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
