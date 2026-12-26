"""Comprehensive tests for read_tools decomposition, tg_messages batching, and tg_batch Code Mode."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver import Image
from mcp.types import TextContent
from telethon import utils
from telethon.tl import types

from gramgrep.audit import AuditLogger
from gramgrep.config import (
    AccountConfig,
    AppConfig,
    HttpConfig,
    MirrorConfig,
    SecurityConfig,
    TranscribeConfig,
    parse_exposed_tools,
)
from gramgrep.event_bus import EventBus
from gramgrep.floodgate import FloodGate, RateLimitSpec
from gramgrep.mirror import MirrorStore
from gramgrep.models import CallTimer, GramgrepError
from gramgrep.security import ChatAccessPolicy, PathSandbox
from gramgrep.tools import (
    chat_tools,
    message_tools,
    read_tools,
    search_tools,
    sql_tools,
    wait_tools,
)
from gramgrep.tools.batch_tools import tg_batch_impl
from gramgrep.tools.context import AppContext
from gramgrep.tools.message_tools import tg_messages_impl
from tests.test_tools import FakeSyncer, FakeTelegramClient, make_png_bytes


class MultiAccountFakePool:
    """Multi-account pool matching ClientPool interface with realistic NOT_FOUND handling."""

    def __init__(self, clients: dict[str, FakeTelegramClient], default_label: str = "personal") -> None:
        self.clients = clients
        self.default_label = default_label
        self.label = default_label

    def resolve_account_label(self, account: str | None) -> str:
        if not account:
            return self.default_label
        if account not in self.clients:
            raise GramgrepError("ACCOUNT_NOT_FOUND", f"Account '{account}' is not configured.")
        return account

    def iter_ready_runtimes(self) -> list[Any]:
        return [
            SimpleNamespace(
                label=lbl,
                client=cl,
                connected=True,
                authorized=True,
                user_id=getattr(cl.me, "id", None),
            )
            for lbl, cl in self.clients.items()
        ]

    async def ensure_connected(self, account: str | None = None) -> tuple[str, FakeTelegramClient, Any]:
        lbl = self.resolve_account_label(account)
        cl = self.clients[lbl]
        return (
            lbl,
            cl,
            SimpleNamespace(
                label=lbl,
                client=cl,
                connected=True,
                authorized=True,
                user_id=getattr(cl.me, "id", None),
            ),
        )

    async def resolve_peer(
        self,
        client: FakeTelegramClient,
        account: str,
        chat: int | str,
        *,
        alias_lookup: Any = None,
    ) -> Any:
        if isinstance(chat, str) and alias_lookup is not None:
            alias_uid = alias_lookup(account, chat)
            if alias_uid is not None and alias_uid in client.entities:
                return client.entities[alias_uid]
        if chat in client.entities:
            return client.entities[chat]
        if isinstance(chat, str):
            norm = chat.lstrip("@").lower()
            if norm in client.entities:
                return client.entities[norm]
            if chat.lstrip("-").isdigit() and int(chat) in client.entities:
                return client.entities[int(chat)]
        raise GramgrepError("NOT_FOUND", f"Peer '{chat}' not found on account '{account}'.")

    def account_statuses(self) -> list[dict[str, Any]]:
        return [
            {
                "account": lbl,
                "connected": True,
                "authorized": True,
                "username": getattr(cl.me, "username", None),
            }
            for lbl, cl in self.clients.items()
        ]


def _make_user(uid: int, first: str, username: str | None = None) -> types.User:
    return types.User(id=uid, first_name=first, username=username)


def _make_msg(
    mid: int,
    chat_id: int,
    text: str,
    *,
    dt: datetime | None = None,
    out: bool = False,
    sender: Any = None,
    topic_id: int | None = None,
    media: Any = None,
) -> Any:
    reply_to = (
        types.MessageReplyHeader(reply_to_msg_id=topic_id, reply_to_top_id=topic_id, forum_topic=True)
        if topic_id is not None
        else None
    )
    return SimpleNamespace(
        id=mid,
        chat_id=chat_id,
        peer_id=utils.get_peer(chat_id),
        date=dt or datetime(2026, 12, 10, 10, 0, tzinfo=UTC) + timedelta(minutes=mid),
        raw_text=text,
        message=text,
        out=out,
        sender=sender,
        sender_id=getattr(sender, "id", 999 if out else chat_id),
        reply_to=reply_to,
        media=media,
        pinned=False,
        entities=[],
    )


def _make_dialog(
    entity: Any,
    *,
    unread_count: int = 0,
    read_inbox_max_id: int = 0,
    unread_mark: bool = False,
    muted: bool = False,
    last_msg: Any = None,
) -> Any:
    cid = getattr(entity, "id", 0)
    peer = (
        types.PeerUser(user_id=cid) if isinstance(entity, types.User) else types.PeerChannel(channel_id=cid)
    )
    notify = types.PeerNotifySettings(
        mute_until=int((datetime.now(UTC) + timedelta(days=30)).timestamp()) if muted else 0
    )
    tl_dlg = types.Dialog(
        peer=peer,
        top_message=getattr(last_msg, "id", read_inbox_max_id),
        read_inbox_max_id=read_inbox_max_id,
        read_outbox_max_id=0,
        unread_count=unread_count,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        notify_settings=notify,
        unread_mark=unread_mark,
    )
    return SimpleNamespace(
        id=cid,
        entity=entity,
        dialog=tl_dlg,
        message=last_msg,
        unread_count=unread_count,
        archived=False,
    )


def _make_multi_env(
    tmp_path: Path,
    *,
    account_labels: tuple[str, ...] = ("personal", "agency", "work"),
    exposed_spec: str = "all",
    allowed_chats: tuple[str, ...] = (),
    flood_limits: dict[str, RateLimitSpec] | None = None,
    tool_timeout_sec: float = 20.0,
) -> tuple[AppContext, dict[str, FakeTelegramClient]]:
    exposed, allow_dl, allow_send = parse_exposed_tools(exposed_spec)
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir(parents=True, exist_ok=True)
    clients: dict[str, FakeTelegramClient] = {}
    accounts: list[AccountConfig] = []
    for idx, lbl in enumerate(account_labels):
        cl = FakeTelegramClient()
        cl.me = _make_user(900 + idx, lbl.title(), f"{lbl}_me")
        clients[lbl] = cl
        accounts.append(
            AccountConfig(label=lbl, api_id=12345, api_hash="hash", session_path=tmp_path / f"{lbl}.session")
        )

    cfg = AppConfig(
        accounts=tuple(accounts),
        default_account=account_labels[0],
        mirror=MirrorConfig(db_path=tmp_path / "mirror.sqlite3"),
        transcribe=TranscribeConfig(),
        security=SecurityConfig(
            exposed_tools=exposed,
            allow_media_download=allow_dl,
            allow_file_send=allow_send,
            allowed_chat_rules=allowed_chats,
            allowed_roots=(sandbox_root,),
            server_roots_only=True,
            download_subdir="downloads",
            audit_log_path=tmp_path / "audit.jsonl",
        ),
        http=HttpConfig(),
        tool_timeout_sec=tool_timeout_sec,
    )
    mirror = MirrorStore(cfg.mirror.db_path)
    pool = MultiAccountFakePool(clients, default_label=account_labels[0])
    ctx = AppContext(
        config=cfg,
        pool=pool,
        mirror=mirror,
        syncer=FakeSyncer(),
        bus=EventBus(max_events=100),
        floodgate=FloodGate(limits=flood_limits),
        policy=ChatAccessPolicy(cfg.security.allowed_chat_rules),
        sandbox=PathSandbox(cfg.security.allowed_roots, download_subdir="downloads"),
        audit=AuditLogger(cfg.security.audit_log_path),
    )
    return ctx, clients


# ---------------------------------------------------------------------------
# 1. Decomposition & facade verification
# ---------------------------------------------------------------------------


def test_read_tools_facade_exports_decomposed_modules() -> None:
    assert read_tools.tg_sql_impl is sql_tools.tg_sql_impl
    assert read_tools.tg_chats_impl is chat_tools.tg_chats_impl
    assert read_tools.tg_messages_impl is message_tools.tg_messages_impl
    assert read_tools.tg_search_impl is search_tools.tg_search_impl
    assert read_tools.tg_people_impl is search_tools.tg_people_impl
    assert read_tools.tg_wait_impl is wait_tools.tg_wait_impl


# ---------------------------------------------------------------------------
# 2. Native batching, after_map, unread_only, account="all" in tg_messages_impl
# ---------------------------------------------------------------------------


async def test_tg_messages_batch_chats_and_dict_specs_and_20_cap(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)
    personal = clients["personal"]
    agency = clients["agency"]

    alice = _make_user(101, "Alice", "alice")
    bob = _make_user(102, "Bob", "bob")
    forum = types.Channel(
        id=200,
        title="Dev Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
        username="devforum",
        megagroup=True,
        forum=True,
    )
    forum_cid = -1000000000200

    personal.entities[101] = alice
    personal.entities["alice"] = alice
    personal.entities[102] = bob
    personal.entities["bob"] = bob
    agency.entities[forum_cid] = forum
    agency.entities["devforum"] = forum

    personal.messages_by_chat[101] = [_make_msg(i, 101, f"alice-{i}", sender=alice) for i in range(1, 40)]
    personal.messages_by_chat[102] = [_make_msg(i, 102, f"bob-{i}", sender=bob) for i in range(1, 8)]
    agency.messages_by_chat[forum_cid] = [
        _make_msg(10, forum_cid, "topic-5-a", topic_id=5),
        _make_msg(11, forum_cid, "topic-9-other", topic_id=9),
        _make_msg(12, forum_cid, "topic-5-b", topic_id=5),
    ]

    raw = await tg_messages_impl(
        ctx,
        timer=CallTimer(20.0),
        chats=[
            101,
            {"chat": "@bob", "after_id": 5},
            {"chat": forum_cid, "account": "agency", "topic_id": 5},
        ],
        limit=50,  # per-chat limit must cap at 30!
    )
    resp = json.loads(raw)
    assert resp["ok"] is True
    chats_out = resp["data"]["chats"]
    assert resp["data"]["errors"] == []
    assert len(chats_out) == 3

    # Chat 101 capped at 30 messages even though limit=50 and 39 exist
    assert chats_out[0]["account"] == "personal"
    assert chats_out[0]["chat_id"] == 101
    assert chats_out[0]["chat_title"] == "Alice"
    assert chats_out[0]["count"] == 30
    assert chats_out[0]["truncated"] is True

    # Chat 102 filtered with after_id=5 -> messages 6, 7
    assert chats_out[1]["chat_id"] == 102
    assert [m["id"] for m in chats_out[1]["messages"]] == [6, 7]

    # Forum on agency account filtered to topic_id=5
    assert chats_out[2]["account"] == "agency"
    assert chats_out[2]["topic_id"] == 5
    assert [m["text"] for m in chats_out[2]["messages"]] == ["topic-5-b", "topic-5-a"]

    assert resp["meta"]["returned"] == 34
    assert resp["meta"]["chats_returned"] == 3
    assert resp["meta"]["truncated"] is True
    assert resp["meta"]["account"] == "all"

    # Cap at 20 chats when > 20 are passed
    for i in range(300, 325):
        u = _make_user(i, f"U{i}")
        personal.entities[i] = u
        personal.messages_by_chat[i] = [_make_msg(1, i, f"hi-{i}", sender=u)]

    capped_raw = await tg_messages_impl(
        ctx,
        timer=CallTimer(20.0),
        chats=list(range(300, 325)),
        limit=5,
    )
    capped = json.loads(capped_raw)
    assert len(capped["data"]["chats"]) == 20
    assert capped["meta"]["truncated"] is True
    assert capped["meta"]["capped_from"] == 25
    ctx.mirror.close()


async def test_tg_messages_after_map_polling_and_validation(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)
    personal = clients["personal"]
    u1 = _make_user(101, "Alice", "alice")
    u2 = _make_user(102, "Bob", "bob")
    personal.entities.update({101: u1, "alice": u1, 102: u2, "bob": u2})
    personal.messages_by_chat[101] = [_make_msg(i, 101, f"a-{i}", sender=u1) for i in range(1, 6)]
    personal.messages_by_chat[102] = [_make_msg(i, 102, f"b-{i}", sender=u2) for i in range(10, 15)]

    raw = await tg_messages_impl(
        ctx,
        timer=CallTimer(20.0),
        after_map={"101": 3, "@bob": 12},
    )
    resp = json.loads(raw)
    assert resp["ok"] is True
    by_id = {c["chat_id"]: [m["id"] for m in c["messages"]] for c in resp["data"]["chats"]}
    assert by_id == {101: [4, 5], 102: [13, 14]}
    assert resp["meta"]["returned"] == 4

    with pytest.raises(GramgrepError) as exc_none:
        await tg_messages_impl(ctx, timer=CallTimer(20.0))
    assert exc_none.value.code == "INVALID_ARGUMENT"

    with pytest.raises(GramgrepError) as exc_both:
        await tg_messages_impl(ctx, timer=CallTimer(20.0), chat=101, chats=[102])
    assert exc_both.value.code == "INVALID_ARGUMENT"
    ctx.mirror.close()


async def test_tg_messages_unread_only_live_unread_mark_and_mirror_fallback(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path / "Данные #1")
    personal = clients["personal"]

    u_live = _make_user(101, "LiveUnread")
    u_mark = _make_user(102, "MarkedUnread")
    u_mirror = _make_user(103, "MirrorUnread")
    u_read = _make_user(104, "AllRead")
    for u in (u_live, u_mark, u_mirror, u_read):
        personal.entities[u.id] = u
        personal.messages_by_chat[u.id] = [_make_msg(i, u.id, f"m{i}", sender=u) for i in range(1, 7)]

    # Live GetPeerDialogs: read_inbox_max_id=4, unread_count=2 -> expects [5, 6]
    personal.peer_dialogs[101] = _make_dialog(u_live, unread_count=2, read_inbox_max_id=4).dialog
    # Live GetPeerDialogs: unread_mark=True, unread_count=0, read_inbox_max_id=6 -> expects last N (limit=3 -> [6, 5, 4])
    personal.peer_dialogs[102] = _make_dialog(
        u_mark, unread_count=0, read_inbox_max_id=6, unread_mark=True
    ).dialog
    # Live GetPeerDialogs: read_inbox_max_id=6, unread_count=0, unread_mark=False -> expects []
    personal.peer_dialogs[104] = _make_dialog(u_read, unread_count=0, read_inbox_max_id=6).dialog
    # Chat 103 NOT in peer_dialogs -> falls back to MirrorStore SQLite read_inbox_max_id=3 -> expects [4, 5, 6]
    ctx.mirror.upsert_chats(
        "personal",
        [
            {
                "chat_id": 103,
                "chat_type": "user",
                "title": "MirrorUnread",
                "read_inbox_max_id": 3,
                "unread_count": 3,
            }
        ],
    )

    # Single-chat live unread_only
    single_live = json.loads(await tg_messages_impl(ctx, timer=CallTimer(20.0), chat=101, unread_only=True))
    assert [m["id"] for m in single_live["data"]["messages"]] == [5, 6]
    assert single_live["meta"]["read_inbox_max_id"] == 4

    # Single-chat unread_mark fallback returns last N messages
    single_mark = json.loads(
        await tg_messages_impl(ctx, timer=CallTimer(20.0), chat=102, unread_only=True, limit=3)
    )
    assert [m["id"] for m in single_mark["data"]["messages"]] == [6, 5, 4]
    assert single_mark["meta"]["unread_mark"] is True

    # Batch mode unread_only across all 4 chats
    batch = json.loads(
        await tg_messages_impl(
            ctx,
            timer=CallTimer(20.0),
            chats=[101, 102, 103, 104],
            unread_only=True,
            limit=3,
        )
    )
    by_id = {c["chat_id"]: [m["id"] for m in c["messages"]] for c in batch["data"]["chats"]}
    assert by_id == {
        101: [5, 6],
        102: [6, 5, 4],
        103: [4, 5, 6],
        104: [],
    }
    ctx.mirror.close()


async def test_tg_messages_account_all_merges_and_skips_missing_peers(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)
    alex = _make_user(555, "Alex", "alex")

    # @alex exists on personal and agency, NOT on work
    clients["personal"].entities["alex"] = alex
    clients["personal"].entities[555] = alex
    clients["agency"].entities["alex"] = alex
    clients["agency"].entities[555] = alex

    clients["personal"].messages_by_chat[555] = [
        _make_msg(1, 555, "old-nov", dt=datetime(2026, 11, 10, 12, 0, tzinfo=UTC), sender=alex),
        _make_msg(2, 555, "personal-dec-1", dt=datetime(2026, 12, 1, 12, 0, tzinfo=UTC), sender=alex),
    ]
    clients["agency"].messages_by_chat[555] = [
        _make_msg(10, 555, "agency-dec-2", dt=datetime(2026, 12, 2, 12, 0, tzinfo=UTC), sender=alex),
    ]

    raw = await tg_messages_impl(
        ctx,
        timer=CallTimer(20.0),
        chat="@alex",
        account="all",
        from_date="2026-11-15",
    )
    resp = json.loads(raw)
    assert resp["ok"] is True
    assert resp["meta"]["account"] == "all"
    assert resp["meta"]["skipped_accounts"] == ["work"]
    assert [a["account"] for a in resp["data"]["accounts"]] == ["personal", "agency"]
    msgs = resp["data"]["messages"]
    assert [(m["account"], m["text"]) for m in msgs] == [
        ("agency", "agency-dec-2"),
        ("personal", "personal-dec-1"),
    ]
    ctx.mirror.close()


async def test_tg_messages_batch_policy_isolation_and_floodgate_partial_return(tmp_path: Path) -> None:
    # Part A: ChatAccessPolicy denies disallowed chat in batch without leaking
    ctx_pol, clients_pol = _make_multi_env(tmp_path / "pol", allowed_chats=("101",))
    cl = clients_pol["personal"]
    u1 = _make_user(101, "Allowed")
    u2 = _make_user(102, "SecretChat")
    cl.entities.update({101: u1, 102: u2})
    cl.messages_by_chat[101] = [_make_msg(1, 101, "public-msg", sender=u1)]
    cl.messages_by_chat[102] = [_make_msg(2, 102, "top-secret", sender=u2)]

    pol_resp = json.loads(await tg_messages_impl(ctx_pol, timer=CallTimer(20.0), chats=[101, 102]))
    assert len(pol_resp["data"]["chats"]) == 1
    assert pol_resp["data"]["chats"][0]["chat_id"] == 101
    assert len(pol_resp["data"]["errors"]) == 1
    assert pol_resp["data"]["errors"][0]["code"] == "CHAT_ACCESS_DENIED"
    assert "SecretChat" not in json.dumps(pol_resp)
    assert "top-secret" not in json.dumps(pol_resp)
    ctx_pol.mirror.close()

    # Part B: FloodGate mid-batch stops cleanly and returns partial results
    ctx_fg, clients_fg = _make_multi_env(
        tmp_path / "fg",
        flood_limits={"history": RateLimitSpec(max_calls=2, window_sec=60.0)},
    )
    cl_fg = clients_fg["personal"]
    for cid in (101, 102, 103, 104):
        u = _make_user(cid, f"Chat{cid}")
        cl_fg.entities[cid] = u
        cl_fg.messages_by_chat[cid] = [_make_msg(1, cid, f"msg-{cid}", sender=u)]

    fg_resp = json.loads(await tg_messages_impl(ctx_fg, timer=CallTimer(20.0), chats=[101, 102, 103, 104]))
    assert fg_resp["ok"] is True
    assert [c["chat_id"] for c in fg_resp["data"]["chats"]] == [101, 102]
    assert fg_resp["meta"]["truncated"] is True
    assert fg_resp["meta"]["skipped_rate_limited"] == [103, 104]
    assert fg_resp["meta"]["retry_after_sec"] > 0
    # Verify chats 103 and 104 never had iter_messages called!
    iter_cids = [payload["entity"].id for kind, payload in cl_fg.calls if kind == "iter_messages"]
    assert iter_cids == [101, 102]
    ctx_fg.mirror.close()


# ---------------------------------------------------------------------------
# 3. Safe Declarative Code Mode (tg_batch_impl)
# ---------------------------------------------------------------------------


async def test_tg_batch_three_account_morning_triage_pipeline(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)

    # Personal: Alice (unread, unmuted) + MutedNews (unread, muted)
    alice = _make_user(101, "Alice", "alice")
    muted_ch = _make_user(102, "MutedBot", "mutedbot")
    m_a1 = _make_msg(1, 101, "My earlier reply", dt=datetime(2026, 12, 14, 8, 0, tzinfo=UTC), out=True)
    m_a2 = _make_msg(
        2,
        101,
        "Hey Ivan, contract ready!",
        dt=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
        out=False,
        sender=alice,
    )
    m_muted = _make_msg(
        3, 102, "Promo spam", dt=datetime(2026, 12, 14, 9, 5, tzinfo=UTC), out=False, sender=muted_ch
    )
    clients["personal"].entities.update({101: alice, 102: muted_ch})
    clients["personal"].messages_by_chat[101] = [m_a1, m_a2]
    clients["personal"].messages_by_chat[102] = [m_muted]
    clients["personal"].dialogs = [
        _make_dialog(alice, unread_count=1, read_inbox_max_id=1, muted=False, last_msg=m_a2),
        _make_dialog(muted_ch, unread_count=1, read_inbox_max_id=0, muted=True, last_msg=m_muted),
    ]
    clients["personal"].drafts = [
        SimpleNamespace(
            peer=types.PeerUser(user_id=101),
            draft=types.DraftMessage(
                message="Will review today", date=datetime(2026, 12, 14, 9, 10, tzinfo=UTC)
            ),
            top_msg_id=None,
        )
    ]

    # Agency: ClientBob (unread, unmuted)
    bob = _make_user(201, "ClientBob", "clientbob")
    m_b1 = _make_msg(
        10, 201, "Need proposal ASAP", dt=datetime(2026, 12, 14, 9, 30, tzinfo=UTC), out=False, sender=bob
    )
    clients["agency"].entities[201] = bob
    clients["agency"].messages_by_chat[201] = [m_b1]
    clients["agency"].dialogs = [
        _make_dialog(bob, unread_count=1, read_inbox_max_id=9, muted=False, last_msg=m_b1)
    ]
    clients["agency"].drafts = [
        SimpleNamespace(
            peer=types.PeerUser(user_id=201),
            draft=types.DraftMessage(message="Sending deck", date=datetime(2026, 12, 14, 9, 35, tzinfo=UTC)),
            top_msg_id=None,
        )
    ]

    # Work: Boss (unread, unmuted)
    boss = _make_user(301, "Boss", "boss")
    m_w1 = _make_msg(
        20, 301, "Standup at 11", dt=datetime(2026, 12, 14, 9, 45, tzinfo=UTC), out=False, sender=boss
    )
    clients["work"].entities[301] = boss
    clients["work"].messages_by_chat[301] = [m_w1]
    clients["work"].dialogs = [
        _make_dialog(boss, unread_count=1, read_inbox_max_id=19, muted=False, last_msg=m_w1)
    ]

    raw = await tg_batch_impl(
        ctx,
        steps=[
            {
                "id": "unread",
                "tool": "chats",
                "args": {"account": "all", "unread_only": True},
            },
            {
                "id": "unmuted_msgs",
                "tool": "messages",
                "for_each": "$unread.chats",
                "where": {"is_muted": False},
                "args": {"chat": "$item.id", "account": "$item.account", "limit": 5},
                "select": ["id", "text", "out"],
            },
            {
                "id": "incoming_only",
                "tool": "messages",
                "for_each": "$unread.chats",
                "where": {"out": False},
                "args": {"chat": "$item.id", "account": "$item.account", "limit": 5},
                "select": ["id", "text"],
            },
            {
                "id": "drafts",
                "tool": "draft",
                "args": {"action": "list", "account": "all"},
            },
        ],
    )
    assert isinstance(raw, str)
    resp = json.loads(raw)
    assert resp["ok"] is True
    assert resp["data"]["errors"] == []
    assert resp["meta"]["steps_completed"] == 4
    assert resp["meta"]["steps_total"] == 4

    # Step 1: all 4 unread chats across 3 accounts
    assert len(resp["data"]["results"]["unread"]["chats"]) == 4

    # Step 2: where={"is_muted": False} filtered source -> 3 unmuted chats, projected keys only
    unmuted = resp["data"]["results"]["unmuted_msgs"]
    assert len(unmuted) == 3
    assert {c["chat_id"] for c in unmuted} == {101, 201, 301}
    for chat_entry in unmuted:
        for msg in chat_entry["messages"]:
            assert set(msg.keys()) == {"id", "text", "out"}

    # Step 3: where={"out": False} filtered each chat's messages -> Alice's outgoing reply excluded!
    incoming_by_chat = {c["chat_id"]: c["messages"] for c in resp["data"]["results"]["incoming_only"]}
    assert [m["id"] for m in incoming_by_chat[101]] == [2]
    assert set(incoming_by_chat[101][0].keys()) == {"id", "text"}

    # Step 4: drafts across all accounts
    draft_texts = {d["text"] for d in resp["data"]["results"]["drafts"]["drafts"]}
    assert draft_texts == {"Will review today", "Sending deck"}
    ctx.mirror.close()


async def test_tg_batch_search_to_around_id_and_where_operators_and_templates(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)
    cl = clients["personal"]
    alice = _make_user(101, "Alice", "alice")
    cl.entities.update({101: alice, "alice": alice})
    cl.messages_by_chat[101] = [
        _make_msg(1, 101, "Before 1", sender=alice),
        _make_msg(2, 101, "Before 2", sender=alice),
        _make_msg(3, 101, "Please pay invoice #42", sender=alice),
        _make_msg(4, 101, "After 1", sender=alice),
        _make_msg(5, 101, "After 2", sender=alice),
    ]
    for m in cl.messages_by_chat[101]:
        m.chat = alice

    raw = await tg_batch_impl(
        ctx,
        steps=[
            {
                "id": "hits",
                "tool": "search",
                "args": {"query": "invoice", "scope": "my_chats", "limit": 5},
                "where": {
                    "text": {"contains": "INVOICE"},
                    "id": {"gte": 2, "lte": 10, "ne": 99, "in": [3, 4]},
                    "chat_username": {"exists": True},
                    "reply_to_id": {"exists": False},
                },
            },
            {
                "id": "ctx",
                "tool": "messages",
                "for_each": "$hits.results",
                "args": {
                    "chat": "${item.chat_id}",
                    "around_id": "$item.id",
                    "context_size": 1,
                },
                "select": ["id", "text"],
            },
            {
                "id": "resolved",
                "tool": "people",
                "for_each": "$hits.results",
                "args": {"action": "resolve", "query": "@{$item.chat_username}"},
                "select": ["id", "username"],
            },
        ],
    )
    assert isinstance(raw, str)
    resp = json.loads(raw)
    assert resp["ok"] is True
    assert len(resp["data"]["results"]["hits"]["results"]) == 1
    ctx_msgs = resp["data"]["results"]["ctx"][0]["messages"]
    assert [m["id"] for m in ctx_msgs] == [2, 3, 4]
    assert resp["data"]["results"]["resolved"][0] == {"id": 101, "username": "alice"}
    ctx.mirror.close()


async def test_tg_batch_media_sheet_image_passthrough_and_two_image_cap(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)
    cl = clients["personal"]
    alice = _make_user(101, "Alice", "alice")
    cl.entities[101] = alice
    png = make_png_bytes(400, 300)

    msgs: list[Any] = []
    for mid in (10, 11, 12):
        photo = types.Photo(
            id=mid * 100,
            access_hash=1,
            file_reference=b"ref",
            date=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
            sizes=[types.PhotoSize(type="y", w=400, h=300, size=len(png))],
            dc_id=2,
        )
        m = _make_msg(mid, 101, f"img-{mid}", sender=alice, media=types.MessageMediaPhoto(photo=photo))
        cl.media_bytes[mid] = png
        cl.media_bytes[photo.id] = png
        msgs.append(m)
    cl.messages_by_chat[101] = msgs

    # Single sheet step -> [TextContent, Image]
    out1 = await tg_batch_impl(
        ctx,
        steps=[
            {
                "id": "sheet1",
                "tool": "media",
                "args": {"chat": 101, "action": "sheet", "msg_ids": [10, 11]},
            }
        ],
    )
    assert isinstance(out1, list)
    assert len(out1) == 2
    assert isinstance(out1[0], TextContent)
    assert isinstance(out1[1], Image)
    p1 = json.loads(out1[0].text)
    assert p1["ok"] is True
    assert p1["data"]["results"]["sheet1"]["count"] == 2
    assert p1["meta"]["images_returned"] == 1

    # Three sheet steps -> capped at 2 images with images_truncated=True
    out3 = await tg_batch_impl(
        ctx,
        steps=[
            {"id": "s1", "tool": "media", "args": {"chat": 101, "action": "sheet", "msg_ids": [10]}},
            {"id": "s2", "tool": "media", "args": {"chat": 101, "action": "sheet", "msg_ids": [11]}},
            {"id": "s3", "tool": "media", "args": {"chat": 101, "action": "sheet", "msg_ids": [12]}},
        ],
    )
    assert isinstance(out3, list)
    assert len(out3) == 3  # 1 TextContent + max 2 Images
    assert isinstance(out3[0], TextContent)
    assert all(isinstance(x, Image) for x in out3[1:])
    p3 = json.loads(out3[0].text)
    assert p3["meta"]["truncated"] is True
    assert p3["meta"]["images_truncated"] is True
    assert p3["meta"]["images_returned"] == 2
    ctx.mirror.close()


async def test_tg_batch_forbids_write_download_recursion_sql_allowlist_and_caps(tmp_path: Path) -> None:
    ctx, clients = _make_multi_env(tmp_path)

    forbidden_cases: list[list[dict[str, Any]]] = [
        [{"id": "s1", "tool": "send", "args": {"chat": 101, "text": "nope"}}],
        [{"id": "s1", "tool": "watch", "args": {}}],
        [{"id": "s1", "tool": "batch", "args": {"steps": []}}],
        [{"id": "s1", "tool": "eval", "args": {}}],
        [{"id": "s1", "tool": "media", "args": {"chat": 101, "msg_id": 1, "action": "download"}}],
        [{"id": "s1", "tool": "media", "args": {"chat": 101, "msg_id": 1, "action": "view"}}],
        [{"id": "s1", "tool": "draft", "args": {"action": "save", "chat": 101, "text": "hi"}}],
        [{"id": "s1", "tool": "draft", "args": {"action": "clear", "chat": 101}}],
    ]
    for bad_steps in forbidden_cases:
        with pytest.raises(GramgrepError) as exc_info:
            await tg_batch_impl(ctx, steps=bad_steps)
        assert exc_info.value.code == "BATCH_TOOL_FORBIDDEN"

    # Dynamic reference smuggling into tg_media.action must also fail with BATCH_TOOL_FORBIDDEN
    alice = _make_user(101, "Alice")
    clients["personal"].entities[101] = alice
    clients["personal"].messages_by_chat[101] = [_make_msg(1, 101, "download", sender=alice)]
    with pytest.raises(GramgrepError) as exc_dyn:
        await tg_batch_impl(
            ctx,
            steps=[
                {"id": "m", "tool": "messages", "args": {"chat": 101, "limit": 1}},
                {
                    "id": "smuggle",
                    "tool": "media",
                    "for_each": "$m.messages",
                    "continue_on_error": True,
                    "args": {"chat": 101, "msg_id": 1, "action": "$item.text"},
                },
            ],
        )
    assert exc_dyn.value.code == "BATCH_TOOL_FORBIDDEN"

    # Step count limits: 0 and 9 must fail
    with pytest.raises(GramgrepError) as exc_empty:
        await tg_batch_impl(ctx, steps=[])
    assert exc_empty.value.code == "INVALID_ARGUMENT"

    with pytest.raises(GramgrepError) as exc_too_many:
        await tg_batch_impl(ctx, steps=[{"id": f"s{i}", "tool": "health"} for i in range(9)])
    assert exc_too_many.value.code == "INVALID_ARGUMENT"

    # tg_sql automatically blocked when chat allowlist policy is enabled
    ctx_pol, _ = _make_multi_env(tmp_path / "pol", allowed_chats=("101",))
    with pytest.raises(GramgrepError) as exc_sql:
        await tg_batch_impl(
            ctx_pol,
            steps=[{"id": "q", "tool": "sql", "args": {"sql": "SELECT 1"}}],
        )
    assert exc_sql.value.code == "SQL_DISABLED_WITH_CHAT_ALLOWLIST"
    ctx_pol.mirror.close()

    # for_each hard cap at 15 items
    for i in range(500, 520):
        u = _make_user(i, f"U{i}")
        m = _make_msg(1, i, f"hi-{i}", sender=u)
        clients["personal"].entities[i] = u
        clients["personal"].messages_by_chat[i] = [m]
        clients["personal"].dialogs.append(_make_dialog(u, unread_count=1, last_msg=m))

    capped_raw = await tg_batch_impl(
        ctx,
        steps=[
            {"id": "c", "tool": "chats", "args": {"limit": 30}},
            {
                "id": "msgs",
                "tool": "messages",
                "for_each": "$c.chats",
                "limit": 99,  # must clamp to 15!
                "args": {"chat": "$item.id", "limit": 1},
            },
        ],
    )
    assert isinstance(capped_raw, str)
    capped = json.loads(capped_raw)
    assert len(capped["data"]["results"]["msgs"]) == 15
    assert capped["meta"]["truncated"] is True
    ctx.mirror.close()


async def test_tg_batch_max_bytes_truncation_floodgate_stop_and_timeout_budget(tmp_path: Path) -> None:
    # 1. max_bytes budget enforcement
    ctx_b, clients_b = _make_multi_env(tmp_path / "bytes")
    cl_b = clients_b["personal"]
    alice = _make_user(101, "Alice")
    cl_b.entities[101] = alice
    cl_b.messages_by_chat[101] = [
        _make_msg(i, 101, f"msg-{i}-" + ("X" * 400), sender=alice) for i in range(1, 51)
    ]

    trimmed_raw = await tg_batch_impl(
        ctx_b,
        steps=[{"id": "big", "tool": "messages", "args": {"chat": 101, "limit": 50}}],
        max_bytes=4096,
    )
    assert isinstance(trimmed_raw, str)
    assert len(trimmed_raw.encode("utf-8")) <= 4096
    trimmed = json.loads(trimmed_raw)
    assert trimmed["ok"] is True
    assert trimmed["meta"]["truncated"] is True
    assert trimmed["meta"]["trimmed_for_max_bytes"] is True
    assert len(trimmed["data"]["results"]["big"]["messages"]) < 50
    ctx_b.mirror.close()

    # 2. FloodGate graceful partial stop inside for_each
    ctx_fg, clients_fg = _make_multi_env(
        tmp_path / "fg",
        flood_limits={"history": RateLimitSpec(max_calls=2, window_sec=60.0)},
    )
    cl_fg = clients_fg["personal"]
    for cid in (101, 102, 103, 104):
        u = _make_user(cid, f"User{cid}")
        m = _make_msg(1, cid, f"hello-{cid}", sender=u)
        cl_fg.entities[cid] = u
        cl_fg.messages_by_chat[cid] = [m]
        cl_fg.dialogs.append(_make_dialog(u, unread_count=1, last_msg=m))

    fg_raw = await tg_batch_impl(
        ctx_fg,
        steps=[
            {"id": "c", "tool": "chats", "args": {"unread_only": True}},
            {
                "id": "m",
                "tool": "messages",
                "for_each": "$c.chats",
                "args": {"chat": "$item.id", "limit": 5},
            },
            # Must NOT execute once for_each stopped due to rate limit!
            {"id": "h", "tool": "health"},
        ],
    )
    assert isinstance(fg_raw, str)
    fg = json.loads(fg_raw)
    assert fg["ok"] is True
    assert len(fg["data"]["results"]["m"]) == 2
    assert "h" not in fg["data"]["results"]
    assert fg["meta"]["truncated"] is True
    assert fg["meta"]["stopped_reason"] == "rate_limited"
    assert fg["meta"]["retry_after_sec"] > 0
    ctx_fg.mirror.close()

    # 3. Timeout budget graceful stop (< 3s remaining)
    ctx_t, _ = _make_multi_env(tmp_path / "timeout", tool_timeout_sec=10.0)
    near_expired = CallTimer(timeout_sec=10.0, started_monotonic=time.monotonic() - 8.5)
    t_raw = await tg_batch_impl(
        ctx_t,
        timer=near_expired,
        steps=[{"id": "h", "tool": "health"}],
    )
    assert isinstance(t_raw, str)
    t_resp = json.loads(t_raw)
    assert t_resp["ok"] is True
    assert t_resp["data"]["results"] == {}
    assert t_resp["meta"]["truncated"] is True
    assert t_resp["meta"]["stopped_reason"] == "timeout_budget"
    ctx_t.mirror.close()


async def test_batch_accepts_legacy_tg_prefix_and_custom_tool_prefix_aliases(tmp_path: Path) -> None:
    from dataclasses import replace

    ctx, clients = _make_multi_env(tmp_path)
    alice = _make_user(101, "Alice")
    clients["personal"].entities[101] = alice
    clients["personal"].dialogs.append(_make_dialog(alice, unread_count=1))

    # Legacy tg_* aliases are accepted smoothly inside batch steps.
    raw = await tg_batch_impl(
        ctx,
        steps=[
            {"id": "c", "tool": "tg_chats", "args": {"limit": 5}, "select": ["id", "title"]},
            {"id": "h", "tool": "tg_health"},
        ],
    )
    assert isinstance(raw, str)
    resp = json.loads(raw)
    assert resp["ok"] is True
    assert resp["data"]["results"]["c"]["chats"] == [{"id": 101, "title": "Alice"}]
    assert resp["data"]["results"]["h"]["default_account"] == "personal"

    # Legacy prefixed forbidden tools remain forbidden.
    for forbidden in ("tg_send", "tg_watch", "tg_batch"):
        with pytest.raises(GramgrepError) as exc_info:
            await tg_batch_impl(ctx, steps=[{"id": "bad", "tool": forbidden}])
        assert exc_info.value.code == "BATCH_TOOL_FORBIDDEN"

    # Custom TG_TOOL_PREFIX (e.g. "my_") is also accepted in step.tool.
    ctx_custom = replace(ctx, config=replace(ctx.config, tool_prefix="my_"))
    raw_custom = await tg_batch_impl(
        ctx_custom,
        steps=[{"id": "h", "tool": "my_health"}],
    )
    assert isinstance(raw_custom, str)
    resp_custom = json.loads(raw_custom)
    assert resp_custom["ok"] is True
    assert resp_custom["data"]["results"]["h"]["security"]["tool_prefix"] == "my_"
    ctx.mirror.close()
