"""Constants of the iWFCam integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "iwfcam"

# Config entry data keys (CONF_HOST and CONF_PASSWORD come from homeassistant.const).
CONF_UID: Final = "uid"
CONF_MAC: Final = "mac"  # from the UDP 17900 device info, links the router device
CONF_STREAM_TOKEN: Final = "stream_token"  # secret path of the built-in RTSP source (128 bit)
CONF_FIRMWARE: Final = "firmware"
CONF_HW_VERSION: Final = "hw_version"  # hardware version from the device info record

# Option keys.
CONF_STREAM_SOURCE: Final = "stream_source"  # optional RTSP URL, e.g. go2rtc output
CONF_BUILTIN_STREAM: Final = "builtin_stream"  # offer the built-in source to HA's go2rtc (default on)
CONF_IDLE_TIMEOUT: Final = "idle_timeout"  # seconds a session stays open without demand
CONF_FIRMWARE_FILE: Final = "firmware_file"  # path of a local firmware image (source "file")
CONF_RECORDING_CACHE_MB: Final = "recording_cache_mb"  # quota of the downloaded recordings
CONF_FIRMWARE_UPLOAD: Final = "firmware_upload"  # options-flow field only: id of an uploaded image (never stored)

# Stream for an external go2rtc (a second RTSP listener per camera; off by default).
CONF_EXTERNAL_ENABLED: Final = "external_enabled"
CONF_EXTERNAL_LISTEN: Final = "external_listen"  # bind address (IP literal)
CONF_EXTERNAL_PORT: Final = "external_port"
CONF_EXTERNAL_ALLOWED: Final = "external_allowed"  # comma / space separated IPs and CIDR networks
CONF_EXTERNAL_AUTH: Final = "external_auth"  # digest | basic | none
CONF_EXTERNAL_USERNAME: Final = "external_username"
CONF_EXTERNAL_PASSWORD: Final = "external_password"  # generated, stored in plain text (Digest needs it)
CONF_EXTERNAL_SECRET_PATH: Final = "external_secret_path"  # use a random path token instead of /live
CONF_EXTERNAL_TOKEN: Final = "external_token"  # the generated path token
CONF_EXTERNAL_REGENERATE: Final = "external_regenerate"  # form only: new password and token

AUTH_DIGEST: Final = "digest"
AUTH_BASIC: Final = "basic"
AUTH_NONE: Final = "none"
AUTH_MODES: Final = (AUTH_DIGEST, AUTH_BASIC, AUTH_NONE)

DEFAULT_EXTERNAL_ENABLED: Final = False
DEFAULT_EXTERNAL_LISTEN: Final = "0.0.0.0"  # all interfaces: a go2rtc container cannot reach 127.0.0.1
DEFAULT_EXTERNAL_PORT: Final = 8560  # first suggestion; every camera needs its own port
DEFAULT_EXTERNAL_ALLOWED: Final = "127.0.0.1"
DEFAULT_EXTERNAL_AUTH: Final = AUTH_DIGEST
DEFAULT_EXTERNAL_USERNAME: Final = "iwfcam"
DEFAULT_EXTERNAL_SECRET_PATH: Final = True
OPEN_STREAM_PATH: Final = "live"  # path when the secret path is switched off
MIN_EXTERNAL_PORT: Final = 1024
MAX_EXTERNAL_PORT: Final = 65535
MIN_EXTERNAL_PASSWORD: Final = 12  # only for a password the user types in

DEFAULT_BUILTIN_STREAM: Final = True
DEFAULT_IDLE_TIMEOUT: Final = 30
MIN_IDLE_TIMEOUT: Final = 10
MAX_IDLE_TIMEOUT: Final = 600

# How often the camera is searched for (availability, current session port).
SCAN_INTERVAL: Final = timedelta(seconds=30)

# How often the status values (battery, sleep mode, Wi-Fi, versions) are read.
# Each poll uses a short session (a few seconds) unless one is open anyway.
STATUS_INTERVAL: Final = timedelta(seconds=60)

# How often the recordings list is read (a multi-packet transfer, so rarely) and how many of the
# newest recordings the sensor attributes carry (Home Assistant caps the size of attributes).
CONF_RECORDINGS_INTERVAL: Final = "recordings_interval"  # minutes between two reads of the recordings list
DEFAULT_RECORDINGS_INTERVAL: Final = 15
MIN_RECORDINGS_INTERVAL: Final = 1
MAX_RECORDINGS_INTERVAL: Final = 120
BROWSE_REFRESH_AFTER: Final = timedelta(seconds=30)  # opening the media browser refreshes a list older than this
RECORDINGS_ATTRIBUTE_LIMIT: Final = 20

# How long "Allow SD card format" stays on before it switches itself off again (seconds).
FORMAT_ARM_SECONDS: Final = 60

# Search timeout of the availability poll (seconds).
POLL_SEARCH_TIMEOUT: Final = 3.0

# Frame interval of the MJPEG stream served by Home Assistant (seconds).
# The tested camera delivers about 14 frames per second.
FRAME_INTERVAL: Final = 0.07

# Services.
SERVICE_SEND_RAW_COMMAND: Final = "send_raw_command"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_CLASS: Final = "command_class"
ATTR_SUB: Final = "sub_command"
ATTR_PAYLOAD: Final = "payload"
ATTR_WAIT: Final = "wait"

# Downloaded recordings (media source): cache folder below the HA config directory and its quota.
RECORDINGS_DIR: Final = "iwfcam_recordings"
DEFAULT_RECORDING_CACHE_MB: Final = 1024
MIN_RECORDING_CACHE_MB: Final = 100
MAX_RECORDING_CACHE_MB: Final = 20000
RECORDING_MIME: Final = "video/x-msvideo"  # the recordings are AVI (Motion-JPEG)
PLAYBACK_MIME: Final = "video/mp4"  # what the media browser plays: the AVI transcoded to H.264 / MP4
RECORDING_URL: Final = "/api/iwfcam/recording/{entry_id}/{name}"
PLAYBACK_URL: Final = "/api/iwfcam/playback/{entry_id}/{name}"  # live conversion of a recording the camera plays
PLAYBACK_STREAM_MIME: Final = "video/mp4"  # fragmented MP4 over one chunked response

# How a click on a recording in the media browser plays it: stream = the camera plays it and it is converted
# on the fly (starts in seconds, not seekable); download = fetch the whole file first, then convert (slow).
CONF_PLAYBACK_MODE: Final = "playback_mode"
PLAYBACK_MODE_STREAM: Final = "stream"
PLAYBACK_MODE_DOWNLOAD: Final = "download"
PLAYBACK_MODES: Final = (PLAYBACK_MODE_STREAM, PLAYBACK_MODE_DOWNLOAD)
DEFAULT_PLAYBACK_MODE: Final = PLAYBACK_MODE_STREAM

# SD card services.
SERVICE_LIST_RECORDINGS: Final = "list_recordings"
SERVICE_DOWNLOAD_RECORDING: Final = "download_recording"
ATTR_NAME: Final = "name"

# Firmware update / restore (see firmware.py).
UPDATE_URL: Final = "http://47.105.85.47:808"  # vendor update service (Host header = dotted IP)
FIRMWARE_POLL_INTERVAL: Final = timedelta(hours=6)  # how often the latest official version is looked up
FIRMWARE_DIR: Final = "iwfcam_firmware"  # folder below the HA config directory for the restore images
OTA_SERVE_SECONDS: Final = 120.0  # how long the image is offered until the camera has fetched it
OTA_GRACE_SECONDS: Final = 5.0  # extra time after the fetch so the transfer can finish
POST_FLASH_REFRESH_DELAY: Final = 120.0  # seconds after a flash until the versions are read again
SOURCE_OFFICIAL: Final = "official"  # latest official image from the vendor server
SOURCE_RESTORE: Final = "restore"  # the saved restore image (copy of the last official download)
SOURCE_FILE: Final = "file"  # local image configured in the options
FIRMWARE_SOURCES: Final = (SOURCE_OFFICIAL, SOURCE_RESTORE, SOURCE_FILE)
