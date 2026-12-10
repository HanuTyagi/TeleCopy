"""Atomic JSON persistence and per-pair copy-map tracking."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from telecopy.config import COPY_MAP_PATH, SAVE_EVERY, pair_key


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


class CopyMapStore:
    """Thread-safe persistence for source->destination copied message IDs per chat pair."""

    def __init__(self, path: str | Path = COPY_MAP_PATH) -> None:
        self.path = str(path)
        self.lock = threading.RLock()
        self.copied: dict[int, int] = {}
        self.all_pairs: dict[str, dict[int, int]] = {}
        self.active_pair: str | None = None
        self.pending_saves = 0
        self.dirty = False

    def load(self, src: str | int | None, dst: str | int | None) -> dict[int, int]:
        """Load copy history from disk for the *(src, dst)* chat pair."""
        with self.lock:
            self.active_pair = pair_key(src, dst)
            self.pending_saves = 0
            self.dirty = False
            self.all_pairs.clear()
            self.copied = self._read_from_disk()
            return self.copied

    def _read_from_disk(self) -> dict[int, int]:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

        if not isinstance(raw, dict):
            return {}

        # v2 format: {"version": 2, "pairs": {"src:dst": {"123": 456}}}
        if raw.get("version") == 2 and isinstance(raw.get("pairs"), dict):
            for pair, mapping in raw["pairs"].items():
                if isinstance(mapping, dict):
                    try:
                        self.all_pairs[str(pair)] = {
                            int(k): int(v) for k, v in mapping.items()
                        }
                    except (ValueError, TypeError):
                        continue
            if self.active_pair and self.active_pair in self.all_pairs:
                return dict(self.all_pairs[self.active_pair])
            return {}

        # Legacy v1 format: {"123": 456}
        try:
            legacy = {int(k): int(v) for k, v in raw.items()}
        except (ValueError, TypeError):
            return {}
        if self.active_pair:
            self.all_pairs[self.active_pair] = dict(legacy)
        return legacy

    def switch_pair(self, src: int, dst: int) -> tuple[str | None, int]:
        """Switch active chat pair, flushing pending dirty entries for the old pair."""
        new_pair = pair_key(src, dst)
        with self.lock:
            if new_pair == self.active_pair:
                return new_pair, len(self.copied)
            if self.dirty:
                self.save()
            if self.active_pair is not None:
                self.all_pairs[self.active_pair] = dict(self.copied)
            self.active_pair = new_pair
            self.copied = dict(self.all_pairs.get(new_pair, {})) if new_pair else {}
            self.pending_saves = 0
            self.dirty = False
            return new_pair, len(self.copied)

    def record(self, src_id: int, dst_id: int) -> None:
        """Record a single forwarded message ID and periodically flush to disk."""
        with self.lock:
            self.copied[src_id] = dst_id
            self.dirty = True
            self.pending_saves += 1
            if self.pending_saves >= SAVE_EVERY:
                self.save()

    def save(self, force: bool = False) -> None:
        """Persist copy history atomically to disk when dirty or forced."""
        with self.lock:
            if not force and not self.dirty:
                return
            if self.active_pair is not None:
                self.all_pairs[self.active_pair] = dict(self.copied)
                payload: object = {"version": 2, "pairs": self.all_pairs}
            elif self.all_pairs:
                payload = {"version": 2, "pairs": self.all_pairs}
            else:
                payload = self.copied
            atomic_write_json(self.path, payload)
            self.pending_saves = 0
            self.dirty = False

    def clear_all(self, remove_file: bool = True) -> bool:
        """Reset all tracked copy maps in memory and optionally remove the file."""
        with self.lock:
            had_entries = bool(self.copied or self.all_pairs) or os.path.exists(self.path)
            self.copied.clear()
            self.all_pairs.clear()
            self.pending_saves = 0
            self.dirty = False
            if remove_file:
                try:
                    os.remove(self.path)
                except FileNotFoundError:
                    pass
            return had_entries
