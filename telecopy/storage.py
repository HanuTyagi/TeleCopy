"""SQLite WAL persistence, legacy copy_map.json migration, and atomic JSON writes."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from telecopy.config import COPY_MAP_PATH, DB_PATH, SAVE_EVERY, pair_key, secure_file

log = logging.getLogger("telecopy")

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS copy_records (
        source_id INTEGER NOT NULL,
        destination_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        destination_message_id INTEGER NOT NULL,
        copied_at TEXT NOT NULL,
        PRIMARY KEY (source_id, destination_id, source_message_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)


def atomic_write_json(path: str | Path, data: object) -> None:
    """Atomically write *data* as JSON to *path* using a same-directory temp file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_pair(pair: str | None) -> tuple[int, int] | None:
    if not pair or ":" not in pair:
        return None
    src_s, dst_s = pair.split(":", 1)
    try:
        return int(src_s), int(dst_s)
    except ValueError:
        return None


class CopyMapStore:
    """Thread-safe SQLite WAL store for copied message IDs per (source, destination) pair."""

    def __init__(
        self,
        path: str | Path = DB_PATH,
        legacy_json_path: str | Path = COPY_MAP_PATH,
    ) -> None:
        self.path = str(path)
        self.legacy_json_path = str(legacy_json_path)
        self.lock = threading.RLock()
        self.copied: dict[int, int] = {}
        self.active_pair: str | None = None
        self._pending_writes: list[tuple[int, int, int, int]] = []

    def _connect(self) -> sqlite3.Connection:
        db_file = Path(self.path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30.0)
        secure_file(self.path)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        for stmt in _SCHEMA_STATEMENTS:
            conn.execute(stmt)

    def load(self, src: str | int | None, dst: str | int | None) -> dict[int, int]:
        """Load copy history for *(src, dst)*, migrating legacy JSON if present."""
        with self.lock:
            self.active_pair = pair_key(src, dst)
            self._pending_writes.clear()
            self._migrate_legacy_json_if_needed()
            self.copied = self._read_active_pair_from_db()
            return self.copied

    def _migrate_legacy_json_if_needed(self) -> None:
        legacy_path = Path(self.legacy_json_path)
        if not legacy_path.is_file():
            return

        try:
            with open(legacy_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not parse legacy %s for migration: %s", self.legacy_json_path, exc)
            return

        if not isinstance(raw, dict):
            return

        rows: list[tuple[int, int, int, int, str]] = []
        now = datetime.now(timezone.utc).isoformat()

        if raw.get("version") == 2 and isinstance(raw.get("pairs"), dict):
            for pair_str, mapping in raw["pairs"].items():
                parsed_pair = _parse_pair(str(pair_str))
                if parsed_pair is None or not isinstance(mapping, dict):
                    continue
                src_chat, dst_chat = parsed_pair
                for k, v in mapping.items():
                    try:
                        rows.append((src_chat, dst_chat, int(k), int(v), now))
                    except (ValueError, TypeError):
                        continue
        else:
            parsed_pair = _parse_pair(self.active_pair)
            if parsed_pair is None:
                # Wait until SOURCE/DESTINATION are known before attributing v1 flat entries.
                return
            src_chat, dst_chat = parsed_pair
            for k, v in raw.items():
                try:
                    rows.append((src_chat, dst_chat, int(k), int(v), now))
                except (ValueError, TypeError):
                    continue

        if rows:
            with closing(self._connect()) as conn:
                self._ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO copy_records
                            (source_id, destination_id, source_message_id, destination_message_id, copied_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            log.info("Migrated %d copy record(s) from %s to %s.", len(rows), self.legacy_json_path, self.path)

        backup_path = legacy_path.with_suffix(".json.bak")
        try:
            os.replace(legacy_path, backup_path)
        except OSError:
            pass

    def _read_active_pair_from_db(self) -> dict[int, int]:
        parsed = _parse_pair(self.active_pair)
        if parsed is None or not Path(self.path).is_file():
            return {}
        src_chat, dst_chat = parsed
        with closing(self._connect()) as conn:
            self._ensure_schema(conn)
            cur = conn.execute(
                """
                SELECT source_message_id, destination_message_id
                FROM copy_records
                WHERE source_id = ? AND destination_id = ?
                """,
                (src_chat, dst_chat),
            )
            return {int(row[0]): int(row[1]) for row in cur.fetchall()}

    def switch_pair(self, src: int, dst: int) -> tuple[str | None, int]:
        """Switch active chat pair, flushing pending records for the old pair first."""
        new_pair = pair_key(src, dst)
        with self.lock:
            if new_pair == self.active_pair:
                return new_pair, len(self.copied)
            if self._pending_writes:
                self.save()
            self.active_pair = new_pair
            self._migrate_legacy_json_if_needed()
            self.copied = self._read_active_pair_from_db()
            return new_pair, len(self.copied)

    def record(self, src_msg_id: int, dst_msg_id: int) -> None:
        """Record a forwarded message ID and periodically flush to SQLite."""
        with self.lock:
            self.copied[src_msg_id] = dst_msg_id
            parsed = _parse_pair(self.active_pair)
            if parsed is not None:
                src_chat, dst_chat = parsed
                self._pending_writes.append((src_chat, dst_chat, src_msg_id, dst_msg_id))
            if len(self._pending_writes) >= SAVE_EVERY:
                self.save()

    def save(self, force: bool = False) -> None:
        """Flush buffered copy records to SQLite in a single transaction."""
        with self.lock:
            if not force and not self._pending_writes:
                return
            if not self._pending_writes and not force:
                return
            now = datetime.now(timezone.utc).isoformat()
            rows = [
                (src_chat, dst_chat, src_mid, dst_mid, now)
                for src_chat, dst_chat, src_mid, dst_mid in self._pending_writes
            ]
            with closing(self._connect()) as conn:
                self._ensure_schema(conn)
                if rows:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.executemany(
                            """
                            INSERT OR REPLACE INTO copy_records
                                (source_id, destination_id, source_message_id, destination_message_id, copied_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            rows,
                        )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
            self._pending_writes.clear()

    def stats(self) -> tuple[int, int]:
        """Return (active_pair_copied_count, total_stored_pair_count)."""
        with self.lock:
            active_count = len(self.copied)
            if not Path(self.path).is_file():
                return active_count, (1 if active_count else 0)
            with closing(self._connect()) as conn:
                self._ensure_schema(conn)
                row = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT source_id, destination_id FROM copy_records)"
                ).fetchone()
                pair_count = int(row[0]) if row else 0
            return active_count, pair_count

    def clear_all(self, remove_file: bool = True) -> bool:
        """Clear all tracked copy records in memory and optionally remove storage files."""
        with self.lock:
            db_exists = Path(self.path).exists()
            legacy_exists = Path(self.legacy_json_path).exists()
            had_entries = bool(self.copied or self._pending_writes or db_exists or legacy_exists)
            self.copied.clear()
            self._pending_writes.clear()
            if remove_file:
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(f"{self.path}{suffix}")
                    except FileNotFoundError:
                        pass
                for legacy in (self.legacy_json_path, f"{self.legacy_json_path}.bak"):
                    try:
                        os.remove(legacy)
                    except FileNotFoundError:
                        pass
            return had_entries
