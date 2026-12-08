# Firmware update and restore

The integration can show which firmware the camera runs, which is the **latest official** firmware, and flash an
official image, a saved stock image or an image of your own. The camera is told to download the image from Home
Assistant over the local network; Home Assistant itself fetches official images from the vendor's update service
(this is the only internet access of the integration, and only for this feature).

> **WARNING - unvalidated on real hardware, brick risk.**
> The flash command was reconstructed from static firmware analysis and has been exercised **only** against a
> simulator, never against a real camera. There is no A/B partition: a bad flash can only be recovered over the
> camera's hardware UART. The camera accepts any package whose RBL checksums are internally consistent, so it cannot
> tell a good image from a wrong one. **Flashing is entirely at your own risk.** Do it only with a camera you can
> afford to open, and supervise it.

## Entities

Per camera (Settings -> Devices & services -> iWFCam -> the camera). Since 0.10.0 all firmware entities live on their own
"Firmware" device (`<camera> Firmware`), linked under the camera device, so they no longer clutter its Configuration section:

| Entity | What it does |
| --- | --- |
| Firmware (update) | Installed version (read from the camera) next to the latest official version, with the release note when the update service sends one. **Install** flashes the latest official image; Home Assistant shows it only while a newer official version is offered. |
| Custom firmware (binary sensor, diagnostic) | On when the model string the camera reports has a middle token other than `A`, see below. |
| Firmware version, Latest official firmware version, Firmware model, Firmware variant (sensors, diagnostic) | Always-visible readouts (the update entity hides its versions when up to date). Installed and latest version are dotted (`1.5.12`); the latest one is unavailable while the update service is unreachable. The model is the full string (`1.5.12 A BH&C`); the variant is its middle token, shown as `stock` for `A` and unchanged otherwise (single or multi character, e.g. `B` or `C01`). No extra network requests. |
| Firmware source (select, config) | Which source the **Flash firmware** button uses: `official`, `restore` or `file`. |
| Flash firmware (button, config) | Flashes the selected source. |
| Saved firmware image (sensor, diagnostic) | The version of the latest official image kept on disk (e.g. `1.5.12`), with the attributes `path`, `size` and `sha256`. Unavailable while nothing is cached. See "Saved official image" below. |
| Download firmware (button, config) | Fetches the latest official image now and (re)stores it, even when that version is already saved. Flashes nothing. |
| Allow firmware flashing (switch, config) | The confirmation. Off by default; **Install** and **Flash firmware** are refused until it is on, and it switches itself off after every flash attempt (successful or not). |

## Check the firmware

The Firmware entity looks up the latest official version every 6 hours. It shows `installed_version`, `latest_version` and the
release note. When the update service cannot be reached the installed version stays visible and the latest version is
`unknown`; this is no error.

## Saved official image (since 0.12.0)

Home Assistant always keeps the latest official image of each camera on disk, also when the camera is already up to
date, so there is an image to flash-test. On every firmware check (every 6 hours and at startup) the integration
looks up the latest official version; when it is not yet saved, the image is downloaded, verified like any other
image (header and body CRC32) and stored as `<config>/iwfcam_firmware/stock_<entry id>.bin` (mode 0600, written
atomically) next to a small `stock_<entry id>.json` that remembers the version. A saved version is not downloaded
again. The **Download firmware** button forces a fresh download now.

An up-to-date camera gets no offer from the update service (answer 204). The latest version is then found by asking
again as if the camera ran the old version `1.5.0` (the service rejects version 0); the model family is still derived
from the camera's model string.

The caching runs in the background, so it never delays the start of Home Assistant or of the camera entry. For an
up-to-date camera every check sends two queries (the normal one answered 204, then the lowered one), even when that
version is already saved; only the download is skipped.

If the update service cannot be reached or the download fails verification, nothing is written, the previous saved
image stays and the firmware check carries on normally (the button reports the error). The saved image is only kept
and displayed. The `official` source ("Latest official firmware") flashes exactly this saved image, see below.
Removing the camera deletes the saved image.

## Update to the latest official firmware

1. Switch on **Allow firmware flashing** (this is the confirmation that you accept the warning above).
2. Press **Install** on the Firmware entity. The Update card offers it only when a newer official version is
   available. To (re)flash the latest official image at any time, including when the camera is already up to date,
   select **Latest official firmware** in **Firmware source** and press **Flash firmware**.

Since 0.13.0 the **Flash firmware** route is a one-click action that needs no path and does not depend on a pending
update. It flashes exactly the saved image reported by the **Saved firmware image**
sensor. If nothing is saved yet, Home Assistant fetches it from the update service first (and saves it). Only
when there is no saved image and the update service cannot be reached does the step fail with a message; nothing is
sent to the camera then.

Home Assistant uses the saved image, checks it with the camera's own download-time checks (header CRC, length, body
CRC), keeps a copy as the **restore image**, serves it on the local network and sends the camera the trigger with
the download address. The step waits until the camera has fetched the image (at most two minutes). Whether the
camera accepts and applies it is not reported back; it reboots by itself. The versions are read again about two
minutes later.

Home Assistant must be reachable from the camera on the local network (the image is served on a temporary port that
is closed again afterwards). Note: this LAN HTTP image server is unauthenticated for the short transfer window; the image
is RBL-verified and not secret, so this is informational.

## Restore the stock firmware

The restore image is the latest verified official image Home Assistant ever downloaded for this camera (each newer
download replaces it). It is kept in `<config>/iwfcam_firmware/` and removed when the camera is removed. Never put
firmware into a repository or share it: it belongs to the vendor.

1. Select `restore` in **Firmware source**.
2. Switch on **Allow firmware flashing**, press **Flash firmware**.

If there is no restore image yet, the button fails with a message. Flash **Latest official firmware** at least once
**before** flashing a custom image; this also works when the camera already runs the latest version.

## Flash an image of your own

Upload the image in the UI: Settings -> Devices & services -> iWFCam -> Configure -> **Firmware: local image** ->
**Upload image**. The image is verified with the camera's own checks (an image with wrong checksums is rejected and
nothing is stored) and kept in `<config>/iwfcam_firmware/custom_<entry id>.bin`; uploading again replaces it, and
removing the camera entry deletes it.

Fallback: instead of uploading, enter the path of a file on the Home Assistant host in **Image file path (fallback)**.
The path must be inside one of Home Assistant's allowed directories (`/config/www`, `/media` or
`allowlist_external_dirs`) or inside the integration's own folder `<config>/iwfcam_firmware/` (where uploads are
kept, so `/config/iwfcam_firmware/custom_<entry id>.bin` works without further setup; `..` and symlinks leaving
that folder are refused). Do not put firmware in `/config/www`: that folder is served over HTTP. If both an upload and a path are given, the
upload is used and the path is ignored.

Then select `file` in **Firmware source**, switch on **Allow firmware flashing** and press **Flash firmware**. The
image is checked like an official one before anything is sent; an image with wrong checksums is refused.

## Custom firmware indicator

A stock camera reports a model string such as `1.5.12 A BH&C`: `<version> <middle token> <model>`. Patched images
change the middle token (for example `1.5.12 B BH&C`). The **Custom firmware** binary sensor is on whenever the middle
token is not `A`; no particular letter is treated as "ours". Its state is `unknown` when the
model string has no middle token. The sensor and the Firmware entity both carry the model string as the attribute
`model`.

## Limitation: camera firmware must support URL-OTA

Installing or restoring an image works by sending the camera a download URL (the OTA trigger); the camera then
fetches the image itself. This only works with camera firmware that implements URL-based OTA. Some builds merely
acknowledge the command and never download anything; Home Assistant then reports that the image was not fetched in
time. For such cameras use the SD-card method instead (details to follow separately).

## Limitation: latest official only

The vendor update service answers with the **single latest** upgrade for the version it is asked about. It has no
list of releases, so Home Assistant can show and install "the latest official firmware", not pick an older
version. To get back to a stock image after flashing something else, use the restore image saved earlier.

## Related

The same functions exist in the command line tool [iwfcam-bridge](https://github.com/J0EK3R/iwfcam-bridge) (`fw check`,
`fw update`, `fw restore`); the integration ports that code and does not need the bridge.

The raw command service refuses the flash command: flashing is only possible through the entities above, behind the
confirmation switch.
