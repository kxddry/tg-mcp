"""Comprehensive tests for persistent webhook watches (gramgrep.webhooks and gramgrep.tools.watch_tools)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telethon.tl import types

from gramgrep.audit import AuditLogger
from gramgrep.config import (
    ALL_TOOLS,
    AccountConfig,
    AppConfig,
    HttpConfig,
    MirrorConfig,
    SecurityConfig,
    TranscribeConfig,
)
from gramgrep.event_bus import EventBus
from gramgrep.floodgate import FloodGate
from gramgrep.models import CallTimer, EventRecord, GramgrepError
from gramgrep.security import ChatAccessPolicy, PathSandbox
from gramgrep.tools.context import AppContext
from gramgrep.tools.watch_tools import tg_watch_impl
from gramgrep.webhooks import (
    WatchStore,
    WebhookConfig,
    WebhookDispatcher,
    public_watch_view,
    redact_webhook_url,
    validate_webhook_url,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_event(
    *,
    seq: int = 1,
    account: str = "personal",
    kind: str = "new",
    chat_id: int = 1001,
    chat_type: str = "user",
    chat_title: str = "Alice",
    chat_username: str | None = "alice",
    msg_id: int = 10,
    sender_id: int | None = 5001,
    sender_name: str = "Alice",
    sender_username: str | None = "alice",
    out: bool = False,
    topic_id: int | None = None,
    reply_to_id: int | None = None,
    text: str = "hello",
    media_type: str | None = None,
) -> EventRecord:
    return EventRecord(
        seq=seq,
        account=account,
        kind=kind,
        chat_id=chat_id,
        chat_type=chat_type,
        chat_title=chat_title,
        chat_username=chat_username,
        msg_id=msg_id,
        date_utc="2026-12-15T00:00:00Z",
        sender_id=sender_id,
        sender_name=sender_name,
        sender_username=sender_username,
        out=out,
        topic_id=topic_id,
        reply_to_id=reply_to_id,
        text=text,
        media_type=media_type,
    )


async def _wait_for(predicate: Any, *, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


class _FakePool:
    def __init__(self, peers: dict[Any, Any] | None = None) -> None:
        self._peers = peers or {}

    def resolve_account_label(self, account: str | None) -> str:
        if not account:
            return "personal"
        label = account.strip().lower()
        if label not in {"personal", "agency"}:
            raise GramgrepError("UNKNOWN_ACCOUNT", f"Unknown account '{account}'.")
        return label

    async def ensure_connected(self, account: str | None = None) -> tuple[str, Any, Any]:
        return self.resolve_account_label(account), object(), None

    async def resolve_peer(
        self,
        _client: Any,
        _account: str,
        chat: int | str,
        **_kwargs: Any,
    ) -> Any:
        key = chat.strip().lstrip("@").lower() if isinstance(chat, str) else chat
        if key in self._peers:
            return self._peers[key]
        if chat in self._peers:
            return self._peers[chat]
        raise GramgrepError("NOT_FOUND", f"Peer '{chat}' not found.")


def _make_ctx(
    tmp_path: Path,
    *,
    dispatcher: WebhookDispatcher | None = None,
    allowed_chat_rules: tuple[str, ...] = (),
    peers: dict[Any, Any] | None = None,
) -> AppContext:
    cfg = AppConfig(
        accounts=(AccountConfig(label="personal", api_id=1, api_hash="hash"),),
        default_account="personal",
        security=SecurityConfig(
            exposed_tools=ALL_TOOLS,
            allow_media_download=True,
            allow_file_send=True,
            allowed_chat_rules=allowed_chat_rules,
            allowed_roots=(tmp_path,),
            server_roots_only=True,
            download_subdir="",
            audit_log_path=tmp_path / "audit.jsonl",
        ),
        transcribe=TranscribeConfig(),
        mirror=MirrorConfig(db_path=tmp_path / "mirror.sqlite3"),
        http=HttpConfig(),
    )
    audit = dispatcher._audit if dispatcher is not None else AuditLogger(tmp_path / "audit.jsonl")
    policy = dispatcher._policy if dispatcher is not None else ChatAccessPolicy(allowed_chat_rules)
    ctx = AppContext(
        config=cfg,
        pool=_FakePool(peers),
        mirror=None,
        syncer=None,
        bus=EventBus(),
        floodgate=FloodGate(),
        policy=policy,
        sandbox=PathSandbox((tmp_path,)),
        audit=audit,
    )
    if dispatcher is not None:
        ctx.__dict__["webhooks"] = dispatcher
    return ctx


# ---------------------------------------------------------------------------
# 1. SSRF validation & URL redaction
# ---------------------------------------------------------------------------


def test_validate_webhook_url_allows_loopback_and_allowlisted_https(tmp_path: Path) -> None:
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    assert validate_webhook_url("http://127.0.0.1:3773/webhooks/abc", cfg) == (
        "http://127.0.0.1:3773/webhooks/abc"
    )
    assert (
        validate_webhook_url(
            "http://localhost:8765/hook",
            cfg,
            resolver=lambda _h: ["127.0.0.1"],
        )
        == "http://localhost:8765/hook"
    )
    assert validate_webhook_url("http://[::1]:8765/hook", cfg) == "http://[::1]:8765/hook"
    assert validate_webhook_url("https://127.0.0.1/hook", cfg) == "https://127.0.0.1/hook"

    cfg_pub = WebhookConfig(
        db_path=tmp_path / "watches.sqlite3",
        allowed_hosts=("127.0.0.1:8765", "*.example.com", "10.0.0.5"),
    )
    assert validate_webhook_url("http://127.0.0.1:8765/hook", cfg_pub) == "http://127.0.0.1:8765/hook"
    assert (
        validate_webhook_url(
            "https://hooks.example.com/v1/tg",
            cfg_pub,
            resolver=lambda _h: ["93.184.216.34"],
        )
        == "https://hooks.example.com/v1/tg"
    )
    # Explicitly allowlisted RFC1918 IP over HTTPS is permitted
    assert validate_webhook_url("https://10.0.0.5:8443/hook", cfg_pub) == "https://10.0.0.5:8443/hook"


@pytest.mark.parametrize(
    "bad_url,allowed_hosts,resolver_ips",
    [
        # Cloud metadata IP blocked by default AND even with wildcard "*"
        ("http://169.254.169.254/latest/meta-data", ("127.0.0.1", "localhost", "::1"), None),
        ("https://169.254.169.254/latest/meta-data", ("*",), None),
        # IPv6 link-local & IPv4-mapped IPv6 metadata bypass
        ("https://[fe80::1]/hook", ("*",), None),
        ("https://[::ffff:169.254.169.254]/latest/meta-data", ("*",), None),
        # Unspecified and multicast
        ("https://0.0.0.0/hook", ("*",), None),
        ("https://224.0.0.1/hook", ("*",), None),
        # Non-http/https schemes
        ("file:///etc/passwd", ("127.0.0.1", "localhost", "::1", "*"), None),
        ("ftp://127.0.0.1/hook", ("127.0.0.1",), None),
        ("gopher://127.0.0.1:80/x", ("127.0.0.1",), None),
        ("javascript:alert(1)", ("*",), None),
        # Non-loopback HTTP forbidden even when host is allowlisted
        ("http://hooks.example.com/hook", ("hooks.example.com",), ["93.184.216.34"]),
        ("http://10.0.0.5/hook", ("10.0.0.5",), None),
        # Disallowed host
        ("https://evil.org/hook", ("127.0.0.1", "localhost", "::1"), ["93.184.216.34"]),
        # Port mismatch on host:port allowlist
        ("http://127.0.0.1:9999/hook", ("127.0.0.1:8765",), None),
        # Wildcard suffix must not match bare apex or unrelated suffix
        ("https://example.com/hook", ("*.example.com",), ["93.184.216.34"]),
        ("https://notexample.com/hook", ("*.example.com",), ["93.184.216.34"]),
        # DNS resolving to private / loopback / metadata / ULA / CGNAT IPs
        ("https://rebind.example.com/hook", ("*.example.com",), ["10.0.0.1"]),
        ("https://hooks.example.com/hook", ("hooks.example.com",), ["192.168.1.50"]),
        ("https://hooks.example.com/hook", ("hooks.example.com",), ["172.16.0.10"]),
        ("https://hooks.example.com/hook", ("hooks.example.com",), ["fc00::1"]),
        ("https://hooks.example.com/hook", ("hooks.example.com",), ["100.64.0.1"]),
        ("https://hooks.example.com/hook", ("hooks.example.com", "127.0.0.1"), ["127.0.0.1"]),
        ("https://hooks.example.com/hook", ("hooks.example.com",), ["169.254.169.254"]),
        # Embedded credentials
        ("http://user:pass@127.0.0.1:8765/hook", ("127.0.0.1",), None),
        ("http://@127.0.0.1:8765/hook", ("127.0.0.1",), None),
        # Whitespace / missing host
        ("http:///just-a-path", ("127.0.0.1",), None),
        ("http://127.0.0.1/hook\r\nX-Injected: 1", ("127.0.0.1",), None),
    ],
)
def test_validate_webhook_url_ssrf_blocks(
    tmp_path: Path,
    bad_url: str,
    allowed_hosts: tuple[str, ...],
    resolver_ips: list[str] | None,
) -> None:
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3", allowed_hosts=allowed_hosts)
    resolver = (lambda _h: resolver_ips) if resolver_ips is not None else None
    with pytest.raises(GramgrepError):
        validate_webhook_url(bad_url, cfg, resolver=resolver)


def test_validate_webhook_url_disallows_http_loopback_when_disabled(tmp_path: Path) -> None:
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3", allow_http_loopback=False)
    with pytest.raises(GramgrepError):
        validate_webhook_url("http://127.0.0.1:8765/hook", cfg)
    assert validate_webhook_url("https://127.0.0.1:8765/hook", cfg) == "https://127.0.0.1:8765/hook"


def test_redact_webhook_url() -> None:
    assert (
        redact_webhook_url("http://127.0.0.1:3773/webhooks/wh_secret_token_99999?key=abc#frag")
        == "http://127.0.0.1:3773/***"
    )
    assert (
        redact_webhook_url("https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXX")
        == "https://hooks.slack.com/***"
    )
    assert redact_webhook_url("http://127.0.0.1:8765/hook?token=secret") == "http://127.0.0.1:8765/***"
    assert (
        redact_webhook_url("http://user:pass@[::1]:8765/api/very_secret_segment_123")
        == "http://[::1]:8765/***"
    )


# ---------------------------------------------------------------------------
# 2. WatchStore persistence & validation
# ---------------------------------------------------------------------------


def test_watch_store_persistence_and_redaction(tmp_path: Path) -> None:
    db_path = tmp_path / "watches.sqlite3"
    store = WatchStore(db_path)

    if os.name == "posix":
        assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    created = store.create_watch(
        webhook_url="http://127.0.0.1:3773/webhooks/super_secret_path_token?auth=xyz",
        name="Client Reply Watch",
        account="personal",
        chat_id=-100123456,
        topic_id=42,
        sender_id=777,
        direction="incoming",
        contains="/invoice #\\d+/",
        settle_sec=999.0,  # clamped to 120.0
        one_shot=True,
        ttl_sec=3600,
        hmac_secret="top-secret-hmac",
    )
    assert len(created["id"]) == 12
    assert created["kinds"] == ["new"]
    assert created["settle_sec"] == 120.0
    assert created["expires_at"] is not None

    view = public_watch_view(created)
    assert "webhook_url" not in view
    assert "hmac_secret" not in view
    assert view["kinds"] == ["new"]
    assert view["has_secret"] is True
    assert view["webhook_url_redacted"] == "http://127.0.0.1:3773/***"
    assert "super_secret_path_token" not in json.dumps(view)
    assert "top-secret-hmac" not in json.dumps(view)

    store.close()

    # Reopen from disk and confirm full persistence
    store2 = WatchStore(db_path)
    fetched = store2.get_watch(created["id"])
    assert fetched is not None
    assert fetched["name"] == "Client Reply Watch"
    assert fetched["chat_id"] == -100123456
    assert fetched["topic_id"] == 42
    assert fetched["sender_id"] == 777
    assert fetched["hmac_secret"] == "top-secret-hmac"
    assert store2.stats()["active"] == 1

    # Enforce max_watches
    with pytest.raises(GramgrepError) as exc_info:
        store2.create_watch(webhook_url="http://127.0.0.1:3773/hook", max_watches=1)
    assert exc_info.value.code == "MAX_WATCHES_REACHED"

    # Reject overly long contains and catastrophic regex
    with pytest.raises(GramgrepError):
        store2.create_watch(webhook_url="http://127.0.0.1:3773/hook", contains="a" * 201)
    with pytest.raises(GramgrepError):
        store2.create_watch(webhook_url="http://127.0.0.1:3773/hook", contains="/(a+)+/")

    assert store2.delete_watch(created["id"]) is True
    assert store2.delete_watch(created["id"]) is False
    store2.close()


# ---------------------------------------------------------------------------
# 3. WebhookDispatcher: burst coalescing, one_shot, filters, TTL, HMAC, retries, policy
# ---------------------------------------------------------------------------


async def test_dispatcher_burst_coalescing_and_hmac_signature(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    policy = ChatAccessPolicy(())
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3", retry_delays_sec=(0.01, 0.01))

    captured: list[tuple[httpx.Request, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append((request, request.content))
        return httpx.Response(200, json={"ok": True})

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=policy,
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_handler),
            follow_redirects=False,
        ),
    )
    await dispatcher.start()

    secret = "whsec_very_secret_signing_key"
    watch = store.create_watch(
        webhook_url="http://127.0.0.1:3773/webhooks/secret_token_999?sig=hidden",
        name="Burst Watch",
        account="personal",
        chat_id=1001,
        settle_sec=0.06,
        one_shot=True,
        hmac_secret=secret,
    )

    for idx in range(1, 6):
        await dispatcher.on_event(_make_event(seq=idx, msg_id=100 + idx, text=f"part {idx}", chat_id=1001))
        await asyncio.sleep(0.01)

    await _wait_for(lambda: len(captured) == 1)
    # Give extra time to ensure no duplicate second request arrives
    await asyncio.sleep(0.1)
    assert len(captured) == 1

    req, raw_body = captured[0]
    payload = json.loads(raw_body.decode("utf-8"))
    assert payload["event"] == "telegram.messages"
    assert payload["watch_id"] == watch["id"]
    assert payload["watch_name"] == "Burst Watch"
    assert payload["account"] == "personal"
    assert payload["chat_id"] == 1001
    assert payload["chat_title"] == "Alice"
    assert payload["chat_username"] == "alice"
    assert payload["one_shot"] is True
    assert payload["coalesce_key"] == f"tg:{watch['id']}:personal:1001"
    assert payload["replay_key"] == f"tg:{watch['id']}:personal:1001:105"
    assert payload["message_count"] == 5
    assert [m["msg_id"] for m in payload["messages"]] == [101, 102, 103, 104, 105]
    assert [m["text"] for m in payload["messages"]] == ["part 1", "part 2", "part 3", "part 4", "part 5"]
    assert payload["sent_at"].endswith("Z")

    # Verify HMAC-SHA256 signature headers match exact transmitted bytes
    expected_sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    assert req.headers["X-GRAMGREP-Signature"] == expected_sig
    assert req.headers["X-Webhook-Signature"] == expected_sig
    assert req.headers["X-GRAMGREP-Event"] == "telegram.messages"
    assert req.headers["X-GRAMGREP-Watch-Id"] == watch["id"]
    assert req.headers["X-GRAMGREP-Replay-Key"] == payload["replay_key"]

    # one_shot=True auto-disabled after firing
    updated = store.get_watch(watch["id"])
    assert updated is not None
    assert updated["enabled"] is False
    assert updated["fired_count"] == 1
    assert updated["last_fired_at"] is not None
    assert updated["last_error"] is None

    # Subsequent event must NOT fire disabled one_shot watch
    await dispatcher.on_event(_make_event(seq=6, msg_id=106, text="part 6", chat_id=1001))
    await asyncio.sleep(0.1)
    assert len(captured) == 1

    # Confirm audit log never leaked secret or raw token
    audit_text = audit.path.read_text(encoding="utf-8")
    assert secret not in audit_text
    assert "secret_token_999" not in audit_text
    assert "sig=hidden" not in audit_text
    assert ":3773/***" in audit_text

    await dispatcher.stop()
    store.close()


async def test_dispatcher_max_wait_cap_flushes_continuous_stream(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")

    fake_now = [100.0]
    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        clock=lambda: fake_now[0],
    )
    store.create_watch(
        webhook_url="http://127.0.0.1:3773/hook",
        chat_id=1001,
        settle_sec=10.0,  # max_wait = max(30.0, 40.0) = 40.0s
        one_shot=False,
    )

    await dispatcher.on_event(_make_event(seq=1, msg_id=1, text="m1"))
    fake_now[0] = 141.0  # past max_wait cap!
    await dispatcher.on_event(_make_event(seq=2, msg_id=2, text="m2"))

    await _wait_for(lambda: len(deliveries) == 1)
    assert deliveries[0]["message_count"] == 2

    await dispatcher.stop()
    store.close()


async def test_dispatcher_recurring_direction_contains_and_ttl(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )

    # 1. Recurring incoming substring watch
    w_sub = store.create_watch(
        webhook_url="http://127.0.0.1:3773/sub",
        name="sub",
        direction="incoming",
        contains="urgent",
        settle_sec=0.0,
        one_shot=False,
    )
    # 2. Recurring regex watch
    w_rx = store.create_watch(
        webhook_url="http://127.0.0.1:3773/rx",
        name="rx",
        direction="incoming",
        contains="/order #\\d+/",
        settle_sec=0.0,
        one_shot=False,
    )
    # 3. Expired watch (past expires_at)
    past_iso = (datetime.now(UTC) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.create_watch(
        webhook_url="http://127.0.0.1:3773/expired",
        name="expired",
        settle_sec=0.0,
        expires_at=past_iso,
    )

    # Outgoing message should be ignored by direction="incoming"
    await dispatcher.on_event(_make_event(seq=1, msg_id=1, out=True, text="URGENT Order #77"))
    # Edit event should be ignored (only kind="new")
    await dispatcher.on_event(_make_event(seq=2, msg_id=2, kind="edit", text="URGENT Order #77"))
    await asyncio.sleep(0.05)
    assert len(deliveries) == 0

    # Incoming substring match (case-insensitive)
    await dispatcher.on_event(_make_event(seq=3, msg_id=3, out=False, text="Very URGENT issue"))
    await _wait_for(lambda: len(deliveries) == 1)
    assert deliveries[0]["watch_id"] == w_sub["id"]

    # Incoming regex match
    await dispatcher.on_event(_make_event(seq=4, msg_id=4, out=False, text="Please check Order #420"))
    await _wait_for(lambda: len(deliveries) == 2)
    assert deliveries[1]["watch_id"] == w_rx["id"]

    # Second hit on recurring watch proves one_shot=False stays enabled
    await dispatcher.on_event(_make_event(seq=5, msg_id=5, out=False, text="another urgent ping"))
    await _wait_for(lambda: len(deliveries) == 3)
    assert deliveries[2]["watch_id"] == w_sub["id"]
    w_sub_after = store.get_watch(w_sub["id"])
    assert w_sub_after is not None
    assert w_sub_after["enabled"] is True
    assert w_sub_after["fired_count"] == 2

    # Expired watch never fired and is cleaned by purge_expired
    assert store.purge_expired() == 1
    assert store.purge_expired() == 0

    await dispatcher.stop()
    store.close()


async def test_dispatcher_retries_503_then_succeeds_and_keeps_enabled_on_failure(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(
        db_path=tmp_path / "watches.sqlite3",
        max_retries=3,
        retry_delays_sec=(0.01, 0.01, 0.01),
    )

    attempts_ok = 0

    def _flaky_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts_ok
        attempts_ok += 1
        if attempts_ok < 3:
            return httpx.Response(503)
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_flaky_handler)),
    )

    w1 = store.create_watch(
        webhook_url="http://127.0.0.1:3773/flaky",
        chat_id=1001,
        settle_sec=0.0,
        one_shot=True,
    )
    await dispatcher.on_event(_make_event(seq=1, msg_id=1, chat_id=1001))
    await _wait_for(lambda: (w := store.get_watch(w1["id"])) is not None and w["fired_count"] == 1)
    assert attempts_ok == 3
    w1_after = store.get_watch(w1["id"])
    assert w1_after is not None
    assert w1_after["enabled"] is False
    assert w1_after["last_error"] is None
    await dispatcher.stop()

    # Permanent failure: watch stays enabled and records last_error
    fail_attempts = 0

    def _always_fail(_request: httpx.Request) -> httpx.Response:
        nonlocal fail_attempts
        fail_attempts += 1
        return httpx.Response(502)

    dispatcher2 = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_always_fail)),
    )
    w2 = store.create_watch(
        webhook_url="http://127.0.0.1:3773/down",
        chat_id=2002,
        settle_sec=0.0,
        one_shot=True,
    )
    await dispatcher2.on_event(_make_event(seq=2, msg_id=2, chat_id=2002))
    await _wait_for(lambda: (w := store.get_watch(w2["id"])) is not None and w["last_error"] is not None)
    assert fail_attempts == 3
    w2_after = store.get_watch(w2["id"])
    assert w2_after is not None
    assert w2_after["enabled"] is True
    assert w2_after["fired_count"] == 0
    assert "502" in str(w2_after["last_error"])

    await dispatcher2.stop()

    # 429 and network ConnectError retry -> succeed; 400 and 302 do NOT retry
    retry_429_calls = 0

    def _429_and_connect_err(_request: httpx.Request) -> httpx.Response:
        nonlocal retry_429_calls
        retry_429_calls += 1
        if retry_429_calls == 1:
            raise httpx.ConnectError("connection refused")
        if retry_429_calls == 2:
            return httpx.Response(429)
        return httpx.Response(202)

    dispatcher3 = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_429_and_connect_err)),
    )
    w3 = store.create_watch(
        webhook_url="http://127.0.0.1:3773/retry429",
        chat_id=3003,
        settle_sec=0.0,
        one_shot=True,
    )
    await dispatcher3.on_event(_make_event(seq=3, msg_id=3, chat_id=3003))
    await _wait_for(lambda: (w := store.get_watch(w3["id"])) is not None and w["fired_count"] == 1)
    assert retry_429_calls == 3
    await dispatcher3.stop()

    no_retry_calls = 0

    def _bad_req(_request: httpx.Request) -> httpx.Response:
        nonlocal no_retry_calls
        no_retry_calls += 1
        return httpx.Response(400)

    dispatcher4 = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_bad_req)),
    )
    w4 = store.create_watch(
        webhook_url="http://127.0.0.1:3773/badreq",
        chat_id=4004,
        settle_sec=0.0,
        one_shot=True,
    )
    res_400 = await dispatcher4.send_test(w4["id"])
    assert res_400["delivered"] is False
    assert res_400["status_code"] == 400
    assert res_400["attempts"] == 1
    assert no_retry_calls == 1
    await dispatcher4.stop()

    store.close()


async def test_dispatcher_enforces_chat_and_topic_access_policy(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    policy = ChatAccessPolicy(("-100555:42",))
    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=policy,
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    store.create_watch(webhook_url="http://127.0.0.1:3773/hook", settle_sec=0.0, one_shot=False)

    # Disallowed chat -> ignored
    await dispatcher.on_event(_make_event(seq=1, chat_id=9999, chat_username="other", topic_id=42))
    # Allowed chat, wrong topic -> ignored
    await dispatcher.on_event(_make_event(seq=2, chat_id=-100555, chat_username=None, topic_id=99))
    # Allowed chat, no topic -> ignored
    await dispatcher.on_event(_make_event(seq=3, chat_id=-100555, chat_username=None, topic_id=None))
    await asyncio.sleep(0.05)
    assert len(deliveries) == 0

    # Allowed chat AND allowed topic -> delivered
    await dispatcher.on_event(_make_event(seq=4, chat_id=-100555, chat_username=None, topic_id=42))
    await _wait_for(lambda: len(deliveries) == 1)
    assert deliveries[0]["chat_id"] == -100555
    assert deliveries[0]["topic_id"] == 42

    await dispatcher.stop()
    store.close()


async def test_dispatcher_stop_cancels_pending_debounce_timers(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    deliveries: list[Any] = []

    def _handler(_request: httpx.Request) -> httpx.Response:
        deliveries.append(True)
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    store.create_watch(webhook_url="http://127.0.0.1:3773/hook", settle_sec=0.2)
    await dispatcher.on_event(_make_event(seq=1))
    assert dispatcher.status()["pending_batches"] == 1

    await dispatcher.stop()
    await asyncio.sleep(0.25)
    assert len(deliveries) == 0
    assert dispatcher.status()["pending_batches"] == 0
    store.close()


# ---------------------------------------------------------------------------
# 4. tg_watch_impl tool integration: create, list, test, delete, policy, audit
# ---------------------------------------------------------------------------


async def test_tg_watch_impl_disabled_raises(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path, dispatcher=None)
    with pytest.raises(GramgrepError) as exc_info:
        await tg_watch_impl(ctx, action="list")
    assert exc_info.value.code == "WEBHOOKS_DISABLED"


async def test_tg_watch_impl_full_lifecycle_and_no_secret_leaks(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    policy = ChatAccessPolicy(("1001",))
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")

    test_requests: list[tuple[httpx.Request, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        test_requests.append((request, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"received": True})

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=policy,
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )

    alice = types.User(id=1001, first_name="Alice", username="alice")
    bob = SimpleNamespace(id=2002, first_name="Bob", username="bob")
    forbidden = types.User(id=9999, first_name="Mallory", username="mallory")
    ctx = _make_ctx(
        tmp_path,
        dispatcher=dispatcher,
        allowed_chat_rules=("1001",),
        peers={"alice": alice, "bob": bob, "mallory": forbidden, 1001: alice, 9999: forbidden},
    )

    raw_secret = "hmac_super_secret_value_12345"
    raw_url_token = "wh_secret_path_token_abcdef123456"
    raw_url = f"http://127.0.0.1:3773/webhooks/{raw_url_token}?api_key=leakme"

    # Policy denies disallowed chat on create
    with pytest.raises(GramgrepError) as denied_exc:
        await tg_watch_impl(
            ctx,
            action="create",
            webhook_url=raw_url,
            chat="@mallory",
        )
    assert denied_exc.value.code == "CHAT_ACCESS_DENIED"

    # SSRF URL rejected on create
    with pytest.raises(GramgrepError):
        await tg_watch_impl(
            ctx,
            action="create",
            webhook_url="http://169.254.169.254/latest/meta-data",
            chat="@alice",
        )

    # Create valid watch resolving @alice and @bob
    create_raw = await tg_watch_impl(
        ctx,
        timer=CallTimer(30.0),
        action="create",
        name="Wait for Bob in Alice chat",
        webhook_url=raw_url,
        account="personal",
        chat="@alice",
        sender="@bob",
        direction="incoming",
        contains="ready",
        settle_sec=5.0,
        one_shot=True,
        ttl_sec=600,
        secret=raw_secret,
    )
    assert raw_secret not in create_raw
    assert raw_url_token not in create_raw
    assert "leakme" not in create_raw

    create_resp = json.loads(create_raw)
    assert create_resp["ok"] is True
    watch_view = create_resp["data"]["watch"]
    watch_id = watch_view["id"]
    assert watch_view["chat_id"] == 1001
    assert watch_view["sender_id"] == 2002
    assert watch_view["kinds"] == ["new"]
    assert watch_view["has_secret"] is True
    assert watch_view["webhook_url_redacted"] == "http://127.0.0.1:3773/***"
    assert create_resp["data"]["coalesce_key_template"] == f"tg:{watch_id}:personal:1001"

    # List watches returns redacted view + allowed_hosts
    list_raw = await tg_watch_impl(ctx, action="list")
    assert raw_secret not in list_raw
    assert raw_url_token not in list_raw
    list_resp = json.loads(list_raw)
    assert list_resp["ok"] is True
    assert list_resp["data"]["allowed_hosts"] == ["127.0.0.1", "localhost", "::1"]
    assert len(list_resp["data"]["watches"]) == 1
    assert list_resp["data"]["watches"][0]["id"] == watch_id

    # Test watch delivers telegram.watch_test with valid HMAC and does NOT disable one_shot watch
    test_raw = await tg_watch_impl(ctx, action="test", watch_id=watch_id)
    assert raw_secret not in test_raw
    assert raw_url_token not in test_raw
    test_resp = json.loads(test_raw)
    assert test_resp["ok"] is True
    assert test_resp["data"]["delivered"] is True
    assert test_resp["data"]["event"] == "telegram.watch_test"
    assert test_resp["data"]["status_code"] == 200

    assert len(test_requests) == 1
    t_req, t_body = test_requests[0]
    assert t_body["event"] == "telegram.watch_test"
    assert t_body["watch_id"] == watch_id
    expected_test_sig = (
        "sha256=" + hmac.new(raw_secret.encode("utf-8"), t_req.content, hashlib.sha256).hexdigest()
    )
    assert t_req.headers["X-GRAMGREP-Signature"] == expected_test_sig
    assert t_req.headers["X-Webhook-Signature"] == expected_test_sig

    # Confirm one_shot watch is STILL enabled with fired_count == 0 after test
    stored = store.get_watch(watch_id)
    assert stored is not None
    assert stored["enabled"] is True
    assert stored["fired_count"] == 0

    # Delete watch
    del_raw = await tg_watch_impl(ctx, action="delete", watch_id=watch_id)
    del_resp = json.loads(del_raw)
    assert del_resp["ok"] is True
    assert del_resp["data"] == {"deleted": True, "watch_id": watch_id}

    # Second delete raises WATCH_NOT_FOUND
    with pytest.raises(GramgrepError) as not_found:
        await tg_watch_impl(ctx, action="delete", watch_id=watch_id)
    assert not_found.value.code == "WATCH_NOT_FOUND"

    # Audit log has create, test, delete entries and ZERO secret/token leaks
    audit_text = audit.path.read_text(encoding="utf-8")
    assert raw_secret not in audit_text
    assert raw_url_token not in audit_text
    assert "leakme" not in audit_text
    entries = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    assert [e["ok"] for e in entries] == [None, True] * 3
    assert [e["action"] for e in entries if e["ok"]] == ["create", "test", "delete"]
    assert all(e["tool"] == "watch" for e in entries)

    await dispatcher.stop()
    store.close()


async def test_dispatcher_account_topic_sender_direction_and_include_disabled(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    w_exact = store.create_watch(
        webhook_url="http://127.0.0.1:3773/exact",
        account="agency",
        chat_id=-100777,
        topic_id=12,
        sender_id=444,
        direction="outgoing",
        settle_sec=0.0,
        one_shot=True,
    )

    # Wrong account / topic / sender / direction -> none should match
    await dispatcher.on_event(
        _make_event(seq=1, account="personal", chat_id=-100777, topic_id=12, sender_id=444, out=True)
    )
    await dispatcher.on_event(
        _make_event(seq=2, account="agency", chat_id=-100777, topic_id=99, sender_id=444, out=True)
    )
    await dispatcher.on_event(
        _make_event(seq=3, account="agency", chat_id=-100777, topic_id=12, sender_id=555, out=True)
    )
    await dispatcher.on_event(
        _make_event(seq=4, account="agency", chat_id=-100777, topic_id=12, sender_id=444, out=False)
    )
    await asyncio.sleep(0.05)
    assert len(deliveries) == 0

    # Exact match -> fires and auto-disables
    await dispatcher.on_event(
        _make_event(seq=5, account="agency", chat_id=-100777, topic_id=12, sender_id=444, out=True)
    )
    await _wait_for(lambda: len(deliveries) == 1)
    assert deliveries[0]["watch_id"] == w_exact["id"]
    assert deliveries[0]["topic_id"] == 12

    ctx = _make_ctx(tmp_path, dispatcher=dispatcher)
    active_list = json.loads(await tg_watch_impl(ctx, action="list", include_disabled=False))
    all_list = json.loads(await tg_watch_impl(ctx, action="list", include_disabled=True))
    assert len(active_list["data"]["watches"]) == 0
    assert len(all_list["data"]["watches"]) == 1
    assert all_list["data"]["watches"][0]["enabled"] is False
    filtered = json.loads(await tg_watch_impl(ctx, action="list", account="personal", include_disabled=True))
    assert filtered["data"]["watches"] == []
    filtered = json.loads(await tg_watch_impl(ctx, action="list", account="agency", include_disabled=True))
    assert [row["id"] for row in filtered["data"]["watches"]] == [w_exact["id"]]

    await dispatcher.stop()
    store.close()


async def test_dispatcher_delivers_incoming_reactions_and_ignores_outgoing(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "watches.sqlite3")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")

    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    watch = store.create_watch(
        webhook_url="http://127.0.0.1:3773/fedos",
        name="fedos-chat",
        account="personal",
        chat_id=739175805,
        direction="incoming",
        kinds=["new", "reaction"],
        settle_sec=0.0,
        one_shot=False,
    )
    assert watch["kinds"] == ["new", "reaction"]
    default_watch = store.create_watch(
        webhook_url="http://127.0.0.1:3773/fedos-new-only",
        name="fedos-default",
        account="personal",
        chat_id=739175805,
        direction="incoming",
        settle_sec=0.0,
        one_shot=False,
    )
    assert default_watch["kinds"] == ["new"]

    # 1. Original incoming message on msg_id=500 -> fires both watches
    await dispatcher.on_event(
        _make_event(seq=1, account="personal", chat_id=739175805, msg_id=500, out=False, text="ахах")
    )
    await _wait_for(lambda: len(deliveries) == 2)
    by_watch = {d["watch_id"]: d for d in deliveries}
    assert by_watch[watch["id"]]["replay_key"] == f"tg:{watch['id']}:personal:739175805:500"
    assert by_watch[watch["id"]]["messages"][0]["kind"] == "new"
    assert by_watch[default_watch["id"]]["messages"][0]["kind"] == "new"

    # 2. Outgoing own reaction on msg_id=500 -> ignored by direction="incoming"
    own_react = EventRecord(
        seq=2,
        account="personal",
        kind="reaction",
        chat_id=739175805,
        chat_type="user",
        chat_title="Fedos",
        msg_id=500,
        date_utc="2026-12-15T13:40:00Z",
        sender_id=999,
        out=True,
        text="[reaction 👍]",
        reactions=[{"emoji": "👍", "count": 1, "chosen": True}],
    )
    await dispatcher.on_event(own_react)
    await asyncio.sleep(0.05)
    assert len(deliveries) == 2

    # 3. Incoming reaction on msg_id=500 -> delivered ONLY to kinds=["new", "reaction"], NOT default ["new"]
    incoming_react = EventRecord(
        seq=3,
        account="personal",
        kind="reaction",
        chat_id=739175805,
        chat_type="user",
        chat_title="Fedos",
        msg_id=500,
        date_utc="2026-12-15T13:40:05Z",
        sender_id=739175805,
        sender_name="Fedos",
        out=False,
        text="[reaction 😆]",
        reactions=[{"emoji": "😆", "count": 1}],
        recent_reactions=[{"peer_id": 739175805, "emoji": "😆", "date": "2026-12-15T13:40:05Z"}],
    )
    await dispatcher.on_event(incoming_react)
    await _wait_for(lambda: len(deliveries) == 3)
    await asyncio.sleep(0.05)
    assert len(deliveries) == 3
    react_delivery = deliveries[2]
    assert react_delivery["watch_id"] == watch["id"]
    assert react_delivery["replay_key"] == f"tg:{watch['id']}:personal:739175805:500:r:3"
    assert react_delivery["replay_key"] != by_watch[watch["id"]]["replay_key"]
    msg_item = react_delivery["messages"][0]
    assert msg_item["kind"] == "reaction"
    assert msg_item["msg_id"] == 500
    assert msg_item["text"] == "[reaction 😆]"
    assert msg_item["reactions"] == [{"emoji": "😆", "count": 1}]
    assert msg_item["recent_reactions"] == [
        {"peer_id": 739175805, "emoji": "😆", "date": "2026-12-15T13:40:05Z"}
    ]

    await dispatcher.stop()
    store.close()


async def test_watch_kinds_validation_migration_and_edit_delete_dispatch(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_watches.sqlite3"
    # Build a legacy watches table without the `kinds` column.
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE watches (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '*',
            chat_id INTEGER,
            topic_id INTEGER,
            sender_id INTEGER,
            direction TEXT NOT NULL DEFAULT 'incoming',
            contains TEXT NOT NULL DEFAULT '',
            settle_sec REAL NOT NULL DEFAULT 8.0,
            one_shot INTEGER NOT NULL DEFAULT 1,
            expires_at TEXT,
            webhook_url TEXT NOT NULL,
            hmac_secret TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            fired_count INTEGER NOT NULL DEFAULT 0,
            last_fired_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO watches (
            id, name, account, chat_id, direction, settle_sec, one_shot, webhook_url, created_at
        ) VALUES ('legacy000001', 'migrated', 'personal', 1001, 'incoming', 0.0, 0, 'http://127.0.0.1:3773/legacy', '2026-12-15T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    store = WatchStore(db_path)
    migrated = store.get_watch("legacy000001")
    assert migrated is not None
    assert migrated["kinds"] == ["new"]
    assert public_watch_view(migrated)["kinds"] == ["new"]

    # Validation & normalization
    for bad_kinds in ([], ["unknown"], "new", [123]):
        with pytest.raises(GramgrepError) as exc_info:
            store.create_watch(
                webhook_url="http://127.0.0.1:3773/bad",
                kinds=bad_kinds,  # type: ignore[arg-type]
            )
        assert exc_info.value.code == "INVALID_ARGUMENT"

    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = WebhookConfig(db_path=db_path)
    deliveries: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        deliveries.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(()),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    ctx = _make_ctx(tmp_path, dispatcher=dispatcher)

    created = json.loads(
        await tg_watch_impl(
            ctx,
            action="create",
            name="edits-and-deletes",
            webhook_url="http://127.0.0.1:3773/edits",
            account="personal",
            chat=1001,
            direction="all",
            kinds=["EDIT", "delete", "edit"],
            settle_sec=0.0,
            one_shot=False,
        )
    )
    assert created["ok"] is True
    edit_watch = created["data"]["watch"]
    assert edit_watch["kinds"] == ["edit", "delete"]

    # Reaction ignored by both migrated (["new"]) and edit_watch (["edit", "delete"]).
    await dispatcher.on_event(
        _make_event(seq=10, kind="reaction", chat_id=1001, msg_id=50, text="[reaction 👍]")
    )
    await asyncio.sleep(0.05)
    assert len(deliveries) == 0

    # Edit + delete delivered only to edit_watch with distinct replay keys.
    await dispatcher.on_event(_make_event(seq=11, kind="edit", chat_id=1001, msg_id=50, text="edited"))
    await _wait_for(lambda: len(deliveries) == 1)
    await dispatcher.on_event(_make_event(seq=12, kind="delete", chat_id=1001, msg_id=50, text=""))
    await _wait_for(lambda: len(deliveries) == 2)
    assert [d["watch_id"] for d in deliveries] == [edit_watch["id"], edit_watch["id"]]
    assert [d["messages"][0]["kind"] for d in deliveries] == ["edit", "delete"]
    assert deliveries[0]["replay_key"] == f"tg:{edit_watch['id']}:personal:1001:50:edit:11"
    assert deliveries[1]["replay_key"] == f"tg:{edit_watch['id']}:personal:1001:50:delete:12"

    # New message delivered only to migrated watch.
    await dispatcher.on_event(_make_event(seq=13, kind="new", chat_id=1001, msg_id=51, text="fresh"))
    await _wait_for(lambda: len(deliveries) == 3)
    assert deliveries[2]["watch_id"] == "legacy000001"
    assert deliveries[2]["messages"][0]["kind"] == "new"

    await dispatcher.stop()
    store.close()


async def test_persisted_selector_is_rechecked_and_audit_required_before_post(tmp_path, monkeypatch):
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    store = WatchStore(cfg.db_path)
    audit = AuditLogger(tmp_path / "audit.jsonl")
    attempts = []

    def record(req):
        attempts.append(req.url)
        return httpx.Response(200)

    dispatcher = WebhookDispatcher(
        store=store,
        config=cfg,
        policy=ChatAccessPolicy(["1001:7"]),
        audit=audit,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(record)),
    )
    ctx = _make_ctx(tmp_path, dispatcher=dispatcher)
    url = "http://127.0.0.1:8765/short/secret"
    foreign = store.create_watch(webhook_url=url, chat_id=1001, topic_id=9)
    active = store.create_watch(webhook_url=url, chat_id=1001, topic_id=7)
    response = json.loads(await tg_watch_impl(ctx, action="list"))
    assert [r["id"] for r in response["data"]["watches"]] == [active["id"]]
    assert "secret" not in response["data"]["watches"][0]["webhook_url_redacted"]
    for action in ("delete", "test"):
        with pytest.raises(GramgrepError, match="restricted"):
            await tg_watch_impl(ctx, action=action, watch_id=foreign["id"])

    def broken(**kwargs):
        raise OSError("no space")

    monkeypatch.setattr(audit, "log", broken)
    for action in ("create", "test", "delete"):
        with pytest.raises(GramgrepError) as err:
            await tg_watch_impl(ctx, action=action, webhook_url=url, watch_id=active["id"])
        assert err.value.code == "AUDIT_UNAVAILABLE"
    await dispatcher._deliver_batch(active["id"], [_make_event(chat_id=1001, topic_id=7)])
    assert not attempts and store.stats()["active"] == 2
    await dispatcher.stop()
    store.close()


async def test_watch_failed_mutations_have_redacted_audit_outcomes(tmp_path, monkeypatch):
    cfg = WebhookConfig(db_path=tmp_path / "watches.sqlite3")
    store = WatchStore(cfg.db_path)
    audit = AuditLogger(tmp_path / "audit.jsonl")
    dispatcher = WebhookDispatcher(store=store, config=cfg, policy=ChatAccessPolicy(()), audit=audit)
    ctx = _make_ctx(tmp_path, dispatcher=dispatcher)
    url = "http://127.0.0.1:4123/secret-path"
    with pytest.raises(GramgrepError, match="ttl_sec"):
        await tg_watch_impl(ctx, action="create", webhook_url=url, ttl_sec=-1, secret="token-value")
    row = store.create_watch(webhook_url=url, hmac_secret="token-value")
    monkeypatch.setattr(store, "delete_watch", lambda _: False)
    with pytest.raises(GramgrepError, match="does not exist"):
        await tg_watch_impl(ctx, action="delete", watch_id=row["id"])
    assert store.get_watch(row["id"])["enabled"]
    audit_text = audit.path.read_text()
    assert "secret-path" not in audit_text and "token-value" not in audit_text
    entries = [json.loads(line) for line in audit_text.splitlines()]
    assert [r["ok"] for r in entries] == [None, False, None, False]
    assert [r["detail"]["error"] for r in entries if r["ok"] is False] == [
        "INVALID_ARGUMENT",
        "WATCH_NOT_FOUND",
    ]
    await dispatcher.stop()
    store.close()
