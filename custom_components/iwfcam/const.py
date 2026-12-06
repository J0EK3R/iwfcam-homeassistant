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
DEFAULT_EXTERNAL_LISTEN: Final = "127.0.0.1"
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
