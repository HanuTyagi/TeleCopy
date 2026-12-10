"""Centralized TDLib rate-limit cooldown, FloodWait parsing, and retry engine."""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from telecopy.config import (
    DEFAULT_COPY_DELAY,
    DEFAULT_MAX_FLOOD_WAIT,
    FLOOD_WAIT_BUFFER,
    MAX_ADAPTIVE_DELAY,
    MAX_COPY_ATTEMPTS,
    TDLIB_TIMEOUT,
    env_float,
    env_int,
)
from telecopy.exceptions import (
    FatalCopyError,
    PermanentItemError,
    RateLimitAbortError,
    TransientCopyError,
)

log = logging.getLogger("telecopy")

_FATAL_CHAT_ERROR_FRAGMENTS = (
    "not enough rights",
    "have no rights",
    "chat_write_forbidden",
    "chat not found",
    "user_banned_in_channel",
    "channel_private",
    "chat_admin_required",
    "topic is closed",
    "chat_restricted",
)

_PERMANENT_ITEM_ERROR_FRAGMENTS = (
    "can't be forwarded",
    "cannot be forwarded",
    "message not found",
    "protected",
)


def parse_flood_wait(text: str) -> int | None:
    """Extract wait duration in seconds from TDLib or MTProto FloodWait/Slowmode messages."""
    match = re.search(
        r"(?:FLOOD_WAIT_|SLOWMODE_WAIT_|retry\s+after\s+)(\d+)",
        text,
        re.IGNORECASE,
    )
    if match:
        return int(match.group(1))
    return None


def is_fatal_chat_error(code: int | None, message: str) -> bool:
    """Return True when an error applies to the destination chat/account, not one item."""
    if code == 429:
        return False
    lowered = message.lower()
    if any(frag in lowered for frag in _FATAL_CHAT_ERROR_FRAGMENTS):
        return True
    if code == 403 and "can't be forwarded" not in lowered and "cannot be forwarded" not in lowered:
        return True
    return False


def is_permanent_item_error(code: int | None, message: str) -> bool:
    """Return True for non-retryable per-message errors (skip item, continue run)."""
    if code == 429:
        return False
    lowered = message.lower()
    if any(frag in lowered for frag in _PERMANENT_ITEM_ERROR_FRAGMENTS):
        return True
    if code == 404:
        return True
    return False


class TdlibRateLimiter:
    """Manages shared FloodWait cooldowns, adaptive pacing, and TDLib RPC retries."""

    def __init__(
        self,
        stop_event: threading.Event,
        on_before_sleep: Callable[[], None] | None = None,
    ) -> None:
        self._stop_event = stop_event
        self._on_before_sleep = on_before_sleep
        self._lock = threading.Lock()
        self._flood_until = 0.0
        self._adaptive_delay: float | None = None

    def base_delay(self) -> float:
        return env_float("COPY_DELAY", DEFAULT_COPY_DELAY, minimum=0.0)

    def max_flood_wait(self) -> int:
        return env_int("MAX_FLOOD_WAIT", DEFAULT_MAX_FLOOD_WAIT, minimum=0)

    def current_delay(self) -> float:
        base = self.base_delay()
        with self._lock:
            if self._adaptive_delay is None:
                return base
            return max(base, self._adaptive_delay)

    def reset_adaptive_delay(self) -> None:
        with self._lock:
            self._adaptive_delay = None

    def note_flood_pacing(self) -> None:
        base = self.base_delay()
        with self._lock:
            current = base if self._adaptive_delay is None else max(base, self._adaptive_delay)
            self._adaptive_delay = min(MAX_ADAPTIVE_DELAY, max(current * 1.5, 2.0))

    def decay_pacing(self) -> None:
        base = self.base_delay()
        with self._lock:
            if self._adaptive_delay is None:
                return
            next_delay = self._adaptive_delay * 0.9
            self._adaptive_delay = None if next_delay <= base else next_delay

    def interruptible_sleep(self, seconds: float) -> None:
        """Sleep for *seconds*, waking early if shutdown is requested."""
        if seconds <= 0:
            return
        self._stop_event.wait(timeout=seconds)

    def wait_for_cooldown(self) -> None:
        """Block if another call recently triggered a shared FloodWait cooldown."""
        with self._lock:
            remaining = self._flood_until - time.monotonic()
        if remaining > 0:
            self.interruptible_sleep(remaining)
            if self._stop_event.is_set():
                raise FatalCopyError("Shutdown requested during rate-limit cooldown.")

    def handle_flood_wait(self, wait_seconds: int, context: str) -> None:
        """Honor server-requested FloodWait dynamically and flush progress before waiting."""
        wait = max(1, wait_seconds) + FLOOD_WAIT_BUFFER
        max_wait = self.max_flood_wait()
        if max_wait > 0 and wait > max_wait:
            if self._on_before_sleep:
                self._on_before_sleep()
            raise RateLimitAbortError(
                f"Telegram requested a {wait_seconds}s rate-limit wait ({context}), "
                f"which exceeds MAX_FLOOD_WAIT={max_wait}s. Progress saved; stopping copy run."
            )

        self.note_flood_pacing()
        deadline = time.monotonic() + wait
        with self._lock:
            self._flood_until = max(self._flood_until, deadline)

        if self._on_before_sleep:
            self._on_before_sleep()
        resume_at = (datetime.now().astimezone() + timedelta(seconds=wait)).strftime("%H:%M:%S")
        log.warning(
            "Rate limited by Telegram (%s) — pausing for %ds (resuming at %s)…",
            context,
            wait,
            resume_at,
        )
        self.interruptible_sleep(wait)
        with self._lock:
            if self._flood_until <= deadline:
                self._flood_until = 0.0
        if self._stop_event.is_set():
            raise FatalCopyError("Shutdown requested during rate-limit pause.")

    def _backoff_or_raise(
        self,
        attempt: int,
        context: str,
        reason: str,
        cause: Exception | None = None,
    ) -> int:
        """Increment *attempt* and sleep with jitter, or raise TransientCopyError."""
        next_attempt = attempt + 1
        if next_attempt >= MAX_COPY_ATTEMPTS:
            msg = f"Failed {context} after {MAX_COPY_ATTEMPTS} attempts: {reason}"
            if cause is not None:
                raise TransientCopyError(msg) from cause
            raise TransientCopyError(msg)
        wait = min(60.0, float(2 ** next_attempt)) + random.uniform(0.0, 0.5)
        log.warning(
            "Transient error on attempt %d/%d (%s): %s (retrying in %.1fs)",
            next_attempt,
            MAX_COPY_ATTEMPTS,
            context,
            reason,
            wait,
        )
        self.interruptible_sleep(wait)
        return next_attempt

    def execute_call(self, call_fn: Callable[[], Any], context: str) -> dict[str, Any]:
        """Run a TDLib RPC with centralized FloodWait, error classification, and backoff."""
        attempt = 0
        while not self._stop_event.is_set():
            self.wait_for_cooldown()
            try:
                result = call_fn()
                result.wait(timeout=TDLIB_TIMEOUT)
            except (TimeoutError, OSError, RuntimeError) as e:
                flood = parse_flood_wait(str(e))
                if flood is not None:
                    self.handle_flood_wait(flood, context)
                    continue
                attempt = self._backoff_or_raise(attempt, context, str(e) or type(e).__name__, cause=e)
                continue

            if getattr(result, "error", False):
                err_info = getattr(result, "error_info", None) or {}
                err_code = err_info.get("code")
                err_msg = str(err_info.get("message", "unknown"))
                flood = parse_flood_wait(err_msg)
                if flood is not None or err_code == 429:
                    self.handle_flood_wait(flood if flood is not None else 5, context)
                    continue
                if is_fatal_chat_error(err_code, err_msg):
                    raise FatalCopyError(f"TDLib {err_code}: {err_msg} ({context})")
                if is_permanent_item_error(err_code, err_msg):
                    raise PermanentItemError(f"TDLib {err_code}: {err_msg}")
                attempt = self._backoff_or_raise(attempt, context, f"TDLib {err_code}: {err_msg}")
                continue

            update = getattr(result, "update", None)
            if update is None:
                attempt = self._backoff_or_raise(attempt, context, "Empty TDLib response")
                continue

            return update

        raise FatalCopyError("Shutdown requested.")
