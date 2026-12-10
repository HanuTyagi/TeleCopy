"""TeleCopy application controller and TDLib copy/monitoring workflows."""

from __future__ import annotations

import getpass
import json
import logging
import math
import os
import secrets
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

from dotenv import find_dotenv, load_dotenv, set_key
from telegram.client import Telegram
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from telecopy.config import (
    COPY_MAP_PATH,
    DB_PATH,
    DEFAULT_ALBUM_WAIT_SECONDS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_COPY_DELAY,
    DEFAULT_FILES_DIR,
    EXCLUDE_TYPES,
    MAX_CONSECUTIVE_FAILURES,
    MAX_FORWARD_BATCH,
    SESSION_CFG_PATH,
    TDLIB_TIMEOUT,
    build_proxy_params,
    credential_fingerprint,
    env_bool,
    env_int,
    mask_secret,
    parse_media_album_id,
    secure_file,
)
from telecopy.exceptions import (
    FatalCopyError,
    PermanentItemError,
    RateLimitAbortError,
    TransientCopyError,
)
from telecopy.rate_limiter import TdlibRateLimiter
from telecopy.storage import CopyMapStore, atomic_write_json
from telecopy.ui import format_chat_type, format_duration, render_menu

log = logging.getLogger("telecopy")


class TeleCopy:
    """Interactive Telegram message copier and live forwarder backed by TDLib."""

    def __init__(
        self,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self.tg: Telegram | None = None
        self.session_active = False
        self.monitoring = False
        self._stop_event = threading.Event()
        self.config_path = find_dotenv(usecwd=True) or ".env"
        self.store = CopyMapStore(DB_PATH, legacy_json_path=COPY_MAP_PATH)
        self.rate_limiter = TdlibRateLimiter(
            stop_event=self._stop_event,
            on_before_sleep=self.save_copy_map,
        )
        self._last_scan_complete = True
        self._chat_titles: dict[int, str] = {}
        self._load_config()

    @property
    def copied(self) -> dict[int, int]:
        return self.store.copied

    @copied.setter
    def copied(self, value: dict[int, int]) -> None:
        self.store.copied = value

    @property
    def _copy_lock(self) -> threading.RLock:
        return self.store.lock

    @property
    def _active_pair(self) -> str | None:
        return self.store.active_pair

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _require_client(self) -> Telegram:
        """Return the active TDLib client or raise FatalCopyError if disconnected."""
        if self.tg is None:
            raise FatalCopyError("Telegram client is not connected.")
        return self.tg

    def _files_directory(self) -> str:
        return (os.getenv("FILES_DIRECTORY") or "").strip() or DEFAULT_FILES_DIR

    def _batch_size(self) -> int:
        return env_int("BATCH_SIZE", DEFAULT_BATCH_SIZE, minimum=1, maximum=MAX_FORWARD_BATCH)

    def _interruptible_sleep(self, seconds: float) -> None:
        self.rate_limiter.interruptible_sleep(seconds)

    def _current_delay(self) -> float:
        return self.rate_limiter.current_delay()

    # ── Configuration ───────────────────────────────────────────────────────

    def _load_config(self) -> None:
        load_dotenv(self.config_path, override=True)
        self.store.load(os.getenv("SOURCE"), os.getenv("DESTINATION"))

    def _save_env_key(self, key: str, value: str) -> None:
        set_key(self.config_path, key, value)
        secure_file(self.config_path)
        os.environ[key] = value

    def check_env_vars(self) -> None:
        """Ensure required environment variables exist, prompting interactively if missing."""
        load_dotenv(self.config_path, override=True)
        updated = False

        if not (os.getenv("PHONE") or "").strip():
            while True:
                val = input("Enter value for PHONE (with country code, e.g. +12025551234): ").strip()
                if val:
                    if not val.startswith("+"):
                        log.warning("PHONE usually starts with '+' and country code.")
                    self._save_env_key("PHONE", val)
                    updated = True
                    break
                print("PHONE cannot be empty.")

        api_id_raw = (os.getenv("API_ID") or "").strip()
        if not api_id_raw or not api_id_raw.isdigit() or int(api_id_raw) <= 0:
            if api_id_raw:
                log.warning("API_ID '%s' is not a valid positive integer.", api_id_raw)
            while True:
                val = input("Enter value for API_ID: ").strip()
                if val.isdigit() and int(val) > 0:
                    self._save_env_key("API_ID", val)
                    updated = True
                    break
                print("API_ID must be a positive integer from my.telegram.org/apps.")

        if not (os.getenv("API_HASH") or "").strip():
            while True:
                val = input("Enter value for API_HASH: ").strip()
                if val:
                    self._save_env_key("API_HASH", val)
                    updated = True
                    break
                print("API_HASH cannot be empty.")

        if not (os.getenv("DB_PASSWORD") or "").strip():
            val = getpass.getpass("Enter value for DB_PASSWORD [leave blank to auto-generate]: ").strip()
            if not val:
                val = secrets.token_urlsafe(24)
                log.info("Generated random DB_PASSWORD and saved to %s.", self.config_path)
            self._save_env_key("DB_PASSWORD", val)
            updated = True

        if updated:
            load_dotenv(self.config_path, override=True)
            log.info("Configuration saved to %s.", self.config_path)

    # ── Session management ──────────────────────────────────────────────────

    @staticmethod
    def _fingerprint(api_id: str, api_hash: str, phone: str) -> str:
        return credential_fingerprint(api_id, api_hash, phone)

    def _wipe_session_dirs(self) -> None:
        """Delete local TDLib session and TeleCopy state directories."""
        for d in {"tdlib-session", "data", self._files_directory()}:
            if not d:
                continue
            try:
                shutil.rmtree(d)
                log.info("Removed %s/", d)
            except FileNotFoundError:
                pass

    def handle_connection(self) -> None:
        """Validate credentials, reset stale session if changed, and log in."""
        self.check_env_vars()
        load_dotenv(self.config_path, override=True)
        api_id = (os.getenv("API_ID") or "").strip()
        api_hash = (os.getenv("API_HASH") or "").strip()
        phone = (os.getenv("PHONE") or "").strip()
        new_fp = self._fingerprint(api_id, api_hash, phone)

        old_fp = ""
        try:
            with open(SESSION_CFG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                old_fp = str(cfg.get("fingerprint", ""))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            old_fp = ""

        if old_fp != new_fp:
            log.info("Credentials changed or new session — resetting session…")
            self._stop_client()
            self._wipe_session_dirs()
            self.store.clear_all(remove_file=False)

        atomic_write_json(SESSION_CFG_PATH, {"fingerprint": new_fp})
        self._init_telegram()
        log.info("✅ Connected to Telegram.")

    def _stop_client(self) -> None:
        """Stop the active Telegram client safely, if any."""
        if self.tg is not None:
            try:
                self.tg.stop()
            except Exception as e:
                log.debug("Ignoring error while stopping Telegram client: %s", e)
            self.tg = None
        self.session_active = False

    def _build_proxy_params(self) -> tuple[str, int, dict[str, object] | None]:
        return build_proxy_params()

    def _init_telegram(self) -> None:
        """Create and log in the TDLib Telegram client."""
        self._stop_client()

        api_id_str = (os.getenv("API_ID") or "").strip()
        if not api_id_str.isdigit():
            raise ValueError(f"Invalid API_ID: {api_id_str!r}")
        api_id = int(api_id_str)
        api_hash = (os.getenv("API_HASH") or "").strip()
        phone = (os.getenv("PHONE") or "").strip()
        db_password = (os.getenv("DB_PASSWORD") or "").strip()
        if not db_password:
            raise ValueError("DB_PASSWORD must be set before initializing TDLib.")

        proxy_server, proxy_port, proxy_type = self._build_proxy_params()
        factory = self._client_factory or Telegram
        client = factory(
            api_id=api_id,
            api_hash=api_hash,
            phone=phone,
            database_encryption_key=db_password,
            files_directory=self._files_directory(),
            proxy_server=proxy_server,
            proxy_port=proxy_port,
            proxy_type=proxy_type,
        )
        self.tg = client
        try:
            client.login()
        except Exception:
            self._stop_client()
            raise
        self.session_active = True

    # ── Chat selection ──────────────────────────────────────────────────────

    def _load_all_chats_from_list(
        self,
        chat_list: dict[str, str] | None = None,
        max_batches: int = 100,
    ) -> list[int]:
        """Load and return all chat IDs from the given TDLib chat list."""
        tg = self._require_client()
        loaded_batches = 0
        for _ in range(max_batches):
            res = tg.load_chats(limit=200, chat_list=chat_list)
            try:
                res.wait(timeout=TDLIB_TIMEOUT)
            except TimeoutError:
                log.warning("Timed out while loading chats from Telegram.")
                break
            if res.error:
                # Code 404 means all chats in this list have already been loaded.
                code = res.error_info.get("code") if res.error_info else None
                if code != 404:
                    log.warning("loadChats returned error: %s", res.error_info)
                break
            loaded_batches += 1

        limit = max(500, (loaded_batches + 1) * 200)
        chat_ids: list[int] = []
        while limit <= 20000:
            res = tg.get_chats(limit=limit, chat_list=chat_list)
            try:
                res.wait(timeout=TDLIB_TIMEOUT)
            except TimeoutError:
                log.warning("Timed out while fetching chat IDs.")
                return []
            if res.error or not res.update:
                if res.error_info:
                    log.warning("getChats returned error: %s", res.error_info)
                return []
            chat_ids = res.update.get("chat_ids", [])
            if len(chat_ids) < limit:
                return chat_ids
            limit *= 2
        return chat_ids

    def _list_chats(self) -> list[int]:
        """Display available main and archived Telegram chats and return ordered IDs."""
        tg = self._require_client()
        seen: set[int] = set()
        ordered_ids: list[int] = []
        chat_lists: list[tuple[str, dict[str, str] | None]] = [
            ("Main", None),
            ("Archived", {"@type": "chatListArchive"}),
        ]

        for label, chat_list in chat_lists:
            chat_ids = self._load_all_chats_from_list(chat_list=chat_list)
            new_ids = [cid for cid in chat_ids if cid not in seen]
            if not new_ids:
                continue
            if not seen:
                log.info("Available chats:")
            if label != "Main":
                print(f"\n  -- {label} --")
            for cid in new_ids:
                seen.add(cid)
                ordered_ids.append(cid)
                idx = len(ordered_ids)
                r = tg.get_chat(cid)
                try:
                    r.wait(timeout=TDLIB_TIMEOUT)
                except TimeoutError:
                    print(f"  [{idx:>2}] [Timeout   ] {cid}: <timed out>")
                    continue
                chat_obj = r.update
                title = (chat_obj.get("title") or "Private Chat") if chat_obj else str(cid)
                ctype = format_chat_type(chat_obj)
                self._chat_titles[cid] = title
                print(f"  [{idx:>2}] [{ctype:<10}] {cid}: {title}")

        if not seen:
            log.warning("No chats found (or failed to retrieve chat list).")
        return ordered_ids

    def _get_chat_title(self, chat_id: int) -> str | None:
        """Return the chat title if *chat_id* is present in TDLib's database."""
        tg = self._require_client()
        r = tg.get_chat(chat_id)
        try:
            r.wait(timeout=TDLIB_TIMEOUT)
        except TimeoutError:
            return None
        if r.error or not r.update:
            return None
        title = r.update.get("title") or "Private Chat"
        self._chat_titles[chat_id] = title
        return title

    def _ensure_chats_loaded(self, src: int, dst: int) -> bool:
        """Verify *src* and *dst* exist in TDLib's database, loading chats if needed."""
        if self._get_chat_title(src) is not None and self._get_chat_title(dst) is not None:
            return True

        self._load_all_chats_from_list(chat_list=None)
        if self._get_chat_title(src) is None or self._get_chat_title(dst) is None:
            self._load_all_chats_from_list(chat_list={"@type": "chatListArchive"})

        missing = [cid for cid in (src, dst) if self._get_chat_title(cid) is None]
        if missing:
            log.error(
                "Chat ID(s) %s not found in your Telegram account. "
                "Check SOURCE/DESTINATION with option 1.",
                missing,
            )
            return False
        return True

    @staticmethod
    def _resolve_chat_input(raw: str, listed_ids: list[int]) -> int | None:
        """Parse a raw chat ID or '#index' reference from listed chats."""
        if raw.startswith("#") and raw[1:].isdigit():
            idx = int(raw[1:]) - 1
            if 0 <= idx < len(listed_ids):
                return listed_ids[idx]
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def set_chats(self) -> None:
        """Interactively select and validate source and destination chat IDs."""
        listed_ids = self._list_chats()
        load_dotenv(self.config_path, override=True)

        while True:
            src_raw = input("Enter source chat ID or #number (or 'q' to cancel): ").strip()
            if src_raw.lower() == "q":
                return
            src_id = self._resolve_chat_input(src_raw, listed_ids)
            if src_id is None:
                print("Source chat ID must be a valid integer (or #list-number). Please try again.")
                continue

            dst_raw = input("Enter destination chat ID or #number (or 'q' to cancel): ").strip()
            if dst_raw.lower() == "q":
                return
            dst_id = self._resolve_chat_input(dst_raw, listed_ids)
            if dst_id is None:
                print("Destination chat ID must be a valid integer (or #list-number). Please try again.")
                continue

            if src_id == dst_id:
                print("Source and destination must be different chats. Please try again.")
                continue
            break

        src_title = self._get_chat_title(src_id)
        dst_title = self._get_chat_title(dst_id)
        if src_title:
            log.info("Source: %s (%d)", src_title, src_id)
        if dst_title:
            log.info("Destination: %s (%d)", dst_title, dst_id)

        with self.store.lock:
            self._save_env_key("SOURCE", str(src_id))
            self._save_env_key("DESTINATION", str(dst_id))
            new_pair, existing = self.store.switch_pair(src_id, dst_id)
        log.info(
            "Active chat pair: %s (%d previously copied records).",
            new_pair,
            existing,
        )
        log.info("✅ Source and destination saved.")

    def _validate_chats(self) -> tuple[int | None, int | None]:
        """Validate SOURCE and DESTINATION environment configuration."""
        load_dotenv(self.config_path, override=True)
        src = (os.getenv("SOURCE") or "").strip()
        dst = (os.getenv("DESTINATION") or "").strip()
        if not src or not dst:
            log.error("SOURCE and DESTINATION must be set first (option 1).")
            return None, None
        try:
            src_id, dst_id = int(src), int(dst)
        except ValueError:
            log.error("SOURCE and DESTINATION must be valid integer chat IDs.")
            return None, None
        if src_id == dst_id:
            log.error("SOURCE and DESTINATION must be different chats.")
            return None, None

        self.store.switch_pair(src_id, dst_id)
        return src_id, dst_id

    # ── Copy-map persistence delegates ──────────────────────────────────────

    def save_copy_map(self, force: bool = False) -> None:
        self.store.save(force=force)

    def _record_copy(self, src_id: int, dst_id: int) -> None:
        self.store.record(src_id, dst_id)

    # ── Message fetching (streaming — low RAM footprint) ────────────────────

    def _iter_messages(self, chat_id: int) -> Iterator[dict[str, Any]]:
        """Yield message objects from *chat_id*, newest-to-oldest, in batches of 100."""
        tg = self._require_client()
        self._last_scan_complete = False
        last = 0
        seen_ids: set[int] = set()
        while True:
            try:
                update = self.rate_limiter.execute_call(
                    lambda l=last: tg.get_chat_history(chat_id, limit=100, from_message_id=l),
                    context=f"getChatHistory(chat={chat_id})",
                )
            except (RateLimitAbortError, FatalCopyError, PermanentItemError, TransientCopyError) as e:
                log.error("Stopped reading history for chat %d: %s", chat_id, e)
                return

            batch = update.get("messages")
            if not isinstance(batch, list):
                log.error("TDLib history response for chat %d has no message list.", chat_id)
                return
            if not batch:
                self._last_scan_complete = True
                return
            new_messages = []
            for m in batch:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                if type(mid) is not int or mid <= 0:
                    continue
                if mid not in seen_ids:
                    new_messages.append(m)
            if not new_messages:
                # Every message in this batch was already yielded — pagination stalled.
                self._last_scan_complete = True
                return
            next_last = batch[-1].get("id")
            if type(next_last) is not int or (last != 0 and next_last >= last):
                for m in new_messages:
                    seen_ids.add(m["id"])
                    yield m
                self._last_scan_complete = True
                return
            for m in new_messages:
                seen_ids.add(m["id"])
                yield m
            last = next_last

    # ── Message forwarding ──────────────────────────────────────────────────

    def copy_messages(
        self,
        src: int,
        dst: int,
        msg_ids: list[int],
        on_copied: Callable[[int, int], None] | None = None,
    ) -> dict[int, int]:
        """Forward *msg_ids* from *src* to *dst* in order.

        Returns a mapping of {source_msg_id: dest_msg_id} for succeeded messages.
        Raises RateLimitAbortError, FatalCopyError, or TransientCopyError when
        the caller should stop the copy run rather than spam further requests.
        """
        if not msg_ids:
            return {}

        tg = self._require_client()
        sorted_ids = sorted(msg_ids)
        copied_results: dict[int, int] = {}
        send_copy = env_bool("SEND_COPY", default=True)

        for start in range(0, len(sorted_ids), MAX_FORWARD_BATCH):
            chunk = sorted_ids[start:start + MAX_FORWARD_BATCH]
            data = {
                "chat_id": dst,
                "from_chat_id": src,
                "message_ids": chunk,
                "send_copy": send_copy,
            }
            try:
                update = self.rate_limiter.execute_call(
                    lambda d=data: tg.call_method("forwardMessages", d, block=False),
                    context=(
                        f"forwardMessages({chunk[0]}..{chunk[-1]})"
                        if len(chunk) > 1
                        else f"msg {chunk[0]}"
                    ),
                )
            except PermanentItemError as e:
                if len(chunk) > 1:
                    log.warning(
                        "Batch forward failed (%s); falling back to individual messages.",
                        e,
                    )
                    for idx, single_id in enumerate(chunk):
                        res = self.copy_messages(src, dst, [single_id], on_copied=on_copied)
                        copied_results.update(res)
                        if idx < len(chunk) - 1 and not self._stop_event.is_set():
                            self._interruptible_sleep(self._current_delay())
                else:
                    log.warning("Skipping unforwardable message %d (%s).", chunk[0], e)
                continue

            msgs = update.get("messages") or []
            for idx, src_mid in enumerate(chunk):
                forwarded = msgs[idx] if idx < len(msgs) else None
                new_id = forwarded.get("id") if isinstance(forwarded, dict) else None
                if type(new_id) is int and new_id > 0:
                    copied_results[src_mid] = new_id
                    if on_copied is not None:
                        on_copied(src_mid, new_id)
                else:
                    log.warning(
                        "Message %d could not be forwarded (TDLib returned null) — skipping.",
                        src_mid,
                    )
            self.rate_limiter.decay_pacing()

        return copied_results

    def copy_message(self, src: int, dst: int, msg_id: int) -> int | None:
        """Forward a single *msg_id* from *src* to *dst*, returning the new ID or None."""
        results = self.copy_messages(src, dst, [msg_id])
        return results.get(msg_id)

    # ── Date helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _parse_date_utc(date_str: str, end_of_day: bool = False) -> int | None:
        """Parse 'YYYY-MM-DD' as midnight UTC (or 23:59:59 when *end_of_day* is True)."""
        if not date_str:
            return None
        ts = int(
            datetime.strptime(date_str, "%Y-%m-%d")
            .replace(tzinfo=timezone.utc)
            .timestamp()
        )
        if end_of_day:
            ts += 86399
        return ts

    # ── Album grouping & batch copy ─────────────────────────────────────────

    @staticmethod
    def _group_for_copy(items: list[tuple[int, str]], batch_size: int = 1) -> list[list[int]]:
        """Group consecutive album items together and batch non-album items up to *batch_size*."""
        groups: list[list[int]] = []
        current_album_group: list[int] = []
        current_album_id = ""
        plain_batch: list[int] = []

        def flush_album() -> None:
            nonlocal current_album_group, current_album_id
            if current_album_group:
                groups.append(current_album_group)
                current_album_group = []
                current_album_id = ""

        def flush_plain() -> None:
            nonlocal plain_batch
            if plain_batch:
                groups.append(plain_batch)
                plain_batch = []

        for mid, album_id in items:
            normalized = album_id if album_id and album_id != "0" else ""
            if normalized:
                flush_plain()
                if normalized == current_album_id:
                    current_album_group.append(mid)
                else:
                    flush_album()
                    current_album_id = normalized
                    current_album_group = [mid]
            else:
                flush_album()
                plain_batch.append(mid)
                if len(plain_batch) >= batch_size:
                    flush_plain()

        flush_album()
        flush_plain()
        return groups

    def _copy_items(self, src: int, dst: int, items: list[tuple[int, str]]) -> int:
        """Copy an ordered list of (message_id, media_album_id) pairs."""
        with self.store.lock:
            pending_items = [(mid, alb) for mid, alb in items if mid not in self.store.copied]

        skipped_count = len(items) - len(pending_items)
        if not pending_items:
            log.info("All %d messages were already copied.", len(items))
            return 0

        log.info(
            "Copy plan: %d total | %d already copied | %d pending",
            len(items),
            skipped_count,
            len(pending_items),
        )
        groups = self._group_for_copy(pending_items, batch_size=self._batch_size())
        copied_count = 0
        consecutive_failures = 0
        started_at = time.monotonic()

        def on_copied(orig_id: int, new_id: int) -> None:
            nonlocal copied_count
            self._record_copy(orig_id, new_id)
            copied_count += 1

        try:
            with logging_redirect_tqdm():
                with tqdm(total=len(pending_items), desc="Copying", unit="msg") as pbar:
                    for idx, group in enumerate(groups):
                        if self._stop_event.is_set():
                            break
                        try:
                            self.copy_messages(src, dst, group, on_copied=on_copied)
                            consecutive_failures = 0
                        except (RateLimitAbortError, FatalCopyError) as e:
                            log.error("%s", e)
                            break
                        except TransientCopyError as e:
                            consecutive_failures += 1
                            log.error("%s", e)
                            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                                log.error(
                                    "Aborting copy run after %d consecutive failed batches. "
                                    "Progress has been saved; re-run to resume.",
                                    MAX_CONSECUTIVE_FAILURES,
                                )
                                break
                        pbar.update(len(group))

                        if idx < len(groups) - 1 and not self._stop_event.is_set():
                            self._interruptible_sleep(self._current_delay())
        finally:
            self.save_copy_map()

        elapsed = format_duration(time.monotonic() - started_at)
        log.info(
            "Run summary: %d copied, %d skipped (already copied) in %s.",
            copied_count,
            skipped_count,
            elapsed,
        )
        return copied_count

    # ── Copy operations ─────────────────────────────────────────────────────

    def full_copy(self) -> None:
        """Copy every historical message from source to destination."""
        src, dst = self._validate_chats()
        if src is None or dst is None:
            return
        if not self._ensure_chats_loaded(src, dst):
            return

        log.info("Fetching message list from source chat %d…", src)
        items = [
            (m["id"], str(m.get("media_album_id") or "0"))
            for m in self._iter_messages(src)
            if m.get("content", {}).get("@type") not in EXCLUDE_TYPES
        ]
        if not self._last_scan_complete:
            log.warning(
                "History scan ended early due to an error; only %d fetched messages will be processed.",
                len(items),
            )
        items.reverse()  # oldest -> newest

        log.info("Found %d messages to process.", len(items))
        count = self._copy_items(src, dst, items)
        if self._last_scan_complete:
            log.info("✅ Full copy complete — %d messages copied.", count)
        else:
            log.warning("⚠️ Partial copy finished (scan incomplete) — %d messages copied.", count)

    def date_copy(self) -> None:
        """Copy messages within a user-specified UTC date range."""
        src, dst = self._validate_chats()
        if src is None or dst is None:
            return

        from_date = input("Start date (YYYY-MM-DD, UTC) [blank = from beginning]: ").strip()
        to_date = input("End date (YYYY-MM-DD, UTC)   [blank = until latest]:    ").strip()
        try:
            from_ts = self._parse_date_utc(from_date)
            to_ts = self._parse_date_utc(to_date, end_of_day=True)
        except ValueError:
            log.error("Invalid date format. Please use YYYY-MM-DD (e.g. 2024-01-31).")
            return

        if from_ts is not None and to_ts is not None and from_ts > to_ts:
            log.error("Start date (%s) cannot be after end date (%s).", from_date, to_date)
            return

        if not self._ensure_chats_loaded(src, dst):
            return

        log.info("Fetching messages in date range…")
        filtered: list[tuple[int, str]] = []
        stopped_on_from_ts = False
        for m in self._iter_messages(src):
            msg_date = m.get("date", 0)
            # _iter_messages yields newest-to-oldest; once older than from_ts, stop early.
            if from_ts is not None and msg_date < from_ts:
                stopped_on_from_ts = True
                break
            if m.get("content", {}).get("@type") in EXCLUDE_TYPES:
                continue
            if to_ts is not None and msg_date > to_ts:
                continue
            filtered.append((m["id"], str(m.get("media_album_id") or "0")))

        scan_ok = self._last_scan_complete or stopped_on_from_ts
        if not scan_ok:
            log.warning(
                "Date-range scan ended early due to an error; only %d messages were fetched.",
                len(filtered),
            )
        filtered.reverse()  # oldest -> newest

        log.info("Found %d messages in the specified date range.", len(filtered))
        count = self._copy_items(src, dst, filtered)
        if scan_ok:
            log.info("✅ Date-range copy complete — %d messages copied.", count)
        else:
            log.warning("⚠️ Partial date-range copy finished (scan incomplete) — %d messages copied.", count)

    def start_live_monitoring(
        self,
        album_wait_seconds: float = DEFAULT_ALBUM_WAIT_SECONDS,
    ) -> None:
        """Forward new messages from source to destination in real time, grouping albums."""
        src, dst = self._validate_chats()
        if src is None or dst is None:
            return
        if not self._ensure_chats_loaded(src, dst):
            return

        tg = self._require_client()
        pending: set[int] = set()  # message IDs currently being forwarded
        album_lock = threading.Lock()
        album_buffers: dict[int, set[int]] = {}
        album_timers: dict[int, threading.Timer] = {}

        def _forward_live_batch(msg_ids: list[int]) -> None:
            with self.store.lock:
                to_send = sorted(
                    mid for mid in msg_ids
                    if mid not in self.store.copied and mid not in pending
                )
                if not to_send:
                    return
                pending.update(to_send)

            def on_live_copied(orig_id: int, new_id: int) -> None:
                self._record_copy(orig_id, new_id)
                log.info("Live copied %d → %d", orig_id, new_id)

            try:
                self.copy_messages(src, dst, to_send, on_copied=on_live_copied)
            except (RateLimitAbortError, FatalCopyError) as e:
                log.error("Stopping live monitoring: %s", e)
                self.monitoring = False
            except TransientCopyError as e:
                log.error("Failed live copy for message(s) %s: %s", to_send, e)
            finally:
                with self.store.lock:
                    pending.difference_update(to_send)

        def _flush_album(album_id: int) -> None:
            with album_lock:
                timer = album_timers.pop(album_id, None)
                if timer is not None:
                    timer.cancel()
                ids = sorted(album_buffers.pop(album_id, ()))
            if ids:
                _forward_live_batch(ids)

        def _flush_all_albums() -> None:
            with album_lock:
                for timer in album_timers.values():
                    timer.cancel()
                album_timers.clear()
                snapshot = [sorted(ids) for ids in album_buffers.values() if ids]
                album_buffers.clear()
            for ids in snapshot:
                _forward_live_batch(ids)

        def handle_update(update: dict[str, Any]) -> None:
            if update.get("@type") != "updateNewMessage":
                return
            message = update.get("message")
            if not isinstance(message, dict) or message.get("chat_id") != src:
                return
            content = message.get("content")
            if isinstance(content, dict) and content.get("@type") in EXCLUDE_TYPES:
                return
            mid = message.get("id")
            if type(mid) is not int or mid <= 0:
                return

            album_id = parse_media_album_id(message.get("media_album_id"))
            if album_id == 0:
                _forward_live_batch([mid])
                return

            with album_lock:
                album_buffers.setdefault(album_id, set()).add(mid)
                old_timer = album_timers.pop(album_id, None)
                if old_timer is not None:
                    old_timer.cancel()
                timer = threading.Timer(album_wait_seconds, _flush_album, args=(album_id,))
                timer.daemon = True
                album_timers[album_id] = timer
                timer.start()

        self.monitoring = True
        tg.add_update_handler("updateNewMessage", handle_update)
        log.info("📡 Live monitoring started. Press Ctrl+C to stop.")
        try:
            while self.monitoring and not self._stop_event.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                tg.remove_update_handler("updateNewMessage", handle_update)
            except Exception:
                pass
            _flush_all_albums()
            self.monitoring = False
            self.save_copy_map()
            log.info("Live monitoring stopped.")

    # ── Settings ────────────────────────────────────────────────────────────

    def update_config(self) -> None:
        """Interactively update configuration values in .env."""
        load_dotenv(self.config_path, override=True)
        fields = [
            ("PHONE", False, ""),
            ("API_ID", False, ""),
            ("API_HASH", True, ""),
            ("DB_PASSWORD", True, ""),
            ("SEND_COPY", False, "true (default)"),
            ("BATCH_SIZE", False, f"{DEFAULT_BATCH_SIZE} (default)"),
            ("COPY_DELAY", False, f"{DEFAULT_COPY_DELAY}s (default)"),
            ("MAX_FLOOD_WAIT", False, "0 / unlimited (default)"),
        ]
        print("\nCurrent Configuration:")
        for idx, (key, secret, default_label) in enumerate(fields, 1):
            raw = os.getenv(key, "")
            if not raw and default_label:
                display = default_label
            elif secret:
                display = mask_secret(raw)
            else:
                display = raw or "Not Set"
            print(f"  {idx}. {key}: {display}")
        print("  0. Return to main menu")

        while True:
            choice = input(f"Select which to update (1-{len(fields)}, 0 to return): ").strip()
            if choice == "0":
                return
            try:
                idx = int(choice) - 1
                if idx < 0 or idx >= len(fields):
                    raise IndexError
                key, is_secret, _ = fields[idx]
            except (IndexError, ValueError):
                print("Invalid selection.")
                continue

            if is_secret:
                new_val = getpass.getpass(f"Enter new value for {key}: ").strip()
            else:
                new_val = input(f"Enter new value for {key}: ").strip()
            if not new_val:
                print(f"{key} cannot be empty.")
                continue
            if key == "API_ID" and (not new_val.isdigit() or int(new_val) <= 0):
                print("API_ID must be a positive integer.")
                continue
            if key == "SEND_COPY":
                lowered = new_val.lower()
                if lowered not in ("true", "false"):
                    print("SEND_COPY must be 'true' or 'false'.")
                    continue
                new_val = lowered
            if key == "BATCH_SIZE":
                if not new_val.isdigit() or not (1 <= int(new_val) <= MAX_FORWARD_BATCH):
                    print(f"BATCH_SIZE must be an integer between 1 and {MAX_FORWARD_BATCH}.")
                    continue
            if key == "COPY_DELAY":
                try:
                    parsed_delay = float(new_val)
                    if not math.isfinite(parsed_delay) or parsed_delay < 0:
                        raise ValueError
                except ValueError:
                    print("COPY_DELAY must be a finite non-negative number (seconds).")
                    continue
            if key == "MAX_FLOOD_WAIT":
                if not new_val.isdigit():
                    print("MAX_FLOOD_WAIT must be a non-negative integer (0 = unlimited).")
                    continue

            self._save_env_key(key, new_val)
            if key in ("SEND_COPY", "BATCH_SIZE", "COPY_DELAY", "MAX_FLOOD_WAIT"):
                if key == "COPY_DELAY":
                    self.rate_limiter.reset_adaptive_delay()
                log.info("%s updated to %s (takes effect immediately).", key, new_val)
            else:
                log.info("%s updated. Reconnect (option 0) to apply.", key)

    def advanced_menu(self) -> None:
        """Manage copy history and local TDLib session data."""
        active_records, pair_count = self.store.stats()
        print("\nAdvanced Settings:")
        print(f"  Active history: {active_records} copied messages ({pair_count} stored chat pair(s))")
        print("  1. Clear copy history")
        print("  2. Reset session data")
        print("  0. Back")
        choice = input("Select: ").strip()
        if choice == "0":
            return
        if choice == "1":
            had_entries = self.store.clear_all(remove_file=True)
            if had_entries:
                log.info("✅ Copy history cleared.")
            else:
                log.info("No copy history found.")
        elif choice == "2":
            self._stop_client()
            self._wipe_session_dirs()
            self.store.clear_all(remove_file=False)
            log.info("✅ Session data reset. Please reconnect (option 0).")
        else:
            print("Invalid choice.")

    # ── Graceful shutdown ───────────────────────────────────────────────────

    def clean_exit(self) -> None:
        """Flush state, stop TDLib client, and exit."""
        self.monitoring = False
        self._stop_event.set()
        try:
            self.save_copy_map()
        except Exception as e:
            log.error("Failed to save copy map on exit: %s", e)
        self._stop_client()
        log.info("👋 Goodbye!")
        sys.exit(0)

    # ── Main menu ───────────────────────────────────────────────────────────

    def _format_pair_display(self) -> str:
        """Format the active SOURCE -> DESTINATION pair for the menu dashboard."""
        src_raw = (os.getenv("SOURCE") or "").strip()
        dst_raw = (os.getenv("DESTINATION") or "").strip()
        if not src_raw or not dst_raw:
            return "Not configured (use option 1)"
        try:
            src_id, dst_id = int(src_raw), int(dst_raw)
        except ValueError:
            return f"{src_raw} -> {dst_raw}"
        src_label = self._chat_titles.get(src_id)
        dst_label = self._chat_titles.get(dst_id)
        src_str = f"{src_label} ({src_id})" if src_label else str(src_id)
        dst_str = f"{dst_label} ({dst_id})" if dst_label else str(dst_id)
        return f"{src_str} -> {dst_str}"

    def show_menu(self) -> None:
        """Run the interactive CLI menu loop."""
        while True:
            load_dotenv(self.config_path, override=False)
            phone_display = mask_secret((os.getenv("PHONE") or "").strip())
            with self.store.lock:
                copied_count = len(self.store.copied)
            render_menu(
                connected=self.session_active,
                phone_display=phone_display,
                pair_display=self._format_pair_display(),
                copied_count=copied_count,
                send_copy=env_bool("SEND_COPY", default=True),
                batch_size=self._batch_size(),
                copy_delay=self.rate_limiter.base_delay(),
                max_flood_wait=self.rate_limiter.max_flood_wait(),
            )
            try:
                choice = input("Choose an option: ").strip()
            except EOFError:
                self.clean_exit()

            try:
                if choice == "0":
                    self.handle_connection()
                elif choice == "5":
                    self.update_config()
                elif choice == "6":
                    self.advanced_menu()
                elif choice == "7":
                    self.clean_exit()
                elif not self.session_active:
                    print("Please connect to Telegram first (option 0).")
                elif choice == "1":
                    self.set_chats()
                elif choice == "2":
                    self.full_copy()
                elif choice == "3":
                    self.start_live_monitoring()
                elif choice == "4":
                    self.date_copy()
                else:
                    print("Invalid choice.")
            except Exception as e:
                log.error("Operation failed: %s", e)
