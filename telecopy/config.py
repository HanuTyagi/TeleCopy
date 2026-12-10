"""Configuration constants, environment parsing, and proxy helpers for TeleCopy."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
import os
import string
from pathlib import Path
from urllib.parse import unquote, urlparse

log = logging.getLogger("telecopy")

# ── Service-message types that should not be forwarded ────────────────────────
EXCLUDE_TYPES = frozenset({
    "messageChatChangePhoto",
    "messageChatChangeTitle",
    "messageBasicGroupChatCreate",
    "messageChatDeleteMember",
    "messageChatAddMembers",
    "messagePinMessage",
    "messageChatSetTheme",
    "messageChatSetMessageAutoDeleteTime",
    "messageSupergroupChatCreate",
    "messageChatJoinByLink",
    "messageChatJoinByRequest",
    "messageChatUpgradeTo",
    "messageChatUpgradeFrom",
    "messageChatBoost",
    "messageVideoChatStarted",
    "messageVideoChatEnded",
    "messageVideoChatScheduled",
    "messageProximityAlertTriggered",
    "messageScreenshotTaken",
    "messageCustomServiceAction",
    "messageForumTopicCreated",
    "messageForumTopicEdited",
    "messageForumTopicIsClosedToggled",
    "messageForumTopicIsHiddenToggled",
    "messageContactRegistered",
})

VALID_PROXY_TYPES = frozenset({
    "proxyTypeMtproto",
    "proxyTypeHttp",
    "proxyTypeSocks5",
})

DB_PATH = "data/telecopy.db"
COPY_MAP_PATH = "data/copy_map.json"  # legacy JSON path migrated automatically to SQLite
SESSION_CFG_PATH = "data/last_session_config.json"
DEFAULT_FILES_DIR = "data/tdlib_files"
SAVE_EVERY = 50                   # flush pending copy records after every N new copies
MAX_COPY_ATTEMPTS = 5             # max forwarding attempts for transient errors
MAX_CONSECUTIVE_FAILURES = 3      # abort copy run after N consecutive failed batches
FLOOD_WAIT_BUFFER = 1             # extra seconds added to server retry_after
DEFAULT_MAX_FLOOD_WAIT = 0        # 0 = wait full server-requested duration
DEFAULT_COPY_DELAY = 1.0          # base seconds between forwarded batches
MAX_ADAPTIVE_DELAY = 15.0         # upper bound for adaptive pacing after FloodWaits
DEFAULT_BATCH_SIZE = 10           # non-album messages per forwardMessages call
MAX_FORWARD_BATCH = 100           # TDLib forwardMessages hard limit
TDLIB_TIMEOUT = 30.0              # seconds to wait for a single TDLib RPC response
DEFAULT_ALBUM_WAIT_SECONDS = 1.5  # live-mode buffer window for media albums


def secure_file(path: str | Path) -> None:
    """Restrict permissions on secret-bearing files on POSIX systems."""
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def env_bool(name: str, default: bool = True) -> bool:
    """Parse a boolean environment variable, returning *default* when unset/blank."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("true", "1", "yes", "on"):
        return True
    if val in ("false", "0", "no", "off"):
        return False
    log.warning("Invalid boolean for %s=%r; using default %s.", name, raw, default)
    return default


def env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    """Parse an integer environment variable with bounds checking."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        log.warning("Invalid integer for %s=%r; using default %d.", name, raw, default)
        return default
    if val < minimum or (maximum is not None and val > maximum):
        log.warning(
            "%s=%d out of range [%d..%s]; using default %d.",
            name,
            val,
            minimum,
            maximum if maximum is not None else "∞",
            default,
        )
        return default
    return val


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    """Parse a finite float environment variable with lower-bound validation."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        log.warning("Invalid float for %s=%r; using default %s.", name, raw, default)
        return default
    if not math.isfinite(val) or val < minimum:
        log.warning(
            "%s=%s must be a finite number >= %s; using default %s.",
            name,
            raw,
            minimum,
            default,
        )
        return default
    return val


def parse_media_album_id(value: object) -> int:
    """Parse TDLib media_album_id (JSON int64, often a string).

    Returns 0 when the message is not part of an album.
    """
    if value is None or value == 0 or value == "0":
        return 0
    if type(value) is int:
        return value if value > 0 else 0
    if type(value) is str:
        try:
            parsed = int(value)
        except ValueError:
            return 0
        return parsed if parsed > 0 else 0
    return 0


def pair_key(src: str | int | None, dst: str | int | None) -> str | None:
    """Return a canonical 'src:dst' key if both chat IDs are valid integers."""
    if src is None or dst is None:
        return None
    src_str = str(src).strip()
    dst_str = str(dst).strip()
    if not src_str or not dst_str:
        return None
    try:
        return f"{int(src_str)}:{int(dst_str)}"
    except ValueError:
        return None


def mask_secret(value: str, visible: int = 4) -> str:
    """Mask sensitive configuration values for terminal display."""
    if not value:
        return "Not Set"
    if len(value) <= visible:
        return "*" * len(value)
    return "*" * (len(value) - visible) + value[-visible:]


def credential_fingerprint(api_id: str, api_hash: str, phone: str) -> str:
    """Hash API credentials with a null-byte separator to detect account changes."""
    return hashlib.sha256(
        f"{api_id}\x00{api_hash}\x00{phone}".encode("utf-8")
    ).hexdigest()


def _validate_proxy_hostname(hostname: str) -> str:
    """Validate and normalize an IP literal or IDNA hostname."""
    index = 0
    while index < len(hostname):
        if hostname[index] != "%":
            index += 1
            continue
        escape = hostname[index + 1:index + 3]
        if len(escape) != 2 or any(ch not in string.hexdigits for ch in escape):
            raise ValueError("invalid percent encoding in proxy host")
        index += 3

    decoded = unquote(hostname)
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        raise ValueError("invalid control or whitespace character in proxy host")

    try:
        ipaddress.ip_address(decoded)
        return decoded
    except ValueError:
        pass

    try:
        ascii_host = decoded.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("invalid IDNA proxy host") from exc

    if not ascii_host or len(ascii_host) > 253 or ascii_host.startswith(".") or ascii_host.endswith("."):
        raise ValueError("invalid proxy hostname length/dots")

    allowed = set(string.ascii_letters + string.digits + "-")
    for label in ascii_host.split("."):
        if not label or len(label) > 63 or label.startswith("-") or label.endswith("-"):
            raise ValueError("invalid proxy hostname label")
        if any(ch not in allowed for ch in label):
            raise ValueError("invalid character in proxy hostname")

    return ascii_host.lower()


def _parse_proxy_url(proxy_url: str) -> tuple[str, int, dict[str, object]]:
    """Parse socks5:// or http:// proxy URL into TDLib proxy settings."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in proxy_url):
        raise ValueError("control characters in PROXY_URL")
    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.casefold()
    if scheme == "socks5":
        tdlib_type = "proxyTypeSocks5"
    elif scheme in ("http", "https"):
        tdlib_type = "proxyTypeHttp"
    else:
        raise ValueError(f"unsupported PROXY_URL scheme {parsed.scheme!r} (expected socks5 or http)")

    if parsed.path or parsed.query or parsed.fragment:
        raise ValueError("PROXY_URL must not contain path, query, or fragment")

    hostname = parsed.hostname
    port = parsed.port
    if not hostname or port is None or not (1 <= port <= 65535):
        raise ValueError("PROXY_URL must include valid host and port (1-65535)")

    clean_host = _validate_proxy_hostname(hostname)
    type_dict: dict[str, object] = {"@type": tdlib_type}
    username = unquote(parsed.username) if parsed.username is not None else ""
    password = unquote(parsed.password) if parsed.password is not None else ""
    if username:
        type_dict["username"] = username
    if password:
        type_dict["password"] = password
    if tdlib_type == "proxyTypeHttp":
        type_dict["http_only"] = False
    return clean_host, port, type_dict


def build_proxy_params() -> tuple[str, int, dict[str, object] | None]:
    """Validate proxy environment variables (PROXY_URL or PROXY_TYPE/SERVER/PORT)."""
    proxy_url = (os.getenv("PROXY_URL") or "").strip()
    if proxy_url:
        try:
            return _parse_proxy_url(proxy_url)
        except ValueError as exc:
            log.warning("Invalid PROXY_URL (%s) — proxy disabled.", exc)
            return "", 0, None

    proxy_server = (os.getenv("PROXY_SERVER") or "").strip()
    proxy_type = (os.getenv("PROXY_TYPE") or "").strip()
    proxy_port_raw = (os.getenv("PROXY_PORT") or "").strip()

    if not proxy_server:
        return "", 0, None

    try:
        proxy_server = _validate_proxy_hostname(proxy_server)
    except ValueError as exc:
        log.warning("PROXY_SERVER %r is invalid (%s) — proxy disabled.", proxy_server, exc)
        return "", 0, None

    if proxy_type not in VALID_PROXY_TYPES:
        log.warning(
            "PROXY_TYPE %r is invalid (expected one of %s) — proxy disabled.",
            proxy_type,
            sorted(VALID_PROXY_TYPES),
        )
        return "", 0, None

    try:
        proxy_port = int(proxy_port_raw)
        if not (1 <= proxy_port <= 65535):
            raise ValueError("port out of range")
    except ValueError:
        log.warning(
            "PROXY_PORT %r is not a valid port (1-65535) — proxy disabled.",
            proxy_port_raw,
        )
        return "", 0, None

    type_dict: dict[str, object] = {"@type": proxy_type}
    if proxy_type == "proxyTypeMtproto":
        secret = (os.getenv("PROXY_SECRET") or "").strip()
        if not secret:
            log.warning("PROXY_SECRET is required for proxyTypeMtproto — proxy disabled.")
            return "", 0, None
        type_dict["secret"] = secret
    else:
        username = (os.getenv("PROXY_USERNAME") or "").strip()
        password = (os.getenv("PROXY_PASSWORD") or "").strip()
        if username:
            type_dict["username"] = username
        if password:
            type_dict["password"] = password
        if proxy_type == "proxyTypeHttp":
            type_dict["http_only"] = False

    return proxy_server, proxy_port, type_dict
