"""Comprehensive unit and integration tests for TeleCopy."""

from __future__ import annotations

import inspect
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from telegram.client import Telegram

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import telecopy.copier as copier_mod  # noqa: E402
from main import (  # noqa: E402
    COPY_MAP_PATH,
    DB_PATH,
    SESSION_CFG_PATH,
    FatalCopyError,
    TeleCopy,
    _atomic_write_json,
    _env_bool,
    _env_float,
    _is_fatal_chat_error,
    _is_permanent_item_error,
    _pair_key,
    _parse_flood_wait,
    parse_media_album_id,
)


class FakeAsyncResult:
    """Mimics telegram.utils.AsyncResult from python-telegram 2.0.0."""

    def __init__(
        self,
        update: dict | None = None,
        error: bool = False,
        error_info: dict | None = None,
        ok_received: bool = False,
        raises: Exception | None = None,
    ) -> None:
        self.update = update
        self.error = error
        self.error_info = error_info
        self.ok_received = ok_received
        self._raises = raises
        self.wait_calls: list[dict] = []

    def wait(self, timeout: float | None = None, raise_exc: bool = False) -> None:
        self.wait_calls.append({"timeout": timeout, "raise_exc": raise_exc})
        if self._raises is not None:
            raise self._raises
        if raise_exc and self.error:
            raise RuntimeError(f"Telegram error: {self.error_info}")


class FakeTelegram:
    """Contract-checked fake of python-telegram 2.0.0's Telegram client."""

    def __init__(self) -> None:
        self.handlers: dict[str, list] = {}
        self.stopped = False
        self.load_chats_calls: list[dict] = []
        self.get_chats_calls: list[dict] = []
        self.chats: dict[int, dict] = {}
        self.chat_lists: dict[str, list[int]] = {"main": [], "archive": []}
        self.history_batches: list[FakeAsyncResult] = []
        self.forward_handler = None

    def load_chats(self, limit: int = 100, chat_list: dict | None = None) -> FakeAsyncResult:
        inspect.signature(Telegram.load_chats).bind(self, limit=limit, chat_list=chat_list)
        self.load_chats_calls.append({"limit": limit, "chat_list": chat_list})
        return FakeAsyncResult(error=True, error_info={"@type": "error", "code": 404, "message": "Not Found"})

    def get_chats(self, limit: int = 100, chat_list: dict | None = None) -> FakeAsyncResult:
        inspect.signature(Telegram.get_chats).bind(self, limit=limit, chat_list=chat_list)
        self.get_chats_calls.append({"limit": limit, "chat_list": chat_list})
        key = "archive" if chat_list and chat_list.get("@type") == "chatListArchive" else "main"
        ids = self.chat_lists.get(key, [])[:limit]
        return FakeAsyncResult(update={"@type": "chats", "chat_ids": ids})

    def get_chat(self, chat_id: int) -> FakeAsyncResult:
        inspect.signature(Telegram.get_chat).bind(self, chat_id)
        if chat_id in self.chats:
            return FakeAsyncResult(update=self.chats[chat_id])
        return FakeAsyncResult(error=True, error_info={"@type": "error", "code": 400, "message": "Chat not found"})

    def get_chat_history(
        self,
        chat_id: int,
        limit: int = 100,
        from_message_id: int = 0,
        offset: int = 0,
        only_local: bool = False,
    ) -> FakeAsyncResult:
        inspect.signature(Telegram.get_chat_history).bind(
            self, chat_id, limit=limit, from_message_id=from_message_id, offset=offset, only_local=only_local
        )
        if self.history_batches:
            return self.history_batches.pop(0)
        return FakeAsyncResult(update={"@type": "messages", "messages": []})

    def call_method(self, method_name: str, params: dict | None = None, block: bool = False) -> FakeAsyncResult:
        inspect.signature(Telegram.call_method).bind(self, method_name, params=params, block=block)
        if self.forward_handler is not None:
            return self.forward_handler(method_name, params, block)
        return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 999}]})

    def add_update_handler(self, handler_type: str, func) -> None:
        inspect.signature(Telegram.add_update_handler).bind(self, handler_type, func)
        self.handlers.setdefault(handler_type, []).append(func)

    def remove_update_handler(self, handler_type: str, func) -> None:
        inspect.signature(Telegram.remove_update_handler).bind(self, handler_type, func)
        if handler_type in self.handlers and func in self.handlers[handler_type]:
            self.handlers[handler_type].remove(func)

    def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def isolated_tc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TeleCopy:
    """Create a TeleCopy instance isolated in a temporary working directory."""
    monkeypatch.chdir(tmp_path)
    for var in (
        "PHONE", "API_ID", "API_HASH", "DB_PASSWORD",
        "SOURCE", "DESTINATION", "FILES_DIRECTORY",
        "SEND_COPY", "BATCH_SIZE", "COPY_DELAY", "MAX_FLOOD_WAIT",
        "PROXY_URL", "PROXY_TYPE", "PROXY_SERVER", "PROXY_PORT",
        "PROXY_SECRET", "PROXY_USERNAME", "PROXY_PASSWORD",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COPY_DELAY", "0")
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    tc = TeleCopy()
    tc.config_path = str(env_file)
    return tc


# ── Helper unit tests ──────────────────────────────────────────────────────────

def test_parse_flood_wait_supports_tdlib_and_mtproto():
    assert _parse_flood_wait("Too Many Requests: retry after 42") == 42
    assert _parse_flood_wait("RETRY AFTER 7") == 7
    assert _parse_flood_wait("FLOOD_WAIT_15") == 15
    assert _parse_flood_wait("flood_wait_3") == 3
    assert _parse_flood_wait("SLOWMODE_WAIT_30") == 30
    assert _parse_flood_wait("Chat not found") is None


def test_error_classification_separates_fatal_chat_vs_item_errors():
    assert _is_permanent_item_error(400, "Message can't be forwarded") is True
    assert _is_permanent_item_error(404, "Not found") is True
    assert _is_permanent_item_error(429, "Too Many Requests: retry after 10") is False
    assert _is_fatal_chat_error(400, "Have no rights to send a message") is True
    assert _is_fatal_chat_error(403, "Forbidden") is True
    assert _is_fatal_chat_error(403, "Message can't be forwarded") is False
    assert _is_fatal_chat_error(429, "Too Many Requests: retry after 10") is False


def test_env_bool_and_float_reject_invalid_values(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SEND_COPY", raising=False)
    assert _env_bool("SEND_COPY", default=True) is True
    monkeypatch.setenv("SEND_COPY", "")
    assert _env_bool("SEND_COPY", default=True) is True
    monkeypatch.setenv("SEND_COPY", "false")
    assert _env_bool("SEND_COPY", default=True) is False
    monkeypatch.setenv("SEND_COPY", "1")
    assert _env_bool("SEND_COPY", default=False) is True
    monkeypatch.setenv("SEND_COPY", "0")
    assert _env_bool("SEND_COPY", default=True) is False

    for bad_float in ("nan", "inf", "-inf", "-1.5", "abc"):
        monkeypatch.setenv("COPY_DELAY", bad_float)
        assert _env_float("COPY_DELAY", 1.0, minimum=0.0) == 1.0


def test_pair_key_and_atomic_write(tmp_path: Path):
    assert _pair_key("-100123", "-100456") == "-100123:-100456"
    assert _pair_key("", "-100456") is None
    assert _pair_key("abc", "123") is None

    target = tmp_path / "nested" / "data.json"
    _atomic_write_json(target, {"a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}


# ── Configuration & initialization tests ──────────────────────────────────────

def test_check_env_vars_prompts_and_autogenerates_db_password(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    answers = iter(["+12025551234", "bad_id", "123456", "myhash"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _prompt="": "")

    isolated_tc.check_env_vars()

    assert os.getenv("PHONE") == "+12025551234"
    assert os.getenv("API_ID") == "123456"
    assert os.getenv("API_HASH") == "myhash"
    db_pw = os.getenv("DB_PASSWORD")
    assert db_pw and len(db_pw) >= 16


def test_init_telegram_cleans_up_client_if_login_fails(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PHONE", "+12025551234")
    monkeypatch.setenv("API_ID", "12345")
    monkeypatch.setenv("API_HASH", "hash123")
    monkeypatch.setenv("DB_PASSWORD", "secret")

    created_clients = []

    class FailingLoginTelegram:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.stopped = False
            created_clients.append(self)

        def login(self):
            raise RuntimeError("Invalid verification code")

        def stop(self):
            self.stopped = True

    isolated_tc._client_factory = FailingLoginTelegram

    with pytest.raises(RuntimeError, match="Invalid verification code"):
        isolated_tc._init_telegram()

    assert len(created_clients) == 1
    assert isinstance(created_clients[0].kwargs["api_id"], int)
    assert created_clients[0].kwargs["api_id"] == 12345
    assert created_clients[0].stopped is True
    assert isolated_tc.tg is None
    assert isolated_tc.session_active is False


def test_build_proxy_params_validation(isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch):
    assert isolated_tc._build_proxy_params() == ("", 0, None)

    monkeypatch.setenv("PROXY_SERVER", "127.0.0.1")
    monkeypatch.setenv("PROXY_PORT", "1080")
    monkeypatch.setenv("PROXY_TYPE", "proxyTypeSocks5")
    monkeypatch.setenv("PROXY_USERNAME", "user1")
    assert isolated_tc._build_proxy_params() == (
        "127.0.0.1",
        1080,
        {"@type": "proxyTypeSocks5", "username": "user1"},
    )

    monkeypatch.setenv("PROXY_TYPE", "proxyTypeHttp")
    assert isolated_tc._build_proxy_params() == (
        "127.0.0.1",
        1080,
        {"@type": "proxyTypeHttp", "username": "user1", "http_only": False},
    )

    monkeypatch.setenv("PROXY_TYPE", "proxyTypeMtproto")
    assert isolated_tc._build_proxy_params() == ("", 0, None)

    monkeypatch.setenv("PROXY_SECRET", "dd00001111")
    assert isolated_tc._build_proxy_params() == (
        "127.0.0.1",
        1080,
        {"@type": "proxyTypeMtproto", "secret": "dd00001111"},
    )

    # PROXY_URL takes precedence when set and supports socks5:// and http://
    monkeypatch.setenv("PROXY_URL", "socks5://alice:s%40cret@proxy.example.com:9050")
    assert isolated_tc._build_proxy_params() == (
        "proxy.example.com",
        9050,
        {"@type": "proxyTypeSocks5", "username": "alice", "password": "s@cret"},
    )

    monkeypatch.setenv("PROXY_URL", "http://proxy.example.com:8080")
    assert isolated_tc._build_proxy_params() == (
        "proxy.example.com",
        8080,
        {"@type": "proxyTypeHttp", "http_only": False},
    )

    monkeypatch.setenv("PROXY_URL", "ftp://bad.example.com:21")
    assert isolated_tc._build_proxy_params() == ("", 0, None)


def test_parse_media_album_id_handles_tdlib_formats():
    assert parse_media_album_id(None) == 0
    assert parse_media_album_id(0) == 0
    assert parse_media_album_id("0") == 0
    assert parse_media_album_id("bad") == 0
    assert parse_media_album_id("9876543210123") == 9876543210123
    assert parse_media_album_id(42) == 42


def test_require_client_raises_when_disconnected(isolated_tc: TeleCopy):
    with pytest.raises(FatalCopyError, match="not connected"):
        isolated_tc._require_client()


# ── Chat listing & selection tests ────────────────────────────────────────────

def test_list_chats_uses_python_telegram_2_api(
    isolated_tc: TeleCopy, capsys: pytest.CaptureFixture
):
    fake = FakeTelegram()
    fake.chat_lists["main"] = [-1001, -1002]
    fake.chat_lists["archive"] = [-1003, -1002]
    fake.chats = {
        -1001: {"id": -1001, "title": "Source Channel", "type": {"@type": "chatTypeSupergroup", "is_channel": True}},
        -1002: {"id": -1002, "title": "Dest Channel", "type": {"@type": "chatTypeSupergroup", "is_channel": False}},
        -1003: {"id": -1003, "title": "Archived Group", "type": {"@type": "chatTypeBasicGroup"}},
    }
    isolated_tc.tg = fake

    ordered = isolated_tc._list_chats()

    out = capsys.readouterr().out
    assert ordered == [-1001, -1002, -1003]
    assert "[Channel" in out
    assert "[Supergroup]" in out
    assert "[Group" in out
    assert "-1001: Source Channel" in out
    assert "-1002: Dest Channel" in out
    assert "-1003: Archived Group" in out
    assert out.count("-1002:") == 1


def test_set_chats_supports_hash_index_selection(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeTelegram()
    fake.chat_lists["main"] = [-1001, -1002]
    fake.chats = {
        -1001: {"id": -1001, "title": "Alpha"},
        -1002: {"id": -1002, "title": "Beta"},
    }
    isolated_tc.tg = fake

    inputs = iter(["#1", "#2"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs))
    isolated_tc.set_chats()

    assert os.getenv("SOURCE") == "-1001"
    assert os.getenv("DESTINATION") == "-1002"
    assert isolated_tc._active_pair == "-1001:-1002"


def test_set_chats_validates_and_isolates_pair_history(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeTelegram()
    fake.chat_lists["main"] = [10, 20, 30]
    fake.chats = {
        10: {"id": 10, "title": "Chat A"},
        20: {"id": 20, "title": "Chat B"},
        30: {"id": 30, "title": "Chat C"},
    }
    isolated_tc.tg = fake

    inputs = iter(["abc", "10", "10", "10", "20"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs))
    isolated_tc.set_chats()
    assert isolated_tc._active_pair == "10:20"

    isolated_tc._record_copy(101, 201)
    isolated_tc.save_copy_map()

    inputs2 = iter(["10", "30"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs2))
    isolated_tc.set_chats()
    assert isolated_tc._active_pair == "10:30"
    assert isolated_tc.copied == {}

    isolated_tc._record_copy(101, 301)
    isolated_tc.save_copy_map()

    inputs3 = iter(["10", "20"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs3))
    isolated_tc.set_chats()
    assert isolated_tc.copied == {101: 201}


def test_legacy_v1_and_v2_copy_map_migration_to_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "copy_map.json").write_text('{"5": 50, "6": 60}', encoding="utf-8")
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")

    tc = TeleCopy()
    assert tc.copied == {5: 50, 6: 60}
    assert Path(DB_PATH).exists()
    assert (data_dir / "copy_map.json.bak").exists()
    assert not Path(COPY_MAP_PATH).exists()

    tc._record_copy(7, 70)
    tc.save_copy_map()

    # Re-loading in a fresh TeleCopy instance reads persisted SQLite records
    tc2 = TeleCopy()
    assert tc2.copied == {5: 50, 6: 60, 7: 70}
    assert tc2.store.stats() == (3, 1)

    # Test v2 multi-pair migration as well
    tc2.store.clear_all(remove_file=True)
    (data_dir / "copy_map.json").write_text(
        json.dumps({"version": 2, "pairs": {"10:20": {"1": 11}, "30:40": {"2": 22}}}),
        encoding="utf-8",
    )
    tc3 = TeleCopy()
    assert tc3.copied == {1: 11}
    assert tc3.store.stats() == (1, 2)
    tc3.store.switch_pair(30, 40)
    assert tc3.copied == {2: 22}


# ── Forwarding, FloodWait, albums, and copy modes ─────────────────────────────

def test_copy_message_handles_tdlib_floodwait_and_permanent_error(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    sleeps: list[float] = []
    monkeypatch.setattr(isolated_tc.rate_limiter, "interruptible_sleep", lambda s: sleeps.append(s))

    fake = FakeTelegram()
    calls = 0

    def forward_handler(_method, params, _block):
        nonlocal calls
        calls += 1
        mid = params["message_ids"][0]
        if mid == 1:
            if calls == 1:
                return FakeAsyncResult(
                    error=True,
                    error_info={"@type": "error", "code": 429, "message": "Too Many Requests: retry after 12"},
                )
            if calls == 2:
                return FakeAsyncResult(
                    error=True,
                    error_info={"@type": "error", "code": 429, "message": "Too Many Requests: retry after 450"},
                )
            return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 5001}]})
        if mid == 2:
            return FakeAsyncResult(
                error=True,
                error_info={"@type": "error", "code": 400, "message": "Message can't be forwarded"},
            )
        return FakeAsyncResult(update={"@type": "messages", "messages": [None]})

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    assert isolated_tc.copy_message(10, 20, 1) == 5001
    assert sleeps == [13, 451]
    assert isolated_tc._current_delay() > 0

    sleeps.clear()
    assert isolated_tc.copy_message(10, 20, 2) is None
    assert sleeps == []

    assert isolated_tc.copy_message(10, 20, 3) is None
    assert sleeps == []


def test_shared_cooldown_blocks_concurrent_calls(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    sleeps: list[float] = []
    monkeypatch.setattr(isolated_tc.rate_limiter, "interruptible_sleep", lambda s: sleeps.append(s))
    with isolated_tc.rate_limiter._lock:
        isolated_tc.rate_limiter._flood_until = time.monotonic() + 25.0

    result_holder: list[float] = []

    def worker() -> None:
        isolated_tc.rate_limiter.wait_for_cooldown()
        result_holder.append(1.0)

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=2.0)

    assert result_holder == [1.0]
    assert len(sleeps) == 1
    assert 20.0 <= sleeps[0] <= 26.0


def test_iter_messages_recovers_from_floodwait_mid_pagination(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    sleeps: list[float] = []
    monkeypatch.setattr(isolated_tc.rate_limiter, "interruptible_sleep", lambda s: sleeps.append(s))

    fake = FakeTelegram()
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 20}, {"id": 10}]}),
        FakeAsyncResult(error=True, error_info={"@type": "error", "code": 429, "message": "Too Many Requests: retry after 9"}),
        FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 5}]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]
    isolated_tc.tg = fake

    ids = [m["id"] for m in isolated_tc._iter_messages(10)]
    assert ids == [20, 10, 5]
    assert isolated_tc._last_scan_complete is True
    assert sleeps == [10]


def test_full_copy_warns_when_history_scan_incomplete(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 2, "date": 200, "media_album_id": "0", "content": {"@type": "messageText"}},
        ]}),
        FakeAsyncResult(error=True, error_info={"@type": "error", "code": 400, "message": "Chat not found"}),
    ]
    fake.forward_handler = lambda _m, params, _b: FakeAsyncResult(
        update={"@type": "messages", "messages": [{"id": mid * 10} for mid in params["message_ids"]]}
    )
    isolated_tc.tg = fake

    isolated_tc.full_copy()
    assert isolated_tc.copied == {2: 20}
    assert "Partial copy finished (scan incomplete)" in caplog.text


def test_full_copy_stops_cleanly_when_max_flood_wait_exceeded(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    monkeypatch.setenv("MAX_FLOOD_WAIT", "60")
    monkeypatch.setenv("BATCH_SIZE", "1")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 3, "date": 300, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 2, "date": 200, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 1, "date": 100, "media_album_id": "0", "content": {"@type": "messageText"}},
        ]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]
    forwarded_attempts: list[int] = []

    def forward_handler(_m, params, _b):
        mid = params["message_ids"][0]
        forwarded_attempts.append(mid)
        if mid == 1:
            return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 101}]})
        return FakeAsyncResult(
            error=True,
            error_info={"@type": "error", "code": 429, "message": "Too Many Requests: retry after 600"},
        )

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    isolated_tc.full_copy()

    assert forwarded_attempts == [1, 2]
    assert isolated_tc.copied == {1: 101}
    assert Path(DB_PATH).exists()


def test_full_copy_aborts_on_fatal_destination_error(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    monkeypatch.setenv("BATCH_SIZE", "1")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 3, "date": 300, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 2, "date": 200, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 1, "date": 100, "media_album_id": "0", "content": {"@type": "messageText"}},
        ]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]
    attempts: list[int] = []

    def forward_handler(_m, params, _b):
        attempts.append(params["message_ids"][0])
        return FakeAsyncResult(
            error=True,
            error_info={"@type": "error", "code": 400, "message": "CHAT_WRITE_FORBIDDEN"},
        )

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    isolated_tc.full_copy()
    assert attempts == [1]


def test_copy_items_aborts_after_consecutive_transient_failures(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    monkeypatch.setenv("BATCH_SIZE", "1")
    isolated_tc._load_config()

    monkeypatch.setattr(isolated_tc.rate_limiter, "interruptible_sleep", lambda _s: None)

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    # 5 messages -> should abort after 3 consecutive failed batches (15 calls), NOT 5 batches (25 calls)
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": mid, "date": mid * 10, "media_album_id": "0", "content": {"@type": "messageText"}}
            for mid in (5, 4, 3, 2, 1)
        ]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]
    attempted_ids: list[int] = []

    def forward_handler(_m, params, _b):
        attempted_ids.append(params["message_ids"][0])
        return FakeAsyncResult(error=True, error_info={"@type": "error", "code": 500, "message": "Internal Error"})

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    isolated_tc.full_copy()
    assert set(attempted_ids) == {1, 2, 3}


def test_group_for_copy_batches_plain_messages_and_preserves_albums():
    items = [
        (1, "0"),
        (2, "0"),
        (3, "0"),
        (4, "777"),
        (5, "777"),
        (6, "0"),
    ]
    assert TeleCopy._group_for_copy(items, batch_size=2) == [[1, 2], [3], [4, 5], [6]]


def test_full_copy_preserves_albums_and_filters_excluded_types(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 4, "date": 400, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 3, "date": 300, "media_album_id": "999", "content": {"@type": "messagePhoto"}},
            {"id": 2, "date": 200, "media_album_id": "999", "content": {"@type": "messagePhoto"}},
            {"id": 1, "date": 100, "media_album_id": "0", "content": {"@type": "messagePinMessage"}},
        ]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]

    forwarded_batches: list[list[int]] = []

    def forward_handler(_method, params, _block):
        ids = params["message_ids"]
        forwarded_batches.append(ids)
        return FakeAsyncResult(update={
            "@type": "messages",
            "messages": [{"id": mid * 10} for mid in ids],
        })

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    isolated_tc.full_copy()

    assert forwarded_batches == [[2, 3], [4]]
    assert isolated_tc.copied == {2: 20, 3: 30, 4: 40}
    assert Path(DB_PATH).exists()


def test_date_copy_rejects_inverted_range(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    fake = FakeTelegram()
    isolated_tc.tg = fake

    dates = iter(["2025-05-10", "2025-01-01"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(dates))

    isolated_tc.date_copy()
    assert fake.history_batches == []


def test_date_copy_filters_inclusive_utc_range(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 4, "date": 1735862400, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 3, "date": 1735862399, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 2, "date": 1735689600, "media_album_id": "0", "content": {"@type": "messageText"}},
            {"id": 1, "date": 1735689599, "media_album_id": "0", "content": {"@type": "messageText"}},
        ]}),
    ]
    forwarded: list[int] = []

    def forward_handler(_m, params, _b):
        forwarded.extend(params["message_ids"])
        return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": mid + 100} for mid in params["message_ids"]]})

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    dates = iter(["2025-01-01", "2025-01-02"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(dates))
    isolated_tc.date_copy()

    assert forwarded == [2, 3]
    assert isolated_tc.copied == {2: 102, 3: 103}


def test_album_batch_fallback_preserves_partial_successes_before_fatal_abort(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()
    monkeypatch.setenv("COPY_DELAY", "0.25")
    sleeps: list[float] = []
    monkeypatch.setattr(isolated_tc.rate_limiter, "interruptible_sleep", lambda s: sleeps.append(s))

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.history_batches = [
        FakeAsyncResult(update={"@type": "messages", "messages": [
            {"id": 3, "date": 300, "media_album_id": "777", "content": {"@type": "messagePhoto"}},
            {"id": 2, "date": 200, "media_album_id": "777", "content": {"@type": "messagePhoto"}},
            {"id": 1, "date": 100, "media_album_id": "777", "content": {"@type": "messagePhoto"}},
        ]}),
        FakeAsyncResult(update={"@type": "messages", "messages": []}),
    ]

    def forward_handler(_m, params, _b):
        ids = params["message_ids"]
        if len(ids) > 1:
            return FakeAsyncResult(
                error=True,
                error_info={"@type": "error", "code": 400, "message": "Message can't be forwarded"},
            )
        if ids[0] == 1:
            return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": 10}]})
        if ids[0] == 2:
            return FakeAsyncResult(
                error=True,
                error_info={"@type": "error", "code": 400, "message": "Message can't be forwarded"},
            )
        return FakeAsyncResult(
            error=True,
            error_info={"@type": "error", "code": 400, "message": "CHAT_WRITE_FORBIDDEN"},
        )

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    isolated_tc.full_copy()
    # Msg 1 was recorded immediately via on_copied even though Msg 3 triggered FatalCopyError
    assert isolated_tc.copied == {1: 10}
    assert sleeps == [0.25, 0.25]


def test_handle_connection_resets_when_credentials_change(
    isolated_tc: TeleCopy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PHONE", "+12025551234")
    monkeypatch.setenv("API_ID", "111")
    monkeypatch.setenv("API_HASH", "hashA")
    monkeypatch.setenv("DB_PASSWORD", "pw")

    (tmp_path / "data").mkdir(exist_ok=True)
    _atomic_write_json(SESSION_CFG_PATH, {"fingerprint": "old-different-fp"})
    (tmp_path / "data" / "stale.txt").write_text("stale", encoding="utf-8")

    monkeypatch.setattr(isolated_tc, "_init_telegram", lambda: setattr(isolated_tc, "session_active", True))

    isolated_tc.handle_connection()

    assert isolated_tc.session_active is True
    assert not (tmp_path / "data" / "stale.txt").exists()
    cfg = json.loads(Path(SESSION_CFG_PATH).read_text(encoding="utf-8"))
    assert cfg["fingerprint"] == TeleCopy._fingerprint("111", "hashA", "+12025551234")


def test_update_config_validates_all_fields_including_nan_and_getpass(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PHONE", "+12025551234")
    monkeypatch.setenv("API_ID", "111")
    monkeypatch.setenv("API_HASH", "hashA")
    monkeypatch.setenv("DB_PASSWORD", "pw")

    inputs = iter([
        "5", "maybe", "5", "FALSE",
        "6", "500", "6", "25",
        "7", "nan", "7", "inf", "7", "2.5",
        "8", "-1", "8", "120",
        "0",
    ])
    secrets_inputs = iter(["new_db_secret"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs))
    monkeypatch.setattr("getpass.getpass", lambda _p="": next(secrets_inputs))

    isolated_tc.update_config()
    assert os.getenv("SEND_COPY") == "false"
    assert os.getenv("BATCH_SIZE") == "25"
    assert os.getenv("COPY_DELAY") == "2.5"
    assert os.getenv("MAX_FLOOD_WAIT") == "120"

    # Also verify secret prompt via getpass updates DB_PASSWORD
    inputs2 = iter(["4", "0"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs2))
    isolated_tc.update_config()
    assert os.getenv("DB_PASSWORD") == "new_db_secret"


def test_show_menu_recovers_from_action_exception(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    isolated_tc.session_active = True
    monkeypatch.setattr(isolated_tc, "full_copy", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    choices = iter(["2", "7"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(choices))

    with pytest.raises(SystemExit) as exc_info:
        isolated_tc.show_menu()
    assert exc_info.value.code == 0


def test_start_live_monitoring_registers_handler_and_flushes_on_stop(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    fake.forward_handler = lambda _m, params, _b: FakeAsyncResult(
        update={"@type": "messages", "messages": [{"id": params["message_ids"][0] + 1000}]}
    )
    isolated_tc.tg = fake

    def trigger_update_then_stop(_secs):
        handlers = fake.handlers.get("updateNewMessage", [])
        assert len(handlers) == 1
        handlers[0]({
            "@type": "updateNewMessage",
            "message": {"id": 55, "chat_id": 10, "content": {"@type": "messageText"}},
        })
        handlers[0]({
            "@type": "updateNewMessage",
            "message": {"id": 56, "chat_id": 99, "content": {"@type": "messageText"}},
        })
        handlers[0]({
            "@type": "updateNewMessage",
            "message": {"id": 57, "chat_id": 10, "content": {"@type": "messageChatAddMembers"}},
        })
        raise KeyboardInterrupt()

    monkeypatch.setattr(copier_mod.time, "sleep", trigger_update_then_stop)

    isolated_tc.start_live_monitoring()

    assert isolated_tc.copied == {55: 1055}
    assert fake.handlers["updateNewMessage"] == []
    assert Path(DB_PATH).exists()


def test_start_live_monitoring_buffers_and_groups_albums(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    fake.chats = {10: {"id": 10, "title": "Src"}, 20: {"id": 20, "title": "Dst"}}
    forwarded_batches: list[list[int]] = []

    def forward_handler(_m, params, _b):
        ids = params["message_ids"]
        forwarded_batches.append(ids)
        return FakeAsyncResult(update={"@type": "messages", "messages": [{"id": mid + 1000} for mid in ids]})

    fake.forward_handler = forward_handler
    isolated_tc.tg = fake

    def trigger_album_then_stop(_secs):
        handler = fake.handlers["updateNewMessage"][0]
        # Out-of-order album arrival + unrelated chat album that must be ignored
        handler({
            "@type": "updateNewMessage",
            "message": {"id": 102, "chat_id": 10, "media_album_id": "8888", "content": {"@type": "messagePhoto"}},
        })
        handler({
            "@type": "updateNewMessage",
            "message": {"id": 999, "chat_id": 77, "media_album_id": "8888", "content": {"@type": "messagePhoto"}},
        })
        handler({
            "@type": "updateNewMessage",
            "message": {"id": 101, "chat_id": 10, "media_album_id": "8888", "content": {"@type": "messagePhoto"}},
        })
        # Wait slightly past album_wait_seconds or let finally flush_all_albums handle it
        raise KeyboardInterrupt()

    monkeypatch.setattr(copier_mod.time, "sleep", trigger_album_then_stop)

    isolated_tc.start_live_monitoring(album_wait_seconds=5.0)

    # Flushed cleanly on stop as a single sorted album batch
    assert forwarded_batches == [[101, 102]]
    assert isolated_tc.copied == {101: 1101, 102: 1102}


def test_advanced_menu_reset_session_does_not_recreate_copy_map_on_exit(
    isolated_tc: TeleCopy, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SOURCE", "10")
    monkeypatch.setenv("DESTINATION", "20")
    isolated_tc._load_config()

    fake = FakeTelegram()
    isolated_tc.tg = fake
    isolated_tc.session_active = True
    isolated_tc._record_copy(1, 2)
    isolated_tc.save_copy_map()
    _atomic_write_json(SESSION_CFG_PATH, {"fingerprint": "abc"})
    assert Path(DB_PATH).exists()

    monkeypatch.setattr("builtins.input", lambda _p="": "2")
    isolated_tc.advanced_menu()

    assert fake.stopped is True
    assert isolated_tc.tg is None
    assert isolated_tc.session_active is False
    assert not Path("data").exists()

    with pytest.raises(SystemExit):
        isolated_tc.clean_exit()
    assert not Path(DB_PATH).exists()
