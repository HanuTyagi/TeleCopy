"""TeleCopy package — copy/forward Telegram messages between chats via TDLib."""

from telecopy.config import COPY_MAP_PATH, DB_PATH, DEFAULT_FILES_DIR, SESSION_CFG_PATH
from telecopy.copier import TeleCopy
from telecopy.exceptions import (
    FatalCopyError,
    PermanentItemError,
    RateLimitAbortError,
    TransientCopyError,
)

__all__ = [
    "COPY_MAP_PATH",
    "DB_PATH",
    "DEFAULT_FILES_DIR",
    "FatalCopyError",
    "PermanentItemError",
    "RateLimitAbortError",
    "SESSION_CFG_PATH",
    "TeleCopy",
    "TransientCopyError",
]
