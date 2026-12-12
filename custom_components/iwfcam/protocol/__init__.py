"""Pure asyncio implementation of the iWFCam LAN protocol ("TEG").

This package has no Home Assistant dependency, so it can be tested and reused on
its own. It is a port of the protocol part of the Go project
https://github.com/J0EK3R/iwfcam-bridge (``internal/protocol``). No vendor
server is ever contacted.
"""

from .client import (
    ClientStats,
    IWFCamClient,
    LoggedControl,
    SdDownloadNoData,
    SdDownloadStalled,
    SdDownloadTooLarge,
    SdFormatNotVerified,
    SdListError,
    SettingNotAcknowledged,
)
from .control import ControlRecord
from .login import AuthError, LoginError, LoginTimeoutError, SessionsFullError
from .password import MAX_PASSWORD_LEN, PasswordTooLongError, validate_new_password
from .playback import PlaybackBusyError, PlaybackNoDataError
from .sdcard import (
    IrChange,
    IrSchedule,
    IrWindow,
    SdConfig,
    SdFile,
    SdMutation,
    SdNoCardError,
    SdValueError,
    is_guarded_command,
)
from .search import CameraInfo, CameraNotFoundError, async_search, resolve_host
from .settings import SettingCommand, build_setting_command, is_credential_command
from .status import (
    STATUS_READS,
    CameraStatus,
    build_status_request,
    is_blocked_command,
)

__all__ = [
    "MAX_PASSWORD_LEN",
    "AuthError",
    "CameraInfo",
    "CameraNotFoundError",
    "CameraStatus",
    "ClientStats",
    "ControlRecord",
    "IWFCamClient",
    "IrChange",
    "IrSchedule",
    "IrWindow",
    "LoggedControl",
    "LoginError",
    "LoginTimeoutError",
    "PasswordTooLongError",
    "PlaybackBusyError",
    "PlaybackNoDataError",
    "SessionsFullError",
    "STATUS_READS",
    "SdConfig",
    "SdFile",
    "SdDownloadNoData",
    "SdDownloadStalled",
    "SdDownloadTooLarge",
    "SdFormatNotVerified",
    "SdListError",
    "SdMutation",
    "SdNoCardError",
    "SdValueError",
    "SettingCommand",
    "SettingNotAcknowledged",
    "async_search",
    "build_setting_command",
    "build_status_request",
    "is_blocked_command",
    "is_credential_command",
    "is_guarded_command",
    "resolve_host",
    "validate_new_password",
]
