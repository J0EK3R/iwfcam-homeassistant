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

## Where things are (since 0.20.0)

**Information** is shown by normal entities on the camera device (since 0.21.0; earlier versions used a separate
"Firmware" device, which is removed automatically); **actions** (flash, download, local image) are in the options dialog: Settings -> Devices & services -> iWFCam ->
**Configure** (the gear) -> **Firmware**. There is no update entity and no flash button or arming switch any more.

| Entity | What it shows |
| --- | --- |
| Firmware version, Latest official firmware version, Firmware model, Firmware variant (sensors) | Installed and latest version are dotted (`1.5.12`); the latest one is unavailable while the update service is unreachable. The model is the full string (`1.5.12 A BH&C`); the variant is its middle token, shown as `stock` for `A` and unchanged otherwise (e.g. `B` or `C01`). No extra network requests. |
| Custom firmware (binary sensor) | On when the model string the camera reports has a middle token other than `A`, see below. |
| Saved firmware image (sensor) | The version of the latest official image kept on disk (e.g. `1.5.12`), with the attributes `path`, `size` and `sha256`. Unavailable while nothing is cached. See "Saved official image" below. |

The options menu **Firmware** shows the installed and latest version, the model and the saved image in its text and has three
entries: **Flash firmware**, **Download the official firmware** and **Local image (upload or path)**.

## Check the firmware

Home Assistant looks up the latest official version every 6 hours. The sensors show the installed and the latest version. When the update service cannot be reached the installed version stays visible and the latest version is
unavailable; this is no error.

## Saved official image (since 0.12.0)

Home Assistant always keeps the latest official image of each camera on disk, also when the camera is already up to
date, so there is an image to flash-test. On every firmware check (every 6 hours and at startup) the integration
looks up the latest official version; when it is not yet saved, the image is downloaded, verified like any other
image (header and body CRC32) and stored as `<config>/iwfcam_firmware/stock_<entry id>.bin` (mode 0600, written
atomically) next to a small `stock_<entry id>.json` that remembers the version. A saved version is not downloaded
again. **Download the official firmware** in the options dialog forces a fresh download now (it flashes nothing).

An up-to-date camera gets no offer from the update service (answer 204). The latest version is then found by asking
again as if the camera ran the old version `1.5.0` (the service rejects version 0); the model family is still derived
from the camera's model string.

The caching runs in the background, so it never delays the start of Home Assistant or of the camera entry. For an
up-to-date camera every check sends two queries (the normal one answered 204, then the lowered one), even when that
version is already saved; only the download is skipped.

If the update service cannot be reached or the download fails verification, nothing is written, the previous saved
image stays and the firmware check carries on normally (the download step reports the error). The saved image is only kept
and displayed. The `official` source ("Latest official firmware") flashes exactly this saved image, see below.
Removing the camera deletes the saved image.

## Flash the latest official firmware

Settings -> Devices & services -> iWFCam -> **Configure** -> **Firmware** -> **Flash firmware**:

1. Choose the source **Latest official firmware** (the other sources are `restore` and the local image file).
2. Read the warning, tick **I understand the risk, flash now** and submit. Without the tick nothing is sent, and every
   flash needs its own confirmation.

The flash then runs in the background: the form answers at once ("flash started"), the camera downloads the image and
restarts by itself, and progress and result are written to the Home Assistant log (a failure, for example an image with a
wrong checksum, shows up there as an error and nothing is sent to the camera). A second flash while one runs is refused.
It does not depend on a pending update and works when the camera is already up to date. The official source flashes
exactly the saved image reported by the **Saved firmware image** sensor. If nothing is saved yet, Home Assistant fetches it
from the update service first (and saves it); only when there is no saved image and the update service cannot be reached
does the flash fail (in the log); nothing is sent to the camera then.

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

In **Flash firmware** choose the source `restore`, tick the confirmation and submit.

If there is no restore image yet, the form says so and nothing is sent. Flash **Latest official firmware** at least once
**before** flashing a custom image; this also works when the camera already runs the latest version.

## Flash an image of your own

Upload the image in the UI: Settings -> Devices & services -> iWFCam -> Configure -> **Firmware** -> **Local image
(upload or path)** -> **Upload image**. The image is verified with the camera's own checks (an image with wrong checksums is rejected and
nothing is stored) and kept in `<config>/iwfcam_firmware/custom_<entry id>.bin`; uploading again replaces it, and
removing the camera entry deletes it.

Fallback: instead of uploading, enter the path of a file on the Home Assistant host in **Image file path (fallback)**.
The path must be inside one of Home Assistant's allowed directories (`/config/www`, `/media` or
`allowlist_external_dirs`) or inside the integration's own folder `<config>/iwfcam_firmware/` (where uploads are
kept, so `/config/iwfcam_firmware/custom_<entry id>.bin` works without further setup; `..` and symlinks leaving
that folder are refused). Do not put firmware in `/config/www`: that folder is served over HTTP. If both an upload and a path are given, the
upload is used and the path is ignored.

Then choose the source `file` (**Local image file**) in **Flash firmware**, tick the confirmation and submit. The
image is checked like an official one before anything is sent; an image with wrong checksums is refused.

## Custom firmware indicator

A stock camera reports a model string such as `1.5.12 A BH&C`: `<version> <middle token> <model>`. Patched images
change the middle token (for example `1.5.12 B BH&C`). The **Custom firmware** binary sensor is on whenever the middle
token is not `A`; no particular letter is treated as "ours". Its state is `unknown` when the
model string has no middle token. The sensor carries the model string as the attribute `model`.

## Limitation: camera firmware must support URL-OTA

Flashing or restoring an image works by sending the camera a download URL (the OTA trigger); the camera then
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
