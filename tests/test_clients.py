"""Async unit tests for gramgrep.clients (ClientPool, resolve_peer, unwrap_telethon_error)."""

from __future__ import annotations

import asyncio
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from telethon.errors import (
    ChatAdminRequiredError,
    FloodWaitError,
    PremiumAccountRequiredError,
    RPCError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)

from gramgrep.clients import (
    ClientPool,
    _extract_notify_entry,
    default_client_factory,
    unwrap_telethon_error,
)
from gramgrep.config import (
    AccountConfig,
    AppConfig,
    HttpConfig,
    MirrorConfig,
    SecurityConfig,
    TranscribeConfig,
)
from gramgrep.floodgate import FloodGate, RateLimitSpec
from gramgrep.models import GramgrepError


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTelethonClient:
    """In-memory mock Telethon client with no sockets or disk I/O."""

    def __init__(
        self,
        *,
        me: Any = None,
        authorized: bool = True,
        connect_error: Exception | None = None,
        connect_delay: float = 0.0,
        entities: dict[Any, Any] | None = None,
    ) -> None:
        self._me = me or SimpleNamespace(
            id=1001,
            username="alice",
            first_name="Alice",
            last_name="Smith",
            premium=True,
        )
        self._authorized = authorized
        self._connect_error = connect_error
        self._connect_delay = connect_delay
        self._connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.entity_calls: list[Any] = []
        self._entities: dict[Any, Any] = dict(entities or {})

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self.connect_calls += 1
        if self._connect_delay > 0:
            await asyncio.sleep(self._connect_delay)
        if self._connect_error is not None:
            raise self._connect_error
        self._connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self._connected = False

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def get_me(self) -> Any:
        return self._me

    async def get_entity(self, target: Any) -> Any:
        self.entity_calls.append(target)
        val = self._entities.get(target)
        if isinstance(val, Exception):
            raise val
        if val is None:
            raise UsernameNotOccupiedError(request=None)
        return val


def _make_config(
    accounts: tuple[AccountConfig, ...],
    *,
    default_account: str | None = None,
    connect_timeout_sec: float = 1.0,
    connection_check_interval_sec: float = 0.0,
    tmp_path: Path = Path("/tmp/gramgrep-test"),
) -> AppConfig:
    return AppConfig(
        accounts=accounts,
        default_account=default_account or accounts[0].label,
        security=SecurityConfig(
            exposed_tools=frozenset({"health"}),
            allow_media_download=False,
            allow_file_send=False,
            allowed_chat_rules=(),
            allowed_roots=(),
            server_roots_only=True,
            download_subdir="",
            audit_log_path=tmp_path / "audit.jsonl",
        ),
        transcribe=TranscribeConfig(),
        mirror=MirrorConfig(db_path=tmp_path / "mirror.sqlite3"),
        http=HttpConfig(),
        connect_timeout_sec=connect_timeout_sec,
        connection_check_interval_sec=connection_check_interval_sec,
    )


def test_default_client_factory_string_and_session_path(tmp_path: Path) -> None:
    directory = tmp_path / "custom dir"
    acc_str = AccountConfig(
        label="str_acc",
        api_id=12345,
        api_hash="hash123",
        session_string="",  # empty -> fallback check below
        session_path=directory / "my_acc.session",
    )
    with patch("gramgrep.clients.TelegramClient") as mock_tc:
        default_client_factory(acc_str)
        args, kwargs = mock_tc.call_args
        assert args[0] == str(directory / "my_acc")
        assert args[1] == 12345
        assert args[2] == "hash123"
        assert kwargs["flood_sleep_threshold"] == 0

    acc_no_ext = AccountConfig(
        label="no_ext",
        api_id=12345,
        api_hash="hash123",
        session_path=directory / "plain_acc",
    )
    with patch("gramgrep.clients.TelegramClient") as mock_tc:
        default_client_factory(acc_no_ext)
        args, _ = mock_tc.call_args
        assert args[0] == str(directory / "plain_acc")

    acc_session_str = AccountConfig(
        label="from_string",
        api_id=999,
        api_hash="hash999",
        session_string="1BVtsOHw...",
    )
    with (
        patch("gramgrep.clients.StringSession", return_value="FAKE_STR_SESSION") as mock_ss,
        patch("gramgrep.clients.TelegramClient") as mock_tc,
    ):
        default_client_factory(acc_session_str)
        mock_ss.assert_called_once_with("1BVtsOHw...")
        assert mock_tc.call_args[0][0] == "FAKE_STR_SESSION"

    acc_empty = AccountConfig(label="broken", api_id=1, api_hash="h")
    with pytest.raises(ValueError, match="neither session_string nor session_path"):
        default_client_factory(acc_empty)


async def test_pool_start_isolates_failures_and_enforces_expected_username() -> None:
    acc_ok = AccountConfig(
        label="main",
        api_id=1,
        api_hash="h1",
        session_path=Path("/tmp/main.session"),
        expected_username="Alice_Main",  # mixed case -> must match case-insensitively
    )
    acc_mismatch = AccountConfig(
        label="work",
        api_id=2,
        api_hash="h2",
        session_path=Path("/tmp/work.session"),
        expected_username="expected_work",
    )
    acc_timeout = AccountConfig(
        label="slow",
        api_id=3,
        api_hash="h3",
        session_path=Path("/tmp/slow.session"),
    )
    acc_unauth = AccountConfig(
        label="unauth",
        api_id=4,
        api_hash="h4",
        session_path=Path("/tmp/unauth.session"),
    )

    clients = {
        "main": FakeTelethonClient(
            me=SimpleNamespace(
                id=111,
                username="alice_main",
                first_name="Alice",
                last_name="M",
                premium=True,
            )
        ),
        "work": FakeTelethonClient(
            me=SimpleNamespace(
                id=222,
                username="wrong_account",
                first_name="Wrong",
                last_name=None,
                premium=False,
            )
        ),
        "slow": FakeTelethonClient(connect_delay=0.5),
        "unauth": FakeTelethonClient(authorized=False),
    }

    cfg = _make_config(
        (acc_ok, acc_mismatch, acc_timeout, acc_unauth),
        connect_timeout_sec=0.05,
        connection_check_interval_sec=0.0,
    )
    gate = FloodGate()
    pool = ClientPool(cfg, floodgate=gate, client_factory=lambda a: clients[a.label])

    # Must NOT raise even though 3 of 4 accounts fail!
    await pool.start()

    ready = pool.iter_ready_runtimes()
    assert [rt.label for rt in ready] == ["main"]
    assert ready[0].user_id == 111
    assert ready[0].username == "alice_main"
    assert ready[0].name == "Alice M"
    assert ready[0].is_premium is True
    assert ready[0].last_check_utc is not None

    statuses = {s["account"]: s for s in pool.account_statuses()}
    assert statuses["main"]["ready"] is True
    assert statuses["main"]["error"] is None

    assert statuses["work"]["ready"] is False
    assert statuses["work"]["authorized"] is False
    assert statuses["work"]["connected"] is False
    assert statuses["work"]["error"] == "EXPECTED_USERNAME_MISMATCH"
    assert clients["work"].disconnect_calls == 1

    assert statuses["slow"]["ready"] is False
    assert statuses["slow"]["error"] == "CONNECT_TIMEOUT"

    assert statuses["unauth"]["ready"] is False
    assert statuses["unauth"]["authorized"] is False
    assert statuses["unauth"]["error"] == "NOT_AUTHORIZED"

    # Refuses ensure_connected on mismatched and unauthorized accounts.
    with pytest.raises(GramgrepError) as exc_mis:
        await pool.ensure_connected("work")
    assert exc_mis.value.code == "ACCOUNT_UNAVAILABLE"
    assert exc_mis.value.detail["reason"] == "EXPECTED_USERNAME_MISMATCH"
    # Must NOT attempt to reconnect mismatched account!
    assert clients["work"].connect_calls == 1

    with pytest.raises(GramgrepError) as exc_unauth:
        await pool.ensure_connected("unauth")
    assert exc_unauth.value.code == "ACCOUNT_UNAVAILABLE"
    assert exc_unauth.value.detail["reason"] == "NOT_AUTHORIZED"

    await pool.stop()
    assert clients["main"].disconnect_calls == 1


async def test_resolve_account_label_and_ensure_connected_reconnects() -> None:
    acc = AccountConfig(label="primary", api_id=1, api_hash="h", session_path=Path("/tmp/p"))
    client = FakeTelethonClient()
    cfg = _make_config((acc,), default_account="primary")
    pool = ClientPool(cfg, client_factory=lambda _: client)
    await pool.start()

    assert pool.resolve_account_label(None) == "primary"
    assert pool.resolve_account_label("  ") == "primary"
    assert pool.resolve_account_label("PRIMARY") == "primary"

    with pytest.raises(GramgrepError) as exc_info:
        pool.resolve_account_label("ghost")
    assert exc_info.value.code == "UNKNOWN_ACCOUNT"

    # Simulate unexpected connection drop.
    client._connected = False
    assert client.connect_calls == 1

    label, resolved_client, runtime = await pool.ensure_connected(None)
    assert label == "primary"
    assert resolved_client is client
    assert runtime.ready is True
    assert client.connect_calls == 2
    assert client.is_connected() is True

    await pool.stop()


async def test_background_monitor_reconnects_dropped_client_and_stops_cleanly() -> None:
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    client = FakeTelethonClient()
    cfg = _make_config((acc,), connection_check_interval_sec=0.02)
    pool = ClientPool(cfg, client_factory=lambda _: client)

    await pool.start()
    assert client.connect_calls == 1

    # Drop connection and wait for monitor loop to heal it.
    client._connected = False
    await asyncio.sleep(0.08)
    assert client.is_connected() is True
    assert client.connect_calls >= 2

    await pool.stop()
    assert client.is_connected() is False


async def test_register_event_handlers_runs_once_per_ready_client() -> None:
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    client = FakeTelethonClient()
    cfg = _make_config((acc,))
    pool = ClientPool(cfg, client_factory=lambda _: client)

    seen: list[str] = []
    pool.register_event_handlers(lambda rt: seen.append(rt.label))
    await pool.start()
    assert seen == ["main"]

    # Reconnecting the same client instance should not double-attach the callback.
    client._connected = False
    await pool.ensure_connected("main")
    assert seen == ["main"]

    # Registering another callback after start immediately attaches to ready runtimes.
    seen2: list[str] = []
    pool.register_event_handlers(lambda rt: seen2.append(rt.label))
    assert seen2 == ["main"]

    await pool.stop()


async def test_resolve_peer_numeric_alias_username_phone_and_cache() -> None:
    clock = FakeClock(1000.0)
    gate = FloodGate(
        limits={"resolve": RateLimitSpec(max_calls=2, window_sec=60.0)},
        clock=clock,
    )
    chan_entity = SimpleNamespace(id=123456, username="DevNews", title="Dev News")
    boss_entity = SimpleNamespace(id=999, username="theboss", first_name="Boss")
    phone_entity = SimpleNamespace(id=777, username=None, first_name="Ivan")
    me_entity = SimpleNamespace(id=1001, username="alice", first_name="Alice")

    client = FakeTelethonClient(
        entities={
            -100123456: chan_entity,
            999: boss_entity,
            "devnews": chan_entity,
            "DevNews": chan_entity,
            "+79991234567": phone_entity,
            "me": me_entity,
        }
    )
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    cfg = _make_config((acc,))
    pool = ClientPool(
        cfg,
        floodgate=gate,
        client_factory=lambda _: client,
        peer_cache_ttl_sec=300.0,
        clock=clock,
    )
    await pool.start()

    # 1. Numeric int ID and stringified int ID do NOT burn resolve quota and share cache.
    e1 = await pool.resolve_peer(client, "main", -100123456)
    e2 = await pool.resolve_peer(client, "main", "-100123456")
    assert e1 is chan_entity
    assert e2 is chan_entity
    assert client.entity_calls == [-100123456]
    assert gate.snapshot("main", "resolve").remaining == 2

    # Because chan_entity had username="DevNews", resolving "@devnews" or t.me/DevNews hits cache!
    e3 = await pool.resolve_peer(client, "main", "@devnews")
    e4 = await pool.resolve_peer(client, "main", "https://t.me/DevNews/")
    assert e3 is chan_entity
    assert e4 is chan_entity
    assert len(client.entity_calls) == 1
    assert gate.snapshot("main", "resolve").remaining == 2

    # 2. Alias lookup resolves to int ID without consuming resolve quota.
    aliases = {("main", "boss"): 999}
    eb = await pool.resolve_peer(
        client,
        "main",
        "boss",
        alias_lookup=lambda acc_lbl, name: aliases.get((acc_lbl, name)),
    )
    assert eb is boss_entity
    assert client.entity_calls[-1] == 999
    assert gate.snapshot("main", "resolve").remaining == 2

    # 3. Phone number is NOT treated as int ID, consumes 1 resolve slot, then hits cache.
    ep1 = await pool.resolve_peer(client, "main", "+7 (999) 123-45-67")
    ep2 = await pool.resolve_peer(client, "main", "+79991234567")
    assert ep1 is phone_entity
    assert ep2 is phone_entity
    assert client.entity_calls[-1] == "+79991234567"
    assert gate.snapshot("main", "resolve").remaining == 1

    # 4. "self" / "me" resolves Saved Messages without burning resolve quota.
    em = await pool.resolve_peer(client, "main", "self")
    assert em is me_entity
    assert gate.snapshot("main", "resolve").remaining == 1

    # 5. Uncached username resolve consumes the 2nd resolve slot within the same 60s window.
    other_entity = SimpleNamespace(id=555, username="other_user", first_name="Other")
    client._entities["other_user"] = other_entity
    e_other = await pool.resolve_peer(client, "main", "@other_user")
    assert e_other is other_entity
    assert gate.snapshot("main", "resolve").remaining == 0

    # 6. Next uncached username fails fast due to FloodGate exhaustion!
    with pytest.raises(GramgrepError) as exc_rl:
        await pool.resolve_peer(client, "main", "@third_user")
    assert exc_rl.value.code == "RATE_LIMITED"
    assert exc_rl.value.detail == {"category": "resolve", "scope": "category"}

    # 7. TTL expiration forces re-fetch (and advancing 301s also opens the 60s resolve window).
    calls_before = len(client.entity_calls)
    clock.advance(301.0)
    e5 = await pool.resolve_peer(client, "main", "@devnews")
    assert e5 is chan_entity
    assert len(client.entity_calls) == calls_before + 1
    assert gate.snapshot("main", "resolve").remaining == 1

    # 8. clear_peer_cache invalidates entries so next lookup hits get_entity again.
    pool.clear_peer_cache("main")
    calls_before_clear = len(client.entity_calls)
    e6 = await pool.resolve_peer(client, "main", "@devnews")
    assert e6 is chan_entity
    assert len(client.entity_calls) == calls_before_clear + 1
    assert gate.snapshot("main", "resolve").remaining == 0

    await pool.stop()


async def test_resolve_peer_converts_telethon_and_value_errors() -> None:
    gate = FloodGate()
    client = FakeTelethonClient(
        entities={
            "missing": UsernameNotOccupiedError(request=None),
            "valerr": ValueError('No user has "valerr" as username'),
            "flooded": FloodWaitError(request=None, capture=33),
        }
    )
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    pool = ClientPool(_make_config((acc,)), floodgate=gate, client_factory=lambda _: client)
    await pool.start()

    with pytest.raises(GramgrepError) as exc_missing:
        await pool.resolve_peer(client, "main", "@missing")
    assert exc_missing.value.code == "NOT_FOUND"

    with pytest.raises(GramgrepError) as exc_val:
        await pool.resolve_peer(client, "main", "@valerr")
    assert exc_val.value.code == "NOT_FOUND"

    with pytest.raises(GramgrepError) as exc_fw:
        await pool.resolve_peer(client, "main", "@flooded")
    assert exc_fw.value.code == "FLOOD_WAIT"
    assert exc_fw.value.retry_after_sec == pytest.approx(33.0)
    assert gate.snapshot("main", "resolve").retry_after_sec == pytest.approx(33.0, abs=1.0)

    await pool.stop()


def test_unwrap_telethon_error_mappings() -> None:
    clock = FakeClock(500.0)
    gate = FloodGate(clock=clock)

    # FloodWaitError records cooldown in floodgate and maps to FLOOD_WAIT.
    fw_err = unwrap_telethon_error(
        FloodWaitError(request=None, capture=42),
        account="main",
        category="search",
        floodgate=gate,
    )
    assert fw_err.code == "FLOOD_WAIT"
    assert fw_err.retry_after_sec == pytest.approx(42.0)
    assert gate.snapshot("main", "search").retry_after_sec == pytest.approx(42.0)

    # PremiumAccountRequiredError -> PREMIUM_REQUIRED.
    prem_err = unwrap_telethon_error(
        PremiumAccountRequiredError(request=None),
        account="main",
        category="media",
    )
    assert prem_err.code == "PREMIUM_REQUIRED"

    # ChatAdminRequiredError -> PERMISSION_DENIED.
    admin_err = unwrap_telethon_error(
        ChatAdminRequiredError(request=None),
        account="main",
        category="write",
    )
    assert admin_err.code == "PERMISSION_DENIED"
    assert admin_err.detail["rpc_error"] == "ChatAdminRequiredError"

    # UsernameInvalidError & UsernameNotOccupiedError -> NOT_FOUND.
    assert (
        unwrap_telethon_error(UsernameInvalidError(request=None), account="main", category="resolve").code
        == "NOT_FOUND"
    )
    assert (
        unwrap_telethon_error(UsernameNotOccupiedError(request=None), account="main", category="resolve").code
        == "NOT_FOUND"
    )

    # Generic RPCError -> TELEGRAM_RPC_ERROR with code preserved.
    rpc_err = unwrap_telethon_error(
        RPCError(request=None, message="INTERNAL_SERVER_ERROR", code=500),
        account="main",
        category="history",
    )
    assert rpc_err.code == "TELEGRAM_RPC_ERROR"
    assert rpc_err.detail["rpc_code"] == 500

    # asyncio.TimeoutError -> TIMEOUT.
    to_err = unwrap_telethon_error(
        TimeoutError(),
        account="main",
        category="dialogs",
    )
    assert to_err.code == "TIMEOUT"

    # Existing GramgrepError passes through untouched.
    orig = GramgrepError("RATE_LIMITED", "slow down", retry_after_sec=5.0)
    assert unwrap_telethon_error(orig, account="main", category="write") is orig


async def test_resolve_peer_alias_miss_falls_back_to_username_and_invalid_chat() -> None:
    gate = FloodGate()
    target = SimpleNamespace(id=444, username="charlie", first_name="Charlie")
    client = FakeTelethonClient(entities={"charlie": target})
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    pool = ClientPool(_make_config((acc,)), floodgate=gate, client_factory=lambda _: client)
    await pool.start()

    # Alias lookup misses -> falls back to username lookup and consumes 1 resolve slot.
    res = await pool.resolve_peer(
        client,
        "main",
        "charlie",
        alias_lookup=lambda _acc, _name: None,
    )
    assert res is target
    assert gate.snapshot("main", "resolve").remaining == 7

    with pytest.raises(GramgrepError) as exc_empty:
        await pool.resolve_peer(client, "main", "   ")
    assert exc_empty.value.code == "INVALID_CHAT"

    with pytest.raises(GramgrepError) as exc_bool:
        await pool.resolve_peer(client, "main", True)  # type: ignore[arg-type]
    assert exc_bool.value.code == "INVALID_CHAT"

    # get_client returns (label, client) when ready and raises when disconnected.
    lbl, c = pool.get_client("main")
    assert lbl == "main" and c is client
    client._connected = False
    with pytest.raises(GramgrepError) as exc_unavail:
        pool.get_client("main")
    assert exc_unavail.value.code == "ACCOUNT_UNAVAILABLE"

    await pool.stop()


async def test_expected_username_checks_active_collectible_usernames() -> None:
    from telethon.tl import types as tl_types

    acc_active = AccountConfig(
        label="collectible_ok",
        api_id=1,
        api_hash="h1",
        session_path=Path("/tmp/c1"),
        expected_username="Frag_Alias",
    )
    acc_inactive = AccountConfig(
        label="collectible_disabled",
        api_id=2,
        api_hash="h2",
        session_path=Path("/tmp/c2"),
        expected_username="Disabled_Alias",
    )

    clients = {
        "collectible_ok": FakeTelethonClient(
            me=SimpleNamespace(
                id=501,
                username=None,
                usernames=[
                    tl_types.Username(username="old_inactive", active=False),
                    tl_types.Username(username="frag_alias", active=True),
                ],
                first_name="Frag",
                last_name=None,
                premium=True,
            )
        ),
        "collectible_disabled": FakeTelethonClient(
            me=SimpleNamespace(
                id=502,
                username="primary_nick",
                usernames=[
                    tl_types.Username(username="disabled_alias", active=False),
                ],
                first_name="Other",
                last_name=None,
                premium=False,
            )
        ),
    }

    pool = ClientPool(
        _make_config((acc_active, acc_inactive)),
        client_factory=lambda a: clients[a.label],
    )
    await pool.start()

    statuses = {s["account"]: s for s in pool.account_statuses()}
    assert statuses["collectible_ok"]["ready"] is True
    assert statuses["collectible_ok"]["username"] == "frag_alias"
    assert statuses["collectible_disabled"]["ready"] is False
    assert statuses["collectible_disabled"]["error"] == "EXPECTED_USERNAME_MISMATCH"
    await pool.stop()


async def test_late_account_recovery_invokes_registered_event_handlers_once() -> None:
    acc = AccountConfig(label="flaky", api_id=1, api_hash="h", session_path=Path("/tmp/f"))
    client = FakeTelethonClient(connect_error=RuntimeError("network down"))
    cfg = _make_config((acc,), connection_check_interval_sec=0.02)
    pool = ClientPool(cfg, client_factory=lambda _: client)

    attached: list[str] = []
    pool.register_event_handlers(lambda rt: attached.append(rt.label))

    await pool.start()
    assert attached == []
    assert pool.iter_ready_runtimes() == []

    # Network heals; monitor loop recovers the account and attaches handlers automatically.
    client._connect_error = None
    for _ in range(40):
        if attached:
            break
        await asyncio.sleep(0.01)

    assert attached == ["flaky"]
    # Subsequent ensure_connected must not double-attach.
    await pool.ensure_connected("flaky")
    assert attached == ["flaky"]
    await pool.stop()


async def test_warm_peer_and_username_lookup_avoid_resolve_floodgate_quota() -> None:
    from datetime import datetime

    from telethon.tl import types as tl_types

    gate = FloodGate(limits={"resolve": RateLimitSpec(max_calls=1, window_sec=60.0)})
    chan = tl_types.Channel(
        id=123456,
        title="Warmed Channel",
        photo=tl_types.ChatPhotoEmpty(),
        date=datetime.now(UTC),
        username="warmchan",
    )
    mirror_entity = SimpleNamespace(id=-100987654, username="mirrorchat", title="Mirror Chat")
    fallback_entity = SimpleNamespace(id=333, username="colduser", first_name="Cold")

    client = FakeTelethonClient(
        entities={
            -100987654: mirror_entity,
            "colduser": fallback_entity,
        }
    )
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    pool = ClientPool(_make_config((acc,)), floodgate=gate, client_factory=lambda _: client)
    await pool.start()

    # 1. warm_peer caches by marked peer ID (-1000000123456) and username without any RPC or resolve quota.
    pool.warm_peer("main", chan)
    assert await pool.resolve_peer(client, "main", "@warmchan") is chan
    assert await pool.resolve_peer(client, "main", -1000000123456) is chan
    assert client.entity_calls == []
    assert gate.snapshot("main", "resolve").remaining == 1

    # 2. Cold username resolved via username_lookup -> chat_id skips FloodGate "resolve" slot.
    got_mirror = await pool.resolve_peer(
        client,
        "main",
        "@MirrorChat",
        username_lookup=lambda acc_lbl, uname: (
            -100987654 if (acc_lbl, uname) == ("main", "mirrorchat") else None
        ),
    )
    assert got_mirror is mirror_entity
    assert client.entity_calls == [-100987654]
    assert gate.snapshot("main", "resolve").remaining == 1

    # 3. If username_lookup returns a chat_id missing from local Telethon session cache, falls back to username RPC.
    got_cold = await pool.resolve_peer(
        client,
        "main",
        "@colduser",
        username_lookup=lambda _acc, _uname: 99999999,  # not in client._entities -> NOT_FOUND
    )
    assert got_cold is fallback_entity
    assert client.entity_calls[-2:] == [99999999, "colduser"]
    assert gate.snapshot("main", "resolve").remaining == 0

    await pool.stop()


def test_unwrap_telethon_error_handles_flood_premium_wait() -> None:
    import telethon.errors as te

    clock = FakeClock(500.0)
    gate = FloodGate(clock=clock)

    real_exc = te.FloodPremiumWaitError(request=None, capture=27)
    err = unwrap_telethon_error(real_exc, account="main", category="media", floodgate=gate)
    assert err.code == "FLOOD_WAIT"
    assert err.retry_after_sec == pytest.approx(27.0)
    assert err.detail["rpc_error"] == "FloodPremiumWaitError"
    assert gate.snapshot("main", "media").retry_after_sec == pytest.approx(27.0)

    class _FakeFloodPremium(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__("premium wait")
            self.seconds = seconds

    _FakeFloodPremium.__name__ = "FloodPremiumWaitError"
    err2 = unwrap_telethon_error(_FakeFloodPremium(45), account="work", category="write", floodgate=gate)
    assert err2.code == "FLOOD_WAIT"
    assert err2.retry_after_sec == pytest.approx(45.0)
    assert gate.snapshot("work", "write").retry_after_sec == pytest.approx(45.0)


def test_extract_notify_entry_preserves_epoch_zero_and_converts_datetimes() -> None:
    from datetime import datetime

    from telethon.tl import types as tl_types

    assert _extract_notify_entry(None) == {"silent": None, "mute_until": None}

    # Epoch 0 (int and datetime) MUST stay 0.0 (never None)
    e_zero_int = _extract_notify_entry(SimpleNamespace(silent=False, mute_until=0))
    assert e_zero_int == {"silent": False, "mute_until": 0.0}
    assert e_zero_int["mute_until"] is not None

    e_zero_dt = _extract_notify_entry(
        tl_types.PeerNotifySettings(
            silent=True,
            mute_until=datetime(1970, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
    )
    assert e_zero_dt == {"silent": True, "mute_until": 0.0}

    future_dt = datetime(2027, 6, 15, 12, 0, 0, tzinfo=UTC)
    e_future = _extract_notify_entry(tl_types.PeerNotifySettings(silent=None, mute_until=future_dt))
    assert e_future == {"silent": None, "mute_until": future_dt.timestamp()}

    # Naive datetime treated as UTC
    naive_dt = datetime(2027, 6, 15, 12, 0, 0)
    assert _extract_notify_entry(SimpleNamespace(silent=False, mute_until=naive_dt)) == {
        "silent": False,
        "mute_until": future_dt.timestamp(),
    }


async def test_notify_defaults_refresh_status_dict_and_utc_timestamp_format() -> None:
    import re
    from datetime import datetime

    from telethon.tl import functions
    from telethon.tl import types as tl_types

    class CallableFakeClient(FakeTelethonClient):
        def __init__(self, notify_map: dict[type, Any], **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._notify_map = notify_map
            self.rpc_calls: list[Any] = []

        async def __call__(self, request: Any) -> Any:
            self.rpc_calls.append(request)
            if isinstance(request, functions.account.GetNotifySettingsRequest):
                return self._notify_map.get(type(request.peer))
            raise NotImplementedError(type(request).__name__)

    mute_dt = datetime(2030, 1, 1, 0, 0, 0, tzinfo=UTC)
    c_personal = CallableFakeClient(
        notify_map={
            tl_types.InputNotifyUsers: tl_types.PeerNotifySettings(
                silent=False,
                mute_until=datetime(1970, 1, 1, tzinfo=UTC),
            ),
            tl_types.InputNotifyChats: tl_types.PeerNotifySettings(
                silent=True,
                mute_until=mute_dt,
            ),
            tl_types.InputNotifyBroadcasts: tl_types.PeerNotifySettings(
                silent=None,
                mute_until=None,
            ),
        },
        me=SimpleNamespace(id=101, username="ivan", first_name="Ivan", last_name=None, premium=True),
    )
    # Plain non-callable client must return empty notify_defaults cleanly without failing
    c_agency = FakeTelethonClient(
        me=SimpleNamespace(id=202, username="agency", first_name="Agency", last_name=None, premium=False)
    )

    acc_agency = AccountConfig(label="agency", api_id=1, api_hash="h", session_path=Path("/tmp/a"))
    acc_personal = AccountConfig(label="personal", api_id=1, api_hash="h", session_path=Path("/tmp/p"))
    cfg = _make_config((acc_agency, acc_personal), default_account="personal")
    clients = {"agency": c_agency, "personal": c_personal}
    pool = ClientPool(cfg, client_factory=lambda a: clients[a.label])

    await pool.start()

    # Connected account automatically refreshed notify_defaults via GetNotifySettingsRequest
    assert len(c_personal.rpc_calls) == 3
    defaults = pool.get_notify_defaults("personal")
    assert defaults == {
        "users": {"silent": False, "mute_until": 0.0},
        "chats": {"silent": True, "mute_until": mute_dt.timestamp()},
        "broadcasts": {"silent": None, "mute_until": None},
    }
    assert pool.get_notify_defaults("agency") == {}
    assert await pool.refresh_notify_defaults("agency") == {}

    # update_notify_default mutates cached state (preserving 0.0)
    pool.update_notify_default("personal", "broadcasts", True, 0)
    assert pool.get_notify_defaults("personal")["broadcasts"] == {"silent": True, "mute_until": 0.0}

    # account_statuses includes is_default, notify_defaults, and %Y-%m-%dT%H:%M:%SZ timestamp
    statuses = {s["account"]: s for s in pool.account_statuses()}
    assert statuses["personal"]["is_default"] is True
    assert statuses["agency"]["is_default"] is False
    assert statuses["personal"]["notify_defaults"]["chats"]["silent"] is True
    assert statuses["agency"]["notify_defaults"] == {}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", statuses["personal"]["last_check_utc"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", statuses["agency"]["last_check_utc"])

    await pool.stop()


async def test_resolve_peer_tme_links_and_bare_title_rejection() -> None:
    clock = FakeClock(2000.0)
    gate = FloodGate(
        limits={"resolve": RateLimitSpec(max_calls=2, window_sec=60.0)},
        clock=clock,
    )
    priv_chan = SimpleNamespace(id=1234567890, title="Private Channel", username=None)
    pub_chan = SimpleNamespace(id=999888, title="Dev News", username="DevNews")
    aliased_chat = SimpleNamespace(id=-1005556667778, title="Команда42", username=None)

    client = FakeTelethonClient(
        entities={
            -1001234567890: priv_chan,
            "DevNews": pub_chan,
            -1005556667778: aliased_chat,
        }
    )
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=Path("/tmp/m"))
    pool = ClientPool(
        _make_config((acc,)),
        floodgate=gate,
        client_factory=lambda _: client,
        peer_cache_ttl_sec=300.0,
        clock=clock,
    )
    await pool.start()

    # 1. t.me/c/<channel_id> and t.me/c/<channel_id>/<msg_id> convert to -100<id> without burning resolve quota
    e1 = await pool.resolve_peer(client, "main", "t.me/c/1234567890")
    e2 = await pool.resolve_peer(client, "main", "https://t.me/c/1234567890/42")
    e3 = await pool.resolve_peer(client, "main", "https://t.me/c/1234567890/10/42?single")
    assert e1 is priv_chan
    assert e2 is priv_chan
    assert e3 is priv_chan
    assert client.entity_calls == [-1001234567890]
    assert gate.snapshot("main", "resolve").remaining == 2

    # 2. Bare non-username chat titles (Russian, spaces, slash, too short) fail fast BEFORE FloodGate or get_entity
    for bad_title in ("Команда42", "Work Chat", "Team / Dev", "ab", "123abc", "@"):
        with pytest.raises(GramgrepError) as exc_info:
            await pool.resolve_peer(client, "main", bad_title)
        assert exc_info.value.code == "INVALID_CHAT"
        assert "chats or sql" in exc_info.value.message
    assert client.entity_calls == [-1001234567890]
    assert gate.snapshot("main", "resolve").remaining == 2

    # 3. A Cyrillic title that IS a registered alias still resolves cleanly via alias_lookup
    e_alias = await pool.resolve_peer(
        client,
        "main",
        "Команда42",
        alias_lookup=lambda _acc, name: -1005556667778 if name == "Команда42" else None,
    )
    assert e_alias is aliased_chat
    assert gate.snapshot("main", "resolve").remaining == 2

    # 4. t.me/<username>/<msg_id> extracts <username> and caches it
    e_pub = await pool.resolve_peer(client, "main", "https://t.me/DevNews/42")
    e_pub2 = await pool.resolve_peer(client, "main", "t.me/DevNews/10/99")
    assert e_pub is pub_chan
    assert e_pub2 is pub_chan
    assert client.entity_calls[-1] == "DevNews"
    assert gate.snapshot("main", "resolve").remaining == 1

    await pool.stop()
