"""TeleCopy CLI entrypoint and backward-compatible module exports."""

from __future__ import annotations

import atexit
import logging
from logging.handlers import RotatingFileHandler

from telegram.client import Telegram  # noqa: F401 (re-exported for compatibility)

from telecopy.config import (  # noqa: F401
    COPY_MAP_PATH,
    DB_PATH,
    DEFAULT_ALBUM_WAIT_SECONDS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_COPY_DELAY,
    DEFAULT_FILES_DIR,
    DEFAULT_MAX_FLOOD_WAIT,
    EXCLUDE_TYPES,
    FLOOD_WAIT_BUFFER,
    MAX_ADAPTIVE_DELAY,
    MAX_CONSECUTIVE_FAILURES,
    MAX_COPY_ATTEMPTS,
    MAX_FORWARD_BATCH,
    SAVE_EVERY,
    SESSION_CFG_PATH,
    TDLIB_TIMEOUT,
    VALID_PROXY_TYPES,
    env_bool as _env_bool,
    env_float as _env_float,
    env_int as _env_int,
    mask_secret as _mask_secret,
    pair_key as _pair_key,
    parse_media_album_id,
    secure_file,
    secure_file as _secure_file,
)
from telecopy.copier import TeleCopy  # noqa: F401
from telecopy.exceptions import (  # noqa: F401
    FatalCopyError,
    PermanentItemError,
    RateLimitAbortError,
    TransientCopyError,
)
from telecopy.rate_limiter import (  # noqa: F401
    is_fatal_chat_error as _is_fatal_chat_error,
    is_permanent_item_error as _is_permanent_item_error,
    parse_flood_wait as _parse_flood_wait,
)
from telecopy.storage import atomic_write_json as _atomic_write_json  # noqa: F401
from telecopy.ui import render_banner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)


def _configure_file_logging() -> None:
    """Attach a bounded rotating file log handler with restricted permissions."""
    log_path = "telecopy.log"
    handler = RotatingFileHandler(
        log_path,
        maxBytes=5_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    secure_file(log_path)


if __name__ == "__main__":
    _configure_file_logging()
    render_banner()
    tc = TeleCopy()
    atexit.register(tc.save_copy_map)
    try:
        tc.show_menu()
    except (KeyboardInterrupt, EOFError):
        tc.clean_exit()
