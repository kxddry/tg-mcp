"""Unit tests for gramgrep.syncer.MirrorSyncer."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import events
from telethon.tl import types

from gramgrep.config import AccountConfig, MirrorConfig
from gramgrep.mirror import MirrorStore
from gramgrep.models import GramgrepError
from gramgrep.security import ChatAccessPolicy
from gramgrep.sql_guard import execute_readonly_sql
from gramgrep.syncer import MirrorSyncer


class FakeFloodWaitError(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


FakeFloodWaitError.__name__ = "FloodWaitError"


class FakeBus:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(self, **kwargs: Any) -> dict[str, Any]:
        self.events.append(kwargs)
        return kwargs


class FakeFloodGate:
    def __init__(self, *, fail_on_call: int | None = None) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.flood_waits: list[tuple[str, str, float]] = []
        self._fail_on_call = fail_on_call

    async def acquire(
        self,
        account: str,
        category: str,
        *,
        peer_key: str | None = None,
    ) -> None:
        self.calls.append((account, category, peer_key))
        if self._fail_on_call is not None and len(self.calls) >= self._fail_on_call:
            raise GramgrepError("RATE_LIMITED", "Budget exhausted", retry_after_sec=12.0)

    def record_flood_wait(self, account: str, category: str, seconds: float) -> None:
        self.flood_waits.append((account, category, seconds))


class FakeClient:
    def __init__(
        self,
        *,
        dialogs: list[Any] | None = None,
        messages_by_chat: dict[int, list[Any]] | None = None,
        drafts: list[Any] | None = None,
        raise_on_chat: dict[int, Exception] | None = None,
    ) -> None:
        self._dialogs = dialogs or []
        self._messages_by_chat = messages_by_chat or {}
        self._drafts = drafts or []
        self._raise_on_chat = raise_on_chat or {}
        self.handlers: list[tuple[Any, Any]] = []
        self.iter_messages_calls: list[tuple[Any, int | None, int | None]] = []

    def add_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers = [(cb, b) for cb, b in self.handlers if not (cb is callback and b is builder)]

    async def emit(self, builder_cls: type, event: Any) -> None:
        for cb, builder in list(self.handlers):
            if type(builder) is builder_cls:
                await cb(event)

    async def iter_dialogs(self, limit: int | None = None):
        items = self._dialogs[:limit] if limit is not None else self._dialogs
        for d in items:
            yield d

    async def iter_messages(
        self,
        entity: Any,
        limit: int | None = None,
        reply_to: int | None = None,
    ):
        from gramgrep.tools.serializers import entity_id as _entity_id

        cid = _entity_id(entity)
        if cid is None:
            cid = entity
        self.iter_messages_calls.append((cid, limit, reply_to))
        if cid in self._raise_on_chat:
            raise self._raise_on_chat[cid]
        msgs = list(self._messages_by_chat.get(cid, []))
        if reply_to is not None:
            msgs = [
                m
                for m in msgs
                if getattr(m, "topic_id", None) == reply_to or getattr(m, "id", None) == reply_to
            ]
        if limit is not None:
            msgs = msgs[:limit]
        for m in msgs:
            yield m

    async def get_drafts(self) -> list[Any]:
        return list(self._drafts)


@dataclass
class FakeRuntime:
    config: AccountConfig
    client: Any
    user_id: int = 1000
    username: str = "ivan"
    name: str = "Ivan"
    is_premium: bool = True


class FakePool:
    def __init__(self, runtimes: list[FakeRuntime]) -> None:
        self._runtimes = runtimes
        self.resolved_peers: list[tuple[str, int]] = []

    def iter_ready_runtimes(self) -> list[FakeRuntime]:
        return list(self._runtimes)

    async def ensure_connected(self, account: str) -> tuple[str, Any]:
        for rt in self._runtimes:
            if rt.config.label == account:
                return rt.config.label, rt.client
        raise GramgrepError("ACCOUNT_NOT_READY", f"Unknown account {account}")

    async def resolve_peer(self, client: Any, account: str, chat_id: int) -> int:
        del client
        self.resolved_peers.append((account, chat_id))
        return chat_id


def _make_config(db_path: Path, **overrides: Any) -> MirrorConfig:
    defaults = dict(
        db_path=db_path,
        retention_days=90,
        boot_chats=10,
        boot_messages_per_chat=20,
        sync_enabled=True,
        periodic_refresh_sec=60,
    )
    defaults.update(overrides)
    return MirrorConfig(**defaults)


def _make_msg(
    chat_id: int,
    msg_id: int,
    text: str,
    *,
    sender_id: int = 42,
    sender_name: str = "Alice",
    out: bool = False,
    topic_id: int | None = None,
    date: datetime | None = None,
    entities: list[Any] | None = None,
    mentioned: bool = False,
    edit_date: datetime | None = None,
) -> SimpleNamespace:
    sender = SimpleNamespace(
        id=sender_id,
        first_name=sender_name,
        last_name=None,
        username=sender_name.lower(),
        bot=False,
    )
    reply_to = (
        types.MessageReplyHeader(forum_topic=True, reply_to_top_id=topic_id, reply_to_msg_id=topic_id)
        if topic_id is not None
        else None
    )
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        raw_text=text,
        text=text,
        sender=sender,
        sender_id=sender_id,
        out=out,
        date=date or datetime.now(UTC),
        edit_date=edit_date,
        reply_to=reply_to,
        reply_to_msg_id=topic_id,
        entities=entities or [],
        mentioned=mentioned,
        topic_id=topic_id,
        photo=None,
        voice=None,
        video_note=None,
        video=None,
        audio=None,
        gif=None,
        sticker=None,
        poll=None,
        geo=None,
        contact=None,
        document=None,
        media=None,
        views=None,
        forwards=None,
        pinned=False,
    )


async def test_sync_account_once_respects_policy_muted_archived_and_prunes(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    now = datetime.now(UTC)
    old_date = now - timedelta(days=120)

    # 1: active allowed DM, 2: muted allowed group, 3: archived allowed group, 4: disallowed DM
    active_entity = SimpleNamespace(id=101, first_name="Alex", last_name="M", username="alex", bot=False)
    muted_entity = SimpleNamespace(
        id=-200, title="Noisy Group", username="noisy", megagroup=True, forum=False
    )
    archived_entity = SimpleNamespace(
        id=-300, title="Old Archive", username=None, megagroup=True, forum=False
    )
    blocked_entity = SimpleNamespace(id=999, first_name="Secret", username="secret", bot=False)

    dialogs = [
        SimpleNamespace(
            id=101,
            title="Alex M",
            entity=active_entity,
            is_user=True,
            is_group=False,
            is_channel=False,
            is_muted=False,
            archived=False,
            unread_count=1,
            message=_make_msg(101, 10, "Latest from Alex", sender_id=101, sender_name="Alex", date=now),
        ),
        SimpleNamespace(
            id=-200,
            title="Noisy Group",
            entity=muted_entity,
            is_user=False,
            is_group=True,
            is_channel=False,
            dialog=SimpleNamespace(notify_settings=SimpleNamespace(silent=True, mute_until=None)),
            archived=False,
            unread_count=20,
            message=_make_msg(-200, 50, "Muted latest", sender_id=77, sender_name="Bob", date=now),
        ),
        SimpleNamespace(
            id=-300,
            title="Old Archive",
            entity=archived_entity,
            is_user=False,
            is_group=True,
            is_channel=False,
            is_muted=False,
            archived=True,
            folder_id=1,
            unread_count=0,
            message=None,
        ),
        SimpleNamespace(
            id=999,
            title="Secret",
            entity=blocked_entity,
            is_user=True,
            is_muted=False,
            archived=False,
            unread_count=0,
            message=_make_msg(999, 1, "Must not be mirrored", sender_id=999, date=now),
        ),
    ]

    # Message with emoji surrogate pair before URL to verify UTF-16 offset extraction
    url_text = "🔥 Check https://tg.dev/docs now"
    # "🔥" is 2 UTF-16 code units; " Check " is 7 -> offset = 9, len("https://tg.dev/docs") = 19
    url_entities = [
        types.MessageEntityUrl(offset=9, length=19),
        types.MessageEntityCustomEmoji(offset=0, length=2, document_id=55555),
    ]

    messages_by_chat = {
        101: [
            _make_msg(101, 10, "Latest from Alex", sender_id=101, sender_name="Alex", date=now),
            _make_msg(101, 9, url_text, sender_id=101, sender_name="Alex", date=now, entities=url_entities),
        ],
        -200: [_make_msg(-200, 49, "Should not backfill muted", date=now)],
        -300: [_make_msg(-300, 1, "Should not backfill archived", date=now)],
        999: [_make_msg(999, 1, "Disallowed", date=now)],
    }

    # Draft on real Telethon Channel to verify marked peer_id (-1000000000789)
    channel_entity = types.Channel(
        id=789,
        title="Allowed Channel",
        photo=types.ChatPhotoEmpty(),
        date=now,
    )
    drafts = [
        SimpleNamespace(chat_id=101, raw_text="Draft for Alex", is_empty=False, reply_to_msg_id=10, date=now),
        SimpleNamespace(entity=channel_entity, raw_text="Channel draft", is_empty=False, date=now),
        SimpleNamespace(chat_id=999, raw_text="Blocked draft", is_empty=False, date=now),
        SimpleNamespace(chat_id=101, raw_text="", is_empty=True, date=now),
    ]

    client = FakeClient(dialogs=dialogs, messages_by_chat=messages_by_chat, drafts=drafts)
    runtime = FakeRuntime(
        config=AccountConfig(label="main", api_id=1, api_hash="hash"),
        client=client,
    )
    pool = FakePool([runtime])
    bus = FakeBus()
    floodgate = FakeFloodGate()
    # Allow 101, -200, -300, and the Telethon channel -1000000000789; block 999
    policy = ChatAccessPolicy(["101", "-200", "-300", "-1000000000789"])

    with MirrorStore(db_path, retention_days=90) as store:
        # Seed an old message that prune_old() must remove
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": 101,
                    "msg_id": 1,
                    "date_utc": old_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "text": "ancient",
                }
            ],
        )
        syncer = MirrorSyncer(pool, store, bus, floodgate, policy, _make_config(db_path))
        summary = await syncer.sync_account_once(runtime)

        assert summary["chats"] == 3  # 101, -200, -300 (999 excluded)
        assert summary["drafts"] == 2  # 101 + channel -1000000000789
        assert summary["pruned"] == 1
        # Active backfill only ran for chat 101 (NOT muted -200, NOT archived -300, NOT disallowed 999)
        assert [c[0] for c in client.iter_messages_calls] == [101]

        # Inspect persisted data directly via sql_guard (with open policy)
        # Includes allowed draft peer -1000000000789 upserted during draft sync
        chats_res = execute_readonly_sql(db_path, "SELECT chat_id FROM chats ORDER BY chat_id")
        assert [r[0] for r in chats_res["rows"]] == [-1000000000789, -300, -200, 101]

        msgs_res = execute_readonly_sql(
            db_path,
            "SELECT chat_id, msg_id, links_json, custom_emojis_json FROM messages ORDER BY chat_id, msg_id",
        )
        ids = [(r[0], r[1]) for r in msgs_res["rows"]]
        assert (101, 9) in ids
        assert (101, 10) in ids
        assert (-200, 50) in ids  # free top message from dialog
        assert (-200, 49) not in ids  # muted chat was not backfilled
        assert (999, 1) not in ids
        assert (101, 1) not in ids  # pruned

        msg9 = [r for r in msgs_res["rows"] if r[0] == 101 and r[1] == 9][0]
        assert json.loads(msg9[2]) == ["https://tg.dev/docs"]
        assert json.loads(msg9[3]) == [{"document_id": 55555, "alt": "🔥"}]

        drafts_res = execute_readonly_sql(db_path, "SELECT chat_id, text FROM drafts ORDER BY chat_id")
        assert drafts_res["rows"] == [
            [-1000000000789, "Channel draft"],
            [101, "Draft for Alex"],
        ]

        st = syncer.status()
        assert st["enabled"] is True
        assert st["last_sync_utc"] is not None
        assert st["last_error"] is None
        assert st["synced_chats"] == 3
        assert st["synced_messages"] == summary["messages"]
        assert store.get_sync_state("last_sync:main") == st["last_sync_utc"]


async def test_sync_account_once_handles_rate_limit_and_floodwait_gracefully(tmp_path: Path) -> None:
    db_path = tmp_path / "rl.sqlite3"
    now = datetime.now(UTC)
    dialogs = [
        SimpleNamespace(
            id=10,
            title="Chat 10",
            entity=SimpleNamespace(id=10, first_name="A"),
            is_user=True,
            is_muted=False,
            archived=False,
            message=None,
        ),
        SimpleNamespace(
            id=20,
            title="Chat 20",
            entity=SimpleNamespace(id=20, first_name="B"),
            is_user=True,
            is_muted=False,
            archived=False,
            message=None,
        ),
    ]
    client = FakeClient(
        dialogs=dialogs,
        messages_by_chat={10: [_make_msg(10, 1, "hi", date=now)], 20: [_make_msg(20, 2, "yo", date=now)]},
    )
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])
    # Fail on 3rd acquire: 1=dialogs, 2=draft, 3=history(10) -> RATE_LIMITED
    floodgate = FakeFloodGate(fail_on_call=3)

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(pool, store, FakeBus(), floodgate, ChatAccessPolicy([]), _make_config(db_path))
        summary = await syncer.sync_account_once(runtime)
        assert summary["chats"] == 2
        assert summary["messages"] == 0
        assert client.iter_messages_calls == []

    # FloodWaitError during chat backfill records cooldown and exits cleanly
    client_fw = FakeClient(
        dialogs=dialogs,
        raise_on_chat={10: FakeFloodWaitError(35)},
    )
    runtime_fw = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client_fw)
    fg_fw = FakeFloodGate()
    with MirrorStore(tmp_path / "fw.sqlite3") as store2:
        syncer2 = MirrorSyncer(
            FakePool([runtime_fw]),
            store2,
            FakeBus(),
            fg_fw,
            ChatAccessPolicy([]),
            _make_config(tmp_path / "fw.sqlite3"),
        )
        summary2 = await syncer2.sync_account_once(runtime_fw)
        assert summary2["chats"] == 2
        assert fg_fw.flood_waits == [("main", "history", 35.0)]


async def test_sync_chat_on_demand_policy_and_topics(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_chat.sqlite3"
    now = datetime.now(UTC)
    client = FakeClient(
        messages_by_chat={
            -100500: [
                _make_msg(-100500, 11, "Allowed topic msg", topic_id=5, date=now),
                _make_msg(-100500, 12, "Forbidden topic msg", topic_id=9, date=now),
            ]
        }
    )
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])
    policy = ChatAccessPolicy(["-100500:5"])

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(pool, store, FakeBus(), FakeFloodGate(), policy, _make_config(db_path))

        # Disallowed chat raises CHAT_ACCESS_DENIED
        with pytest.raises(GramgrepError) as exc_info:
            await syncer.sync_chat("main", 999999)
        assert exc_info.value.code == "CHAT_ACCESS_DENIED"

        # Allowed topic-scoped chat only stores topic 5
        synced = await syncer.sync_chat("main", -100500, limit=25)
        assert synced == 1
        assert pool.resolved_peers == [("main", -100500)]
        rows = execute_readonly_sql(db_path, "SELECT msg_id, topic_id FROM messages")["rows"]
        assert rows == [[11, 5]]


async def test_live_events_new_edit_delete_and_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "live.sqlite3"
    now = datetime.now(UTC)
    client = FakeClient()
    runtime = FakeRuntime(
        config=AccountConfig(label="main", api_id=1, api_hash="h"),
        client=client,
        username="ivan",
    )
    pool = FakePool([runtime])
    bus = FakeBus()
    policy = ChatAccessPolicy(["101", "-500:7"])

    with MirrorStore(db_path) as store:
        # sync_enabled=False tests live handlers attach even without background polling
        syncer = MirrorSyncer(
            pool,
            store,
            bus,
            FakeFloodGate(),
            policy,
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()
        assert len(client.handlers) == 4
        assert syncer.status()["running"] is False

        # 1. Incoming DM NewMessage -> stored, chat touched, addressed=True
        dm_chat = SimpleNamespace(id=101, first_name="Elena", last_name=None, username="elena", bot=False)
        dm_msg = _make_msg(101, 501, "Привет Иван!", sender_id=101, sender_name="Elena", date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(chat_id=101, chat=dm_chat, sender=dm_msg.sender, message=dm_msg),
        )

        # 2. Disallowed chat NewMessage -> ignored completely
        blocked_msg = _make_msg(888, 1, "Secret leak", sender_id=888, date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(
                chat_id=888,
                chat=SimpleNamespace(id=888, first_name="X"),
                sender=blocked_msg.sender,
                message=blocked_msg,
            ),
        )

        # 3. Topic-scoped forum chat: wrong topic ignored, allowed topic with @ivan mention stored & addressed=True
        forum_chat = SimpleNamespace(id=-500, title="Forum", megagroup=True, forum=True)
        wrong_topic = _make_msg(-500, 601, "Wrong topic", topic_id=99, date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(chat_id=-500, chat=forum_chat, sender=wrong_topic.sender, message=wrong_topic),
        )
        right_topic = _make_msg(-500, 602, "Hey @Ivan check this", topic_id=7, date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(chat_id=-500, chat=forum_chat, sender=right_topic.sender, message=right_topic),
        )

        # 4. MessageEdited updates text and FTS5 + emits kind="edit"
        edited_dm = _make_msg(
            101,
            501,
            "Исправленный текст сообщения",
            sender_id=101,
            sender_name="Elena",
            date=now,
            edit_date=now,
        )
        await client.emit(
            events.MessageEdited,
            SimpleNamespace(chat_id=101, chat=dm_chat, sender=edited_dm.sender, message=edited_dm),
        )

        # 5. MessageDeleted marks is_deleted=1 and emits kind="delete"
        await client.emit(
            events.MessageDeleted,
            SimpleNamespace(chat_id=101, deleted_ids=[501]),
        )

        # Verify MirrorStore contents
        rows = execute_readonly_sql(
            db_path,
            "SELECT chat_id, msg_id, text, is_deleted FROM messages ORDER BY chat_id, msg_id",
        )["rows"]
        assert rows == [
            [-500, 602, "Hey @Ivan check this", 0],
            [101, 501, "Исправленный текст сообщения", 1],
        ]

        # Verify FTS5 reflects edited text
        fts = execute_readonly_sql(
            db_path,
            "SELECT m.msg_id FROM messages_fts f JOIN messages m ON m.rowid=f.rowid WHERE messages_fts MATCH 'исправленный'",
        )["rows"]
        assert fts == [[501]]

        # Verify EventBus payloads
        assert [(e["kind"], e["chat_id"], e["msg_id"]) for e in bus.events] == [
            ("new", 101, 501),
            ("new", -500, 602),
            ("edit", 101, 501),
            ("delete", 101, 501),
        ]
        assert bus.events[0]["addressed"] is True
        assert bus.events[1]["addressed"] is True
        assert bus.events[1]["topic_id"] == 7

        await syncer.stop()
        assert client.handlers == []


async def test_background_sync_loop_start_and_clean_stop(tmp_path: Path) -> None:
    db_path = tmp_path / "bg.sqlite3"
    now = datetime.now(UTC)
    client = FakeClient(
        dialogs=[
            SimpleNamespace(
                id=10,
                title="Peer",
                entity=SimpleNamespace(id=10, first_name="Peer"),
                is_user=True,
                is_muted=False,
                archived=False,
                message=_make_msg(10, 1, "hello loop", date=now),
            )
        ],
        messages_by_chat={10: [_make_msg(10, 1, "hello loop", date=now)]},
    )
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(
            pool,
            store,
            FakeBus(),
            FakeFloodGate(),
            ChatAccessPolicy([]),
            _make_config(db_path, sync_enabled=True, periodic_refresh_sec=300),
        )
        await syncer.start()
        assert syncer.status()["running"] is True

        # Wait briefly for initial bootstrap pass to complete
        for _ in range(50):
            if syncer.status()["last_sync_utc"] is not None:
                break
            await asyncio.sleep(0.01)

        assert syncer.status()["last_sync_utc"] is not None
        assert syncer.status()["synced_chats"] >= 1

        await syncer.stop()
        assert syncer.status()["running"] is False
        assert client.handlers == []


async def test_syncer_handles_three_tuple_ensure_connected_and_real_bus_and_floodgate(
    tmp_path: Path,
) -> None:
    """Verify compatibility with ClientPool's 3-tuple ensure_connected, real EventBus, and real FloodGate."""
    from gramgrep.event_bus import EventBus
    from gramgrep.floodgate import FloodGate

    db_path = tmp_path / "integ.sqlite3"
    now = datetime.now(UTC)
    client = FakeClient(messages_by_chat={777: [_make_msg(777, 1, "on-demand msg", date=now)]})
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)

    class ThreeTuplePool:
        def iter_ready_runtimes(self) -> list[FakeRuntime]:
            return [runtime]

        async def ensure_connected(self, account: str) -> tuple[str, Any, FakeRuntime]:
            return runtime.config.label, runtime.client, runtime

    bus = EventBus()
    floodgate = FloodGate()

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(
            ThreeTuplePool(),
            store,
            bus,
            floodgate,
            ChatAccessPolicy([]),
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()
        synced = await syncer.sync_chat("main", 777, limit=10)
        assert synced == 1

        # Emit live event and consume via real EventBus.wait()
        dm_chat = SimpleNamespace(id=777, first_name="Real", username="realuser", bot=False)
        live_msg = _make_msg(777, 2, "Live ping", sender_id=777, sender_name="Real", date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(chat_id=777, chat=dm_chat, sender=live_msg.sender, message=live_msg),
        )
        waited = await bus.wait(account="main", chat_id=777, after_seq=0, timeout_sec=0.1)
        assert len(waited["events"]) == 1
        assert waited["events"][0]["kind"] == "new"
        assert waited["events"][0]["msg_id"] == 2
        assert waited["events"][0]["addressed"] is True
        assert waited["events"][0]["chat_username"] == "realuser"

        await syncer.stop()


async def test_unscoped_delete_suppressed_from_event_bus_when_policy_enabled(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "del_policy.sqlite3"
    now = datetime.now(UTC)
    client = FakeClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])
    bus = FakeBus()
    policy = ChatAccessPolicy(["101"])

    with MirrorStore(db_path) as store:
        store.upsert_messages(
            "main",
            [
                {"chat_id": 101, "msg_id": 50, "date_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "text": "dm"},
                {
                    "chat_id": 999,
                    "msg_id": 51,
                    "date_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "text": "disallowed dm",
                },
                {
                    "chat_id": -1001234567890,
                    "msg_id": 50,
                    "date_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "text": "chan",
                },
            ],
        )
        syncer = MirrorSyncer(
            pool,
            store,
            bus,
            FakeFloodGate(),
            policy,
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()

        # Unscoped delete (chat_id=None):
        # - msg 50 belongs to ALLOWED DM 101 -> resolved via find_message_chats and emitted with chat_id=101 (NOT 0!)
        # - msg 51 belongs to DISALLOWED DM 999 -> suppressed by policy!
        # - msg 9999 is unknown under active allowlist -> suppressed (must NOT emit chat_id=0)!
        await client.emit(
            events.MessageDeleted,
            SimpleNamespace(chat_id=None, deleted_ids=[50, 51, 9999]),
        )
        assert [(e["kind"], e["chat_id"], e["msg_id"]) for e in bus.events] == [
            ("delete", 101, 50),
        ]

        # Mirror updated DM chats 101 & 999, left channel -1001234567890 untouched
        rows = execute_readonly_sql(
            db_path,
            "SELECT chat_id, msg_id, is_deleted FROM messages ORDER BY chat_id, msg_id",
        )["rows"]
        assert rows == [[-1001234567890, 50, 0], [101, 50, 1], [999, 51, 1]]

        # Scoped delete on allowed chat with chat_username populates chat_username on EventBus
        await client.emit(
            events.MessageDeleted,
            SimpleNamespace(
                chat_id=101,
                chat=SimpleNamespace(id=101, first_name="Alex", username="alex_dm"),
                deleted_ids=[50],
            ),
        )
        assert len(bus.events) == 2
        assert bus.events[1]["kind"] == "delete"
        assert bus.events[1]["chat_id"] == 101
        assert bus.events[1]["chat_username"] == "alex_dm"
        await syncer.stop()


async def test_draft_sync_uses_get_all_drafts_request_preserves_topic_and_enforces_policy(
    tmp_path: Path,
) -> None:
    from telethon.tl import functions

    db_path = tmp_path / "drafts_tl.sqlite3"
    now = datetime.now(UTC)

    forum_chan = types.Channel(
        id=500,
        title="Forum Group",
        photo=types.ChatPhotoEmpty(),
        date=now,
        username="forumgrp",
        megagroup=True,
        forum=True,
    )
    blocked_user = types.User(id=999, first_name="Blocked", username="blocked")
    allowed_user = types.User(id=101, first_name="Alex", username="alex")

    class CallableDraftClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.raw_requests: list[Any] = []

        async def __call__(self, request: Any) -> Any:
            self.raw_requests.append(request)
            if isinstance(request, functions.messages.GetAllDraftsRequest):
                return types.Updates(
                    updates=[
                        # Allowed topic 7 in forum -1000000000500
                        types.UpdateDraftMessage(
                            peer=types.PeerChannel(channel_id=500),
                            top_msg_id=7,
                            draft=types.DraftMessage(
                                message="Topic 7 draft",
                                date=now,
                                reply_to=types.InputReplyToMessage(reply_to_msg_id=77, top_msg_id=7),
                            ),
                        ),
                        # Disallowed topic 9 in forum -1000000000500
                        types.UpdateDraftMessage(
                            peer=types.PeerChannel(channel_id=500),
                            top_msg_id=9,
                            draft=types.DraftMessage(message="Topic 9 forbidden", date=now),
                        ),
                        # Chat-level draft (no top_msg_id) in topic-scoped forum -> forbidden
                        types.UpdateDraftMessage(
                            peer=types.PeerChannel(channel_id=500),
                            top_msg_id=None,
                            draft=types.DraftMessage(message="No topic forbidden", date=now),
                        ),
                        # Disallowed chat
                        types.UpdateDraftMessage(
                            peer=types.PeerUser(user_id=999),
                            draft=types.DraftMessage(message="Blocked user draft", date=now),
                        ),
                        # Empty draft (must be ignored)
                        types.UpdateDraftMessage(
                            peer=types.PeerUser(user_id=101),
                            draft=types.DraftMessageEmpty(date=now),
                        ),
                        # Allowed DM draft
                        types.UpdateDraftMessage(
                            peer=types.PeerUser(user_id=101),
                            draft=types.DraftMessage(message="Allowed DM draft", date=now),
                        ),
                    ],
                    users=[blocked_user, allowed_user],
                    chats=[forum_chan],
                    date=now,
                    seq=1,
                )
            raise NotImplementedError(type(request).__name__)

    client = CallableDraftClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])
    policy = ChatAccessPolicy(["101", "-1000000000500:7"])

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(
            pool,
            store,
            FakeBus(),
            FakeFloodGate(),
            policy,
            _make_config(db_path, boot_chats=0),
        )
        summary = await syncer.sync_account_once(runtime)
        assert summary["drafts"] == 2
        assert any(isinstance(r, functions.messages.GetAllDraftsRequest) for r in client.raw_requests)

        rows = execute_readonly_sql(
            db_path,
            "SELECT chat_id, topic_id, text, reply_to_id FROM drafts ORDER BY chat_id, topic_id",
        )["rows"]
        assert rows == [
            [-1000000000500, 7, "Topic 7 draft", 77],
            [101, 0, "Allowed DM draft", None],
        ]


async def test_sync_account_once_skips_inaccessible_chat_warms_peers_and_handles_flood_premium(
    tmp_path: Path,
) -> None:
    import telethon.errors as te

    db_path = tmp_path / "resilience.sqlite3"
    now = datetime.now(UTC)
    old_date = now - timedelta(days=120)

    private_entity = SimpleNamespace(id=-1001, title="Private", username="priv_chan")
    ok_entity = SimpleNamespace(id=202, first_name="Bob", username="bob_ok")
    blocked_entity = SimpleNamespace(id=999, first_name="Denied", username="denied")

    dialogs = [
        SimpleNamespace(
            id=-1001,
            title="Private",
            entity=private_entity,
            is_channel=True,
            is_muted=False,
            archived=False,
            message=None,
        ),
        SimpleNamespace(
            id=202,
            title="Bob",
            entity=ok_entity,
            is_user=True,
            is_muted=False,
            archived=False,
            message=None,
        ),
        SimpleNamespace(
            id=999,
            title="Denied",
            entity=blocked_entity,
            is_user=True,
            is_muted=False,
            archived=False,
            message=None,
        ),
    ]

    client = FakeClient(
        dialogs=dialogs,
        messages_by_chat={202: [_make_msg(202, 5, "Still synced!", date=now)]},
        raise_on_chat={-1001: te.ChannelPrivateError(request=None)},
    )
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)

    class WarmingPool(FakePool):
        def __init__(self, runtimes: list[FakeRuntime]) -> None:
            super().__init__(runtimes)
            self.warmed: list[tuple[str, Any]] = []

        def warm_peer(self, account: str, entity: Any) -> None:
            self.warmed.append((account, entity))

    pool = WarmingPool([runtime])
    policy = ChatAccessPolicy(["-1001", "202"])

    with MirrorStore(db_path, retention_days=90) as store:
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": 202,
                    "msg_id": 1,
                    "date_utc": old_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "text": "stale",
                }
            ],
        )
        syncer = MirrorSyncer(pool, store, FakeBus(), FakeFloodGate(), policy, _make_config(db_path))
        summary = await syncer.sync_account_once(runtime)

        # Chat -1001 failed with ChannelPrivateError, yet chat 202 synced, prune_old ran, sync_state updated!
        assert summary["chats"] == 2
        assert summary["messages"] == 1
        assert summary["pruned"] == 1
        assert store.get_sync_state("last_sync:main") is not None
        # Only allowed entities were warmed (blocked 999 was not)
        assert [e for _, e in pool.warmed] == [private_entity, ok_entity]

    # FloodPremiumWaitError during backfill must record cooldown cleanly
    client_prem = FakeClient(
        dialogs=dialogs[:2],
        raise_on_chat={-1001: te.FloodPremiumWaitError(request=None, capture=19)},
    )
    rt_prem = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client_prem)
    fg_prem = FakeFloodGate()
    with MirrorStore(tmp_path / "prem.sqlite3") as store_prem:
        syncer_prem = MirrorSyncer(
            FakePool([rt_prem]),
            store_prem,
            FakeBus(),
            fg_prem,
            ChatAccessPolicy([]),
            _make_config(tmp_path / "prem.sqlite3"),
        )
        await syncer_prem.sync_account_once(rt_prem)
        assert fg_prem.flood_waits == [("main", "history", 19.0)]


async def test_syncer_registers_with_pool_for_late_recovery_and_offloads_mirror_to_thread(
    tmp_path: Path,
) -> None:
    import threading

    from gramgrep.clients import ClientPool
    from gramgrep.config import AppConfig, HttpConfig, SecurityConfig, TranscribeConfig

    db_path = tmp_path / "thread_pool.sqlite3"
    now = datetime.now(UTC)
    main_thread_id = threading.get_ident()
    observed_threads: list[int] = []

    class TrackingMirror(MirrorStore):
        def upsert_messages(self, account, messages, *, chat_id=None):
            observed_threads.append(threading.get_ident())
            return super().upsert_messages(account, messages, chat_id=chat_id)

        def prune_old(self, retention_days=None):
            observed_threads.append(threading.get_ident())
            return super().prune_old(retention_days=retention_days)

    class RecoverableClient(FakeClient):
        def __init__(self) -> None:
            super().__init__(
                dialogs=[
                    SimpleNamespace(
                        id=10,
                        title="Peer",
                        entity=SimpleNamespace(id=10, first_name="Peer", username="peer10"),
                        is_user=True,
                        is_muted=False,
                        archived=False,
                        message=_make_msg(10, 1, "hi", date=now),
                    )
                ],
                messages_by_chat={10: [_make_msg(10, 1, "hi", date=now)]},
            )
            self._connected = False
            self.fail_connect = True

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            if self.fail_connect:
                raise RuntimeError("boot offline")
            self._connected = True

        async def disconnect(self) -> None:
            self._connected = False

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return SimpleNamespace(id=1, username="ivan", first_name="Ivan", last_name=None, premium=False)

    client = RecoverableClient()
    acc = AccountConfig(label="main", api_id=1, api_hash="h", session_path=tmp_path / "main")
    cfg = AppConfig(
        accounts=(acc,),
        default_account="main",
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
        mirror=_make_config(db_path, sync_enabled=False),
        http=HttpConfig(),
        connect_timeout_sec=1.0,
        connection_check_interval_sec=0.0,
    )
    pool = ClientPool(cfg, client_factory=lambda _: client)
    await pool.start()
    assert pool.iter_ready_runtimes() == []

    bus = FakeBus()
    with TrackingMirror(db_path) as store:
        syncer = MirrorSyncer(
            pool,
            store,
            bus,
            FakeFloodGate(),
            ChatAccessPolicy([]),
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()
        assert client.handlers == []

        # Account recovers later via ensure_connected -> ClientPool auto-attaches MirrorSyncer handlers!
        client.fail_connect = False
        _, _, rt = await pool.ensure_connected("main")
        assert len(client.handlers) == 4

        # Emit live event -> runs mirror writes off the event-loop thread and populates chat_username
        chat_obj = SimpleNamespace(id=10, first_name="Peer", username="peer10", bot=False)
        msg_obj = _make_msg(10, 2, "recovered live", sender_id=10, sender_name="Peer", date=now)
        await client.emit(
            events.NewMessage,
            SimpleNamespace(chat_id=10, chat=chat_obj, sender=msg_obj.sender, message=msg_obj),
        )
        assert len(bus.events) == 1
        assert bus.events[0]["chat_username"] == "peer10"

        # Also run sync_account_once and confirm mirror calls ran in worker threads
        await syncer.sync_account_once(rt)
        assert observed_threads
        assert all(tid != main_thread_id for tid in observed_threads)

        await syncer.stop()
    await pool.stop()


# ---------------------------------------------------------------------------
# Wave 1 / Agent 2: MTProto Accuracy & Honest Mirror Syncing Tests
# ---------------------------------------------------------------------------


def test_global_mute_tristate_and_3level_topic_chain() -> None:
    from gramgrep.tools.serializers import (
        is_dialog_muted,
        notify_category_for_chat_type,
        resolve_is_muted,
        serialize_topic,
    )

    assert notify_category_for_chat_type("channel") == "broadcasts"
    assert notify_category_for_chat_type("group") == "chats"
    assert notify_category_for_chat_type("supergroup") == "chats"
    assert notify_category_for_chat_type("user") == "users"
    assert notify_category_for_chat_type("bot") == "users"

    now_ts = 1_800_000_000.0
    future_dt = datetime.fromtimestamp(now_ts + 3600, tz=UTC)
    epoch_zero = datetime.fromtimestamp(0, tz=UTC)
    global_muted = {"silent": None, "mute_until": now_ts + 86400}
    global_unmuted = {"silent": False, "mute_until": 0.0}

    # Peer inherits muted global default when its own settings are None / empty
    assert resolve_is_muted(None, global_muted, now=now_ts) is True
    assert resolve_is_muted(types.PeerNotifySettings(), global_muted, now=now_ts) is True

    # Peer explicitly unmutes with mute_until=epoch 0 or silent=False despite muted global default
    assert (
        resolve_is_muted(types.PeerNotifySettings(mute_until=epoch_zero), global_muted, now=now_ts) is False
    )
    assert resolve_is_muted(types.PeerNotifySettings(silent=False), global_muted, now=now_ts) is False

    # Peer muted with silent=False AND future mute_until MUST still evaluate True!
    assert (
        resolve_is_muted(
            types.PeerNotifySettings(silent=False, mute_until=future_dt),
            global_unmuted,
            now=now_ts,
        )
        is True
    )
    assert resolve_is_muted(types.PeerNotifySettings(silent=True), global_unmuted, now=now_ts) is True

    # 3-level chain for forum topics: topic -> dialog -> global chats
    dialog_muted = types.PeerNotifySettings(mute_until=future_dt)
    dialog_empty = types.PeerNotifySettings()
    assert (
        resolve_is_muted(types.PeerNotifySettings(), global_unmuted, parent_settings=dialog_muted, now=now_ts)
        is True
    )
    assert (
        resolve_is_muted(
            types.PeerNotifySettings(mute_until=epoch_zero),
            global_muted,
            parent_settings=dialog_muted,
            now=now_ts,
        )
        is False
    )
    assert (
        resolve_is_muted(types.PeerNotifySettings(), global_muted, parent_settings=dialog_empty, now=now_ts)
        is True
    )

    # is_dialog_muted honors notify_defaults by chat_type
    group_entity = types.Channel(
        id=201,
        title="Team",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
    )
    dlg_inherit = SimpleNamespace(
        id=-1000000000201,
        entity=group_entity,
        dialog=SimpleNamespace(notify_settings=types.PeerNotifySettings()),
    )
    dlg_explicit_unmute = SimpleNamespace(
        id=-1000000000201,
        entity=group_entity,
        dialog=SimpleNamespace(notify_settings=types.PeerNotifySettings(mute_until=epoch_zero)),
    )
    defaults = {"chats": global_muted, "users": global_unmuted, "broadcasts": global_muted}
    assert is_dialog_muted(dlg_inherit, notify_defaults=defaults, now=now_ts) is True
    assert is_dialog_muted(dlg_explicit_unmute, notify_defaults=defaults, now=now_ts) is False

    # serialize_topic resolves 3-level mute + last_activity + last_message preview
    topic = types.ForumTopic(
        id=15,
        date=datetime(2026, 1, 1, 10, 0, 0, 555555, tzinfo=UTC),
        peer=types.PeerChannel(201),
        title="Backend",
        icon_color=0,
        top_message=500,
        read_inbox_max_id=495,
        read_outbox_max_id=490,
        unread_count=3,
        unread_mentions_count=1,
        unread_reactions_count=2,
        unread_poll_votes_count=0,
        from_id=types.PeerUser(11),
        notify_settings=types.PeerNotifySettings(mute_until=epoch_zero),
        closed=False,
        pinned=True,
        hidden=True,
    )
    top_msg = SimpleNamespace(
        id=500,
        date=datetime(2026, 12, 14, 15, 30, 0, 987654, tzinfo=UTC),
        from_id=types.PeerUser(11),
        out=False,
        raw_text="Deployed v2 to staging",
        media=None,
    )
    users_map = {11: types.User(id=11, first_name="Ivan", last_name="K")}
    td = serialize_topic(
        topic,
        messages_map={500: top_msg},
        users_map=users_map,
        dialog_notify_settings=dialog_muted,
        notify_defaults=defaults,
        now=now_ts,
    )
    assert td["is_muted"] is False  # explicit topic epoch-0 override beat muted dialog & global!
    assert td["is_hidden"] is True
    assert td["is_pinned"] is True
    assert td["unread_mentions_count"] == 1
    assert td["unread_reactions_count"] == 2
    assert td["read_inbox_max_id"] == 495
    assert td["created_at"] == "2026-01-01T10:00:00Z"  # microseconds stripped!
    assert td["last_activity"] == "2026-12-14T15:30:00Z"
    assert td["last_message"] == {
        "id": 500,
        "date": "2026-12-14T15:30:00Z",
        "sender": "Ivan K",
        "out": False,
        "text": "Deployed v2 to staging",
        "media": None,
    }


def test_forum_topic_and_reply_extraction_and_rich_message_serialization() -> None:
    from gramgrep.tools.serializers import (
        extract_media_info,
        extract_reply_to,
        extract_topic_and_reply,
        extract_topic_id,
        serialize_chat,
        serialize_folder,
        serialize_message,
        utc_iso,
    )

    dt = datetime(2026, 12, 14, 12, 0, 0, 654321, tzinfo=UTC)
    assert utc_iso(dt) == "2026-12-14T12:00:00Z"

    # 1. Plain message in non-General topic -> topic_id=42, reply_to=None (NOT 42!)
    plain_topic_msg = types.Message(
        id=100,
        peer_id=types.PeerChannel(500),
        date=dt,
        message="Hello topic",
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=42, reply_to_top_id=None),
    )
    assert extract_topic_and_reply(plain_topic_msg, is_forum=True) == (42, None)
    assert extract_topic_id(plain_topic_msg, is_forum=True) == 42
    assert extract_reply_to(plain_topic_msg, is_forum=True) is None

    # 2. Real reply inside non-General topic -> topic_id=42, reply_to=99
    reply_in_topic = types.Message(
        id=101,
        peer_id=types.PeerChannel(500),
        date=dt,
        message="Replying!",
        reply_to=types.MessageReplyHeader(
            forum_topic=True,
            reply_to_msg_id=99,
            reply_to_top_id=42,
            quote_text="quoted snippet",
        ),
    )
    assert extract_topic_and_reply(reply_in_topic, is_forum=True) == (42, 99)
    s_rep = serialize_message(reply_in_topic, chat_id=-1000000000500, chat_username="devforum", is_forum=True)
    assert s_rep["topic_id"] == 42
    assert s_rep["reply_to"] == 99
    assert s_rep["reply_quote"] == "quoted snippet"
    assert s_rep["link"] == "https://t.me/devforum/42/101"

    # Private supergroup forum deep link (no username)
    s_priv = serialize_message(reply_in_topic, chat_id=-1000000000500, is_forum=True)
    assert s_priv["link"] == "https://t.me/c/500/42/101"

    # 3. General topic plain message (reply_to=None) and General topic real reply
    gen_plain = types.Message(id=5, peer_id=types.PeerChannel(500), date=dt, message="General msg")
    assert extract_topic_and_reply(gen_plain, is_forum=True) == (1, None)
    assert extract_topic_and_reply(gen_plain, is_forum=False) == (None, None)
    s_gen = serialize_message(gen_plain, chat_id=-1000000000500, is_forum=True)
    assert s_gen["topic_id"] == 1
    assert s_gen["reply_to"] is None
    assert s_gen["link"] == "https://t.me/c/500/5"  # General topic omits /1/

    gen_reply = types.Message(
        id=6,
        peer_id=types.PeerChannel(500),
        date=dt,
        message="Reply in General",
        reply_to=types.MessageReplyHeader(forum_topic=False, reply_to_msg_id=5),
    )
    assert extract_topic_and_reply(gen_reply, is_forum=True) == (1, 5)

    # 4. MessageActionTopicCreate -> (msg.id, None) + action dict
    topic_create = types.MessageService(
        id=42,
        peer_id=types.PeerChannel(500),
        date=dt,
        action=types.MessageActionTopicCreate(title="Bugs", icon_color=0),
    )
    assert extract_topic_and_reply(topic_create, is_forum=True) == (42, None)
    s_tc = serialize_message(topic_create, chat_id=-1000000000500, is_forum=True)
    assert s_tc["topic_id"] == 42
    assert s_tc["reply_to"] is None
    assert s_tc["action"] == {"type": "topic_create", "title": "Bugs"}

    # 5. MessageActionPhoneCall + forwarded_from + grouped_id + mentioned + media_unread + reply_story_id
    call_msg = types.MessageService(
        id=70,
        peer_id=types.PeerUser(101),
        date=dt,
        action=types.MessageActionPhoneCall(
            call_id=1234,
            video=True,
            duration=88,
            reason=types.PhoneCallDiscardReasonMissed(),
        ),
    )
    s_call = serialize_message(call_msg, chat_id=101)
    assert s_call["action"] == {
        "type": "phone_call",
        "video": True,
        "duration": 88,
        "reason": "PhoneCallDiscardReasonMissed",
    }

    fwd_msg = types.Message(
        id=71,
        peer_id=types.PeerUser(101),
        date=dt,
        message="Forwarded album item",
        grouped_id=987654321,
        media=types.MessageMediaPhoto(),
        mentioned=True,
        media_unread=True,
        fwd_from=types.MessageFwdHeader(
            date=dt,
            from_id=types.PeerChannel(777),
            channel_post=12,
            post_author="Editor",
            saved_from_peer=types.PeerUser(101),
            saved_from_msg_id=5,
        ),
        reply_to=types.MessageReplyStoryHeader(peer=types.PeerUser(101), story_id=333),
    )
    s_fwd = serialize_message(fwd_msg, chat_id=101)
    assert s_fwd["grouped_id"] == 987654321
    assert s_fwd["mentioned"] is True
    assert s_fwd["media_unread"] is True
    assert s_fwd["reply_story_id"] == 333
    assert s_fwd["forwarded_from"] == {
        "from_id": -1000000000777,
        "date": "2026-12-14T12:00:00Z",
        "channel_post": 12,
        "post_author": "Editor",
        "saved_from_peer": 101,
        "saved_from_msg_id": 5,
    }

    # 6. Media precedence & rich extraction: WebPage BEFORE photo; Animated BEFORE video; poll/contact/venue/sticker
    wp_msg = types.Message(
        id=80,
        peer_id=types.PeerUser(101),
        date=dt,
        message="Read https://tg.dev",
        media=types.MessageMediaWebPage(
            webpage=types.WebPage(
                id=1,
                url="https://tg.dev",
                display_url="tg.dev",
                hash=0,
                site_name="TG",
                title="Docs",
                description="API reference",
                photo=types.Photo(id=1, access_hash=0, file_reference=b"", date=dt, sizes=[], dc_id=1),
            )
        ),
    )
    assert wp_msg.photo is not None  # Telethon's fallback trap!
    assert extract_media_info(wp_msg) == {
        "type": "webpage",
        "url": "https://tg.dev",
        "site_name": "TG",
        "title": "Docs",
        "description": "API reference",
    }

    gif_doc = types.Document(
        id=2,
        access_hash=0,
        file_reference=b"",
        date=dt,
        mime_type="video/mp4",
        size=1024,
        dc_id=1,
        attributes=[
            types.DocumentAttributeVideo(duration=3.5, w=320, h=240),
            types.DocumentAttributeAnimated(),
        ],
    )
    gif_info = extract_media_info(types.MessageMediaDocument(document=gif_doc))
    assert gif_info is not None and gif_info["type"] == "animation"

    sticker_doc = types.Document(
        id=3,
        access_hash=0,
        file_reference=b"",
        date=dt,
        mime_type="image/webp",
        size=512,
        dc_id=1,
        attributes=[types.DocumentAttributeSticker(alt="🚀", stickerset=types.InputStickerSetEmpty())],
    )
    st_info = extract_media_info(types.MessageMediaDocument(document=sticker_doc))
    assert st_info is not None and st_info["type"] == "sticker" and st_info["emoji"] == "🚀"

    poll_media = types.MessageMediaPoll(
        poll=types.Poll(
            id=1,
            question=types.TextWithEntities(text="Favorite DB?", entities=[]),
            answers=[
                types.PollAnswer(text=types.TextWithEntities(text="SQLite", entities=[]), option=b"0"),
                types.PollAnswer(text=types.TextWithEntities(text="Postgres", entities=[]), option=b"1"),
            ],
            hash=0,
            closed=False,
            quiz=True,
        ),
        results=types.PollResults(total_voters=42),
    )
    assert extract_media_info(poll_media) == {
        "type": "poll",
        "question": "Favorite DB?",
        "answers": [{"text": "SQLite", "option": "0"}, {"text": "Postgres", "option": "1"}],
        "closed": False,
        "quiz": True,
        "total_voters": 42,
    }

    contact_media = types.MessageMediaContact(
        phone_number="+79991112233", first_name="Ivan", last_name="K", vcard="", user_id=42
    )
    assert extract_media_info(contact_media) == {
        "type": "contact",
        "phone": "+79991112233",
        "first_name": "Ivan",
        "last_name": "K",
        "user_id": 42,
    }

    venue_media = types.MessageMediaVenue(
        geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=0),
        title="Red Square",
        address="Moscow",
        provider="foursquare",
        venue_id="v1",
        venue_type="plaza",
    )
    assert extract_media_info(venue_media) == {
        "type": "venue",
        "lat": 55.7558,
        "long": 37.6173,
        "title": "Red Square",
        "address": "Moscow",
    }

    # 7. serialize_folder resolves InputPeerSelf & detects DialogFilterChatlist
    f_std = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="Work", entities=[]),
        pinned_peers=[types.InputPeerSelf()],
        include_peers=[types.InputPeerSelf(), types.InputPeerUser(user_id=55, access_hash=0)],
        exclude_peers=[],
        groups=True,
        exclude_muted=True,
    )
    sf = serialize_folder(f_std, self_user_id=1000)
    assert sf["is_chatlist"] is False
    assert sf["include_peer_ids"] == [1000, 55]
    assert sf["pinned_peer_ids"] == [1000]
    assert sf["groups"] is True
    assert sf["exclude_muted"] is True
    assert sf["exclude_archived"] is False

    f_cl = types.DialogFilterChatlist(
        id=3,
        title=types.TextWithEntities(text="Shared", entities=[]),
        pinned_peers=[],
        include_peers=[types.InputPeerChannel(channel_id=500, access_hash=0)],
    )
    scl = serialize_folder(f_cl, self_user_id=1000)
    assert scl["is_chatlist"] is True
    assert scl["include_peer_ids"] == [-1000000000500]

    # 8. serialize_chat with dialog_override & forum_unread_override
    forum_ent = types.Channel(
        id=500, title="Eng", photo=types.ChatPhotoEmpty(), date=dt, megagroup=True, forum=True
    )
    tl_dlg = types.Dialog(
        peer=types.PeerChannel(500),
        top_message=999,
        read_inbox_max_id=950,
        read_outbox_max_id=990,
        unread_count=250,
        unread_mentions_count=2,
        unread_reactions_count=4,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(),
        pinned=True,
        unread_mark=True,
        view_forum_as_messages=False,
    )
    sc = serialize_chat(
        forum_ent,
        dialog_override=tl_dlg,
        folder_ids=[2],
        forum_unread_override=3,
    )
    assert sc["unread_count"] == 3
    assert sc["raw_dialog_unread_count"] == 250
    assert sc["is_pinned"] is True
    assert sc["unread_mark"] is True
    assert sc["unread_mentions_count"] == 2
    assert sc["unread_reactions_count"] == 4
    assert sc["read_inbox_max_id"] == 950
    assert sc["read_outbox_max_id"] == 990
    assert sc["folder_ids"] == [2]
    assert sc["last_msg_id"] == 999


async def test_sync_global_mute_folders_archived_forum_topics_and_reconciliation(
    tmp_path: Path,
) -> None:
    from telethon.tl import functions

    db_path = tmp_path / "full_sync.sqlite3"
    now = datetime(2026, 12, 14, 14, 0, 0, tzinfo=UTC)
    future_ts = datetime.now(UTC).timestamp() + 86400
    epoch_zero = datetime.fromtimestamp(0, tz=UTC)

    # Entities:
    # - Group A (id=301): inherits global chats mute -> muted -> skipped for backfill
    # - Forum B (id=302): explicitly unmuted (epoch 0) -> active, topics synced & unread reconciled
    # - Archived User C (id=401): fetched in archived=True metadata-only pass -> no backfill
    # - Draft-only User D (id=501): NOT in dialogs, present in GetAllDraftsRequest -> peer upserted!
    group_a = types.Channel(
        id=301, title="Muted By Default", photo=types.ChatPhotoEmpty(), date=now, megagroup=True
    )
    forum_b = types.Channel(
        id=302,
        title="Eng Forum",
        username="eng_forum",
        photo=types.ChatPhotoEmpty(),
        date=now,
        megagroup=True,
        forum=True,
    )
    archived_user = types.User(id=401, first_name="Old", last_name="Friend", username="oldfriend")
    draft_only_user = types.User(id=501, first_name="Draft", last_name="Peer", username="draftpeer")

    cid_a = -1000000000301
    cid_b = -1000000000302

    main_dialogs = [
        SimpleNamespace(
            id=cid_a,
            entity=group_a,
            input_entity=types.InputPeerChannel(301, 0),
            dialog=types.Dialog(
                peer=types.PeerChannel(301),
                top_message=10,
                read_inbox_max_id=8,
                read_outbox_max_id=10,
                unread_count=2,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),  # inherits global chats mute!
            ),
            message=types.Message(id=10, peer_id=types.PeerChannel(301), date=now, message="Muted chat msg"),
        ),
        SimpleNamespace(
            id=cid_b,
            entity=forum_b,
            input_entity=types.InputPeerChannel(302, 0),
            dialog=types.Dialog(
                peer=types.PeerChannel(302),
                top_message=200,
                read_inbox_max_id=100,
                read_outbox_max_id=190,
                unread_count=150,  # inflated Telegram forum unread count!
                unread_mentions_count=5,
                unread_reactions_count=1,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(mute_until=epoch_zero),  # explicit unmute!
                pinned=True,
                unread_mark=True,
            ),
            message=types.Message(
                id=200,
                peer_id=types.PeerChannel(302),
                date=now,
                message="Topic reply",
                reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=None),
            ),
        ),
    ]
    archived_dialogs = [
        SimpleNamespace(
            id=401,
            entity=archived_user,
            input_entity=types.InputPeerUser(401, 0),
            dialog=types.Dialog(
                peer=types.PeerUser(401),
                top_message=3,
                read_inbox_max_id=3,
                read_outbox_max_id=3,
                unread_count=0,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
                folder_id=1,
            ),
            message=types.Message(id=3, peer_id=types.PeerUser(401), date=now, message="Archived hi"),
        ),
    ]

    forum_msgs = [
        types.Message(
            id=200,
            peer_id=types.PeerChannel(302),
            date=now,
            message="Plain topic 10 message",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=None),
        ),
        types.Message(
            id=199,
            peer_id=types.PeerChannel(302),
            date=now,
            message="Plain General message",
        ),
        types.MessageService(
            id=198,
            peer_id=types.PeerChannel(302),
            date=now,
            action=types.MessageActionPhoneCall(
                call_id=55, video=False, duration=45, reason=types.PhoneCallDiscardReasonHangup()
            ),
        ),
    ]

    class FullClient(FakeClient):
        def __init__(self) -> None:
            super().__init__(
                messages_by_chat={cid_b: forum_msgs, 401: [_make_msg(401, 2, "Should not backfill")]}
            )
            self.dialog_archived_calls: list[bool | None] = []

        async def iter_dialogs(self, limit: int | None = None, archived: bool = False):
            self.dialog_archived_calls.append(archived)
            src = archived_dialogs if archived else main_dialogs
            for d in src[:limit]:
                yield d

        async def __call__(self, request: Any) -> Any:
            if isinstance(request, functions.messages.GetDialogFiltersRequest):
                return types.messages.DialogFilters(
                    filters=[
                        types.DialogFilterDefault(),
                        types.DialogFilter(
                            id=2,
                            title=types.TextWithEntities(text="Work", entities=[]),
                            pinned_peers=[types.InputPeerSelf()],
                            include_peers=[types.InputPeerChannel(302, 0)],
                            exclude_peers=[],
                            groups=True,
                            exclude_muted=True,
                            exclude_archived=True,
                        ),
                    ]
                )
            if isinstance(request, functions.messages.GetForumTopicsRequest):
                return types.messages.ForumTopics(
                    count=2,
                    topics=[
                        types.ForumTopic(
                            id=1,
                            date=now - timedelta(days=10),
                            peer=types.PeerChannel(302),
                            title="General",
                            icon_color=0,
                            top_message=199,
                            read_inbox_max_id=198,
                            read_outbox_max_id=199,
                            unread_count=1,
                            unread_mentions_count=0,
                            unread_reactions_count=0,
                            unread_poll_votes_count=0,
                            from_id=types.PeerUser(1000),
                            notify_settings=types.PeerNotifySettings(),
                        ),
                        types.ForumTopic(
                            id=10,
                            date=now - timedelta(days=5),
                            peer=types.PeerChannel(302),
                            title="Releases",
                            icon_color=0,
                            top_message=200,
                            read_inbox_max_id=195,
                            read_outbox_max_id=190,
                            unread_count=2,
                            unread_mentions_count=1,
                            unread_reactions_count=1,
                            unread_poll_votes_count=0,
                            from_id=types.PeerUser(1000),
                            notify_settings=types.PeerNotifySettings(silent=True),
                            pinned=True,
                        ),
                    ],
                    messages=[forum_msgs[0], forum_msgs[1]],
                    chats=[forum_b],
                    users=[types.User(id=1000, first_name="Ivan")],
                    pts=1,
                )
            if isinstance(request, functions.messages.GetAllDraftsRequest):
                return types.Updates(
                    updates=[
                        types.UpdateDraftMessage(
                            peer=types.PeerUser(501),
                            draft=types.DraftMessage(message="Follow up soon", date=now),
                        ),
                        # Forum draft where reply_to_msg_id == top_msg_id -> reply_to_id must normalize to None!
                        types.UpdateDraftMessage(
                            peer=types.PeerChannel(302),
                            top_msg_id=10,
                            draft=types.DraftMessage(
                                message="Topic 10 draft",
                                date=now,
                                reply_to=types.InputReplyToMessage(reply_to_msg_id=10, top_msg_id=10),
                            ),
                        ),
                    ],
                    users=[draft_only_user],
                    chats=[forum_b],
                    date=now,
                    seq=1,
                )
            raise NotImplementedError(type(request).__name__)

    class NotifyPool(FakePool):
        def __init__(self, runtimes: list[FakeRuntime]) -> None:
            super().__init__(runtimes)
            self.defaults: dict[str, dict[str, Any]] = {
                "users": {"silent": False, "mute_until": 0.0},
                "chats": {"silent": None, "mute_until": future_ts},
                "broadcasts": {"silent": None, "mute_until": future_ts},
            }

        async def refresh_notify_defaults(self, account: str) -> dict[str, dict[str, Any]]:
            return dict(self.defaults)

        def get_notify_defaults(self, account: str) -> dict[str, dict[str, Any]]:
            return dict(self.defaults)

    client = FullClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = NotifyPool([runtime])

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(
            pool, store, FakeBus(), FakeFloodGate(), ChatAccessPolicy([]), _make_config(db_path)
        )
        summary = await syncer.sync_account_once(runtime)

        assert summary["chats"] == 3  # group_a, forum_b, archived_user
        assert summary["topics"] == 2
        assert summary["drafts"] == 2
        assert client.dialog_archived_calls == [False, True]
        # ONLY explicitly unmuted non-archived forum_b was backfilled!
        assert [c[0] for c in client.iter_messages_calls] == [cid_b]

        # Check folders persisted (with InputPeerSelf resolved to 1000)
        folders = store.list_folders("main")
        assert len(folders) == 1
        assert folders[0]["folder_id"] == 2
        assert 1000 in json.loads(folders[0]["filter_json"])["pinned_peer_ids"]

        # Check chat mute, custom folder_ids, forum unread reconciliation, and draft peer upsert!
        chats_rows = execute_readonly_sql(
            db_path,
            """
            SELECT chat_id, is_muted, is_archived, is_pinned, unread_count, raw_dialog_unread_count,
                   unread_mark, unread_mentions_count, folder_ids_json, history_complete, synced_messages_count
            FROM chats ORDER BY chat_id
            """,
        )["rows"]
        by_cid = {r[0]: r for r in chats_rows}
        # Forum B: unmuted, pinned, reconciled unread=1+2=3 (raw=150), folder [2], history_complete=1 (3 < 20)
        assert by_cid[cid_b][1] == 0
        assert by_cid[cid_b][2] == 0
        assert by_cid[cid_b][3] == 1
        assert by_cid[cid_b][4] == 3
        assert by_cid[cid_b][5] == 150
        assert by_cid[cid_b][6] == 1
        assert by_cid[cid_b][7] == 1  # reconciled mentions = 0 + 1
        assert json.loads(by_cid[cid_b][8]) == [2]
        assert by_cid[cid_b][9] == 1
        assert by_cid[cid_b][10] == 3

        # Group A: inherited global chats mute -> is_muted=1, excluded from folder [2] due to exclude_muted!
        assert by_cid[cid_a][1] == 1
        assert json.loads(by_cid[cid_a][8]) == []

        # Archived user: archived=1, no message backfill
        assert by_cid[401][2] == 1

        # Draft-only user 501 was upserted into chats AND contacts!
        assert 501 in by_cid
        c501 = execute_readonly_sql(db_path, "SELECT username, first_name FROM contacts WHERE user_id = 501")[
            "rows"
        ]
        assert c501 == [["draftpeer", "Draft"]]

        # Check drafts metadata & normalized reply_to_id
        drafts_rows = execute_readonly_sql(
            db_path,
            "SELECT chat_id, topic_id, reply_to_id, chat_title, chat_username, chat_type FROM drafts ORDER BY chat_id",
        )["rows"]
        assert drafts_rows == [
            [cid_b, 10, None, "Eng Forum", "eng_forum", "supergroup"],
            [501, 0, None, "Draft Peer", "draftpeer", "user"],
        ]

        # Check forum messages: General topic_id=1, non-reply topic 10 has reply_to_id=None, phone_call action_json saved!
        msg_rows = execute_readonly_sql(
            db_path,
            "SELECT msg_id, topic_id, reply_to_id, action_json FROM messages WHERE chat_id = ? ORDER BY msg_id",
            [cid_b],
        )["rows"]
        assert (
            msg_rows[0][0] == 198
            and msg_rows[0][1] == 1
            and json.loads(msg_rows[0][3])["type"] == "phone_call"
        )
        assert msg_rows[1] == [199, 1, None, None]
        assert msg_rows[2] == [200, 10, None, None]

        # Check topics persisted
        topic_rows = execute_readonly_sql(
            db_path,
            "SELECT topic_id, is_muted, top_message_id, last_activity_utc FROM topics ORDER BY topic_id",
        )["rows"]
        assert topic_rows == [
            [1, 0, 199, "2026-12-14T14:00:00Z"],
            [10, 1, 200, "2026-12-14T14:00:00Z"],
        ]

        # Check per-account status tracking
        st = syncer.status()
        assert st["accounts"]["main"]["last_sync_utc"] is not None
        assert st["accounts"]["main"]["last_error"] is None
        assert st["accounts"]["main"]["last_cycle_chats"] == 3
        assert st["accounts"]["main"]["last_cycle_topics"] == 2
        assert st["accounts"]["main"]["last_cycle_messages"] == summary["messages"]


async def test_incremental_backfill_skips_unchanged_and_tracks_history_complete(tmp_path: Path) -> None:
    db_path = tmp_path / "incr.sqlite3"
    now = datetime(2026, 12, 14, 16, 0, 0, tzinfo=UTC)

    # Chat 101: 3 msgs (< boot_messages_per_chat=5) -> history_complete=1
    # Chat 202: 5 msgs (== boot_messages_per_chat=5) -> history_complete=0
    ent_a = SimpleNamespace(id=101, first_name="Alpha", username="alpha")
    ent_b = SimpleNamespace(id=202, first_name="Beta", username="beta")

    msgs_a = [_make_msg(101, i, f"a-{i}", date=now) for i in (3, 2, 1)]
    msgs_b = [_make_msg(202, i, f"b-{i}", date=now) for i in (5, 4, 3, 2, 1)]

    class IncrClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.fetch_log: list[tuple[int, int | None, int | None]] = []

        async def iter_dialogs(self, limit: int | None = None):
            yield SimpleNamespace(
                id=101, entity=ent_a, is_user=True, is_muted=False, archived=False, message=msgs_a[0]
            )
            yield SimpleNamespace(
                id=202, entity=ent_b, is_user=True, is_muted=False, archived=False, message=msgs_b[0]
            )

        async def iter_messages(
            self,
            entity: Any,
            limit: int | None = None,
            reply_to: int | None = None,
            min_id: int | None = None,
        ):
            cid = entity if isinstance(entity, int) else getattr(entity, "id", entity)
            self.fetch_log.append((cid, limit, min_id))
            src = msgs_a if cid == 101 else msgs_b
            filtered = [m for m in src if min_id is None or m.id > min_id]
            for m in filtered[:limit]:
                yield m

    client = IncrClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = FakePool([runtime])
    fg = FakeFloodGate()

    with MirrorStore(db_path) as store:
        syncer = MirrorSyncer(
            pool,
            store,
            FakeBus(),
            fg,
            ChatAccessPolicy([]),
            _make_config(db_path, boot_messages_per_chat=5),
        )

        # Cycle 1: Initial full backfill of both chats
        await syncer.sync_account_once(runtime)
        assert client.fetch_log == [(101, 5, None), (202, 5, None)]
        meta_a = store.get_chat_sync_meta("main", 101)
        meta_b = store.get_chat_sync_meta("main", 202)
        assert (
            meta_a is not None and meta_a["history_complete"] is True and meta_a["synced_messages_count"] == 3
        )
        assert (
            meta_b is not None
            and meta_b["history_complete"] is False
            and meta_b["synced_messages_count"] == 5
        )

        # Cycle 2: No new messages -> ZERO iter_messages calls & ZERO "history" FloodGate calls!
        client.fetch_log.clear()
        fg.calls.clear()
        await syncer.sync_account_once(runtime)
        assert client.fetch_log == []
        assert [c for c in fg.calls if c[1] == "history"] == []

        # Cycle 3: New messages arrive in both chats -> incremental fetch with min_id=prev_last_id!
        msgs_a.insert(0, _make_msg(101, 4, "a-4", date=now))
        msgs_a.insert(0, _make_msg(101, 5, "a-5", date=now))
        msgs_b.insert(0, _make_msg(202, 6, "b-6", date=now))
        await syncer.sync_account_once(runtime)
        assert client.fetch_log == [(101, 5, 3), (202, 5, 5)]

        # Chat A stays history_complete=True (5 msgs); Chat B stays history_complete=False (6 msgs, NOT falsely True!)
        meta_a2 = store.get_chat_sync_meta("main", 101)
        meta_b2 = store.get_chat_sync_meta("main", 202)
        assert (
            meta_a2 is not None
            and meta_a2["history_complete"] is True
            and meta_a2["synced_messages_count"] == 5
        )
        assert (
            meta_b2 is not None
            and meta_b2["history_complete"] is False
            and meta_b2["synced_messages_count"] == 6
        )


async def test_live_raw_updates_read_unread_mark_draft_and_notify(tmp_path: Path) -> None:
    db_path = tmp_path / "raw_events.sqlite3"
    now = datetime.now(UTC)
    future_dt = now + timedelta(days=30)

    class NotifyTrackingPool(FakePool):
        def __init__(self, runtimes: list[FakeRuntime]) -> None:
            super().__init__(runtimes)
            self.defaults: dict[str, dict[str, Any]] = {}

        def get_notify_defaults(self, account: str) -> dict[str, dict[str, Any]]:
            return dict(self.defaults)

        def update_notify_default(
            self, account: str, peer_kind: str, silent: bool | None, mute_until: float | None
        ) -> None:
            self.defaults[peer_kind] = {"silent": silent, "mute_until": mute_until}

    client = FakeClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    pool = NotifyTrackingPool([runtime])

    forum_cid = -1000000000800
    with MirrorStore(db_path) as store:
        store.upsert_chats(
            "main",
            [
                {"chat_id": 101, "chat_type": "user", "title": "Alex", "unread_count": 3, "last_msg_id": 50},
                {
                    "chat_id": forum_cid,
                    "chat_type": "supergroup",
                    "title": "Forum",
                    "is_forum": 1,
                    "unread_count": 4,
                    "last_msg_id": 300,
                },
            ],
        )
        store.upsert_topics(
            "main",
            [
                {"topic_id": 1, "title": "General", "unread_count": 1, "top_message_id": 250},
                {"topic_id": 10, "title": "Bugs", "unread_count": 3, "top_message_id": 300},
            ],
            chat_id=forum_cid,
            complete=True,
        )

        syncer = MirrorSyncer(
            pool,
            store,
            FakeBus(),
            FakeFloodGate(),
            ChatAccessPolicy([]),
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()

        # 1. UpdateDialogUnreadMark (wrapped in types.DialogPeer!)
        await client.emit(
            events.Raw,
            types.UpdateDialogUnreadMark(peer=types.DialogPeer(peer=types.PeerUser(101)), unread=True),
        )
        um = execute_readonly_sql(db_path, "SELECT unread_mark FROM chats WHERE chat_id = 101")["rows"]
        assert um == [[1]]

        # 2. UpdateReadHistoryInbox -> clears unread_count & unread_mark and updates read_inbox_max_id
        await client.emit(
            events.Raw,
            types.UpdateReadHistoryInbox(
                peer=types.PeerUser(101), max_id=50, still_unread_count=0, pts=1, pts_count=1
            ),
        )
        dm_row = execute_readonly_sql(
            db_path, "SELECT read_inbox_max_id, unread_count, unread_mark FROM chats WHERE chat_id = 101"
        )["rows"]
        assert dm_row == [[50, 0, 0]]

        # 3. UpdateReadChannelDiscussionInbox -> marks topic 10 read & reconciles forum unread_count to 1!
        await client.emit(
            events.Raw,
            types.UpdateReadChannelDiscussionInbox(channel_id=800, top_msg_id=10, read_max_id=300),
        )
        t10 = execute_readonly_sql(
            db_path,
            "SELECT read_inbox_max_id, unread_count FROM topics WHERE chat_id = ? AND topic_id = 10",
            [forum_cid],
        )["rows"]
        assert t10 == [[300, 0]]
        f_unread = execute_readonly_sql(
            db_path, "SELECT unread_count FROM chats WHERE chat_id = ?", [forum_cid]
        )["rows"]
        assert f_unread == [[1]]

        # 4. UpdateReadChannelInbox -> marks forum chat read_inbox_max_id=300, unread=0
        await client.emit(
            events.Raw,
            types.UpdateReadChannelInbox(channel_id=800, max_id=300, still_unread_count=0, pts=2),
        )
        f_row = execute_readonly_sql(
            db_path, "SELECT read_inbox_max_id, unread_count FROM chats WHERE chat_id = ?", [forum_cid]
        )["rows"]
        assert f_row == [[300, 0]]

        # 5. UpdateDraftMessage upsert & delete (with top_msg_id)
        await client.emit(
            events.Raw,
            types.UpdateDraftMessage(
                peer=types.PeerChannel(800),
                top_msg_id=10,
                draft=types.DraftMessage(
                    message="Live draft",
                    date=now,
                    reply_to=types.InputReplyToMessage(reply_to_msg_id=299, top_msg_id=10),
                ),
            ),
        )
        d_rows = execute_readonly_sql(db_path, "SELECT chat_id, topic_id, text, reply_to_id FROM drafts")[
            "rows"
        ]
        assert d_rows == [[forum_cid, 10, "Live draft", 299]]

        await client.emit(
            events.Raw,
            types.UpdateDraftMessage(
                peer=types.PeerChannel(800),
                top_msg_id=10,
                draft=types.DraftMessageEmpty(date=now),
            ),
        )
        assert execute_readonly_sql(db_path, "SELECT COUNT(*) FROM drafts")["rows"] == [[0]]

        # 6. UpdateNotifySettings: category default + per-peer mute/unmute
        await client.emit(
            events.Raw,
            types.UpdateNotifySettings(
                peer=types.NotifyUsers(),
                notify_settings=types.PeerNotifySettings(mute_until=future_dt),
            ),
        )
        assert pool.defaults["users"]["mute_until"] == future_dt.timestamp()

        # PeerUser 101 clears peer override -> inherits newly muted global users default -> is_muted=1!
        await client.emit(
            events.Raw,
            types.UpdateNotifySettings(
                peer=types.NotifyPeer(peer=types.PeerUser(101)),
                notify_settings=types.PeerNotifySettings(),
            ),
        )
        assert execute_readonly_sql(db_path, "SELECT is_muted FROM chats WHERE chat_id = 101")["rows"] == [
            [1]
        ]

        # PeerUser 101 explicitly unmutes (epoch 0) -> is_muted=0!
        await client.emit(
            events.Raw,
            types.UpdateNotifySettings(
                peer=types.NotifyPeer(peer=types.PeerUser(101)),
                notify_settings=types.PeerNotifySettings(mute_until=datetime.fromtimestamp(0, tz=UTC)),
            ),
        )
        assert execute_readonly_sql(db_path, "SELECT is_muted FROM chats WHERE chat_id = 101")["rows"] == [
            [0]
        ]

        await syncer.stop()


async def test_live_reaction_events_diff_direction_and_policy(tmp_path: Path) -> None:
    from gramgrep.tools.serializers import mark_channel_id

    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        client = FakeClient()
        runtime = FakeRuntime(
            config=AccountConfig(label="main", api_id=1, api_hash="h"),
            client=client,
            user_id=999,
            username="me",
        )
        pool = FakePool([runtime])
        bus = FakeBus()

        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": 101,
                    "chat_type": "user",
                    "title": "Alice",
                    "username": "alice",
                },
                {
                    "chat_id": -100500,
                    "chat_type": "channel",
                    "title": "News",
                    "username": "news",
                },
            ],
        )

        syncer = MirrorSyncer(
            pool,
            store,
            bus,
            FakeFloodGate(),
            ChatAccessPolicy([]),
            _make_config(db_path, sync_enabled=False),
        )
        await syncer.start()

        t1 = datetime(2026, 12, 15, 13, 0, 0, tzinfo=UTC)
        t2 = datetime(2026, 12, 15, 13, 0, 5, tzinfo=UTC)

        # 1. Incoming reaction from Alice -> out=False, sender_id=101, sender_name="Alice"
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=55,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="😆"), count=1)],
                    recent_reactions=[
                        types.MessagePeerReaction(
                            peer_id=types.PeerUser(101),
                            date=t1,
                            reaction=types.ReactionEmoji(emoticon="😆"),
                            unread=True,
                            my=False,
                        )
                    ],
                ),
            ),
        )
        assert len(bus.events) == 1
        ev1 = bus.events[-1]
        assert ev1["kind"] == "reaction"
        assert ev1["chat_id"] == 101
        assert ev1["msg_id"] == 55
        assert ev1["out"] is False
        assert ev1["sender_id"] == 101
        assert ev1["sender_name"] == "Alice"
        assert ev1["text"] == "[reaction 😆]"
        assert ev1["reactions"] == [{"emoji": "😆", "count": 1}]
        assert ev1["recent_reactions"][0]["peer_id"] == 101

        # 2. Duplicate/read-receipt update (only unread flipped) -> suppressed!
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=55,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="😆"), count=1)],
                    recent_reactions=[
                        types.MessagePeerReaction(
                            peer_id=types.PeerUser(101),
                            date=t1,
                            reaction=types.ReactionEmoji(emoticon="😆"),
                            unread=False,
                            my=False,
                        )
                    ],
                ),
            ),
        )
        assert len(bus.events) == 1

        # 3. Own reaction added on the SAME message -> diff detects only my reaction -> out=True!
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=55,
                reactions=types.MessageReactions(
                    results=[
                        types.ReactionCount(reaction=types.ReactionEmoji(emoticon="😆"), count=1),
                        types.ReactionCount(
                            reaction=types.ReactionEmoji(emoticon="👍"), count=1, chosen_order=0
                        ),
                    ],
                    recent_reactions=[
                        types.MessagePeerReaction(
                            peer_id=types.PeerUser(999),
                            date=t2,
                            reaction=types.ReactionEmoji(emoticon="👍"),
                            my=True,
                        ),
                        types.MessagePeerReaction(
                            peer_id=types.PeerUser(101),
                            date=t1,
                            reaction=types.ReactionEmoji(emoticon="😆"),
                            my=False,
                        ),
                    ],
                ),
            ),
        )
        assert len(bus.events) == 2
        ev2 = bus.events[-1]
        assert ev2["out"] is True
        assert ev2["sender_id"] == 999
        assert ev2["text"] == "[reaction 👍]"

        # 4. Own reaction removed -> out=True, removed text
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=55,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="😆"), count=1)],
                    recent_reactions=[
                        types.MessagePeerReaction(
                            peer_id=types.PeerUser(101),
                            date=t1,
                            reaction=types.ReactionEmoji(emoticon="😆"),
                            my=False,
                        )
                    ],
                ),
            ),
        )
        assert len(bus.events) == 3
        ev3 = bus.events[-1]
        assert ev3["out"] is True
        assert ev3["sender_id"] == 999
        assert ev3["text"] == "[reaction removed 👍]"

        # 5. Alice removes her reaction -> out=False, sender_id=101
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=55,
                reactions=types.MessageReactions(results=[], recent_reactions=[]),
            ),
        )
        assert len(bus.events) == 4
        ev4 = bus.events[-1]
        assert ev4["out"] is False
        assert ev4["sender_id"] == 101
        assert ev4["text"] == "[reaction removed 😆]"
        assert ev4["reactions"] == []

        # 6. Channel reaction without recent_reactions (counts only)
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerChannel(500),
                msg_id=10,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="🔥"), count=3)],
                ),
            ),
        )
        assert len(bus.events) == 5
        assert bus.events[-1]["out"] is False
        assert bus.events[-1]["text"] == "[reaction 🔥]"

        # Own reaction on same channel post flips chosen_order -> out=True
        await client.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerChannel(500),
                msg_id=10,
                reactions=types.MessageReactions(
                    results=[
                        types.ReactionCount(
                            reaction=types.ReactionEmoji(emoticon="🔥"), count=4, chosen_order=0
                        )
                    ],
                ),
            ),
        )
        assert len(bus.events) == 6
        assert bus.events[-1]["out"] is True

        await syncer.stop()

    # 7. Chat & topic allowlist blocks disallowed reaction updates
    with MirrorStore(tmp_path / "scoped.sqlite3") as store2:
        client2 = FakeClient()
        runtime2 = FakeRuntime(
            config=AccountConfig(label="main", api_id=1, api_hash="h"),
            client=client2,
            user_id=999,
            username="me",
        )
        pool2 = FakePool([runtime2])
        bus2 = FakeBus()
        syncer2 = MirrorSyncer(
            pool2,
            store2,
            bus2,
            FakeFloodGate(),
            ChatAccessPolicy([f"{mark_channel_id(800)}:10"]),
            _make_config(tmp_path / "scoped.sqlite3", sync_enabled=False),
        )
        await syncer2.start()

        # Disallowed chat 101 -> dropped
        await client2.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerUser(101),
                msg_id=1,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="👍"), count=1)]
                ),
            ),
        )
        # Disallowed topic 20 in -100800 -> dropped
        await client2.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerChannel(800),
                msg_id=2,
                top_msg_id=20,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="👍"), count=1)]
                ),
            ),
        )
        assert bus2.events == []

        # Allowed topic 10 in -100800 -> emitted
        await client2.emit(
            events.Raw,
            types.UpdateMessageReactions(
                peer=types.PeerChannel(800),
                msg_id=3,
                top_msg_id=10,
                reactions=types.MessageReactions(
                    results=[types.ReactionCount(reaction=types.ReactionEmoji(emoticon="🤝"), count=1)]
                ),
            ),
        )
        assert len(bus2.events) == 1
        assert bus2.events[0]["topic_id"] == 10
        await syncer2.stop()


async def test_live_forum_counters_follow_topic_watermarks(tmp_path: Path) -> None:
    client = FakeClient()
    runtime = FakeRuntime(config=AccountConfig(label="main", api_id=1, api_hash="h"), client=client)
    db = tmp_path / "forum.sqlite3"
    cid = -1000000000888
    forum = types.Channel(888, "Team", types.ChatPhotoEmpty(), datetime.now(UTC), forum=True, megagroup=True)
    with MirrorStore(db) as store:
        store.upsert_chats("main", [{"chat_id": cid, "is_forum": True, "last_msg_id": 15, "unread_count": 1}])
        store.upsert_topics(
            "main",
            [
                {"topic_id": 1, "unread_count": 1, "top_message_id": 15},
                {"topic_id": 7, "unread_count": 0, "top_message_id": 12, "read_inbox_max_id": 12},
            ],
            chat_id=cid,
            complete=True,
        )
        syncer = MirrorSyncer(
            FakePool([runtime]),
            store,
            FakeBus(),
            FakeFloodGate(),
            ChatAccessPolicy([]),
            _make_config(db, sync_enabled=False),
        )
        await syncer.start()
        try:

            async def emit(mid, tid, *, out=False, mentioned=False):
                msg = _make_msg(cid, mid, "new", topic_id=tid, out=out, mentioned=mentioned)
                await client.emit(
                    events.NewMessage,
                    SimpleNamespace(chat_id=cid, chat=forum, sender=msg.sender, message=msg),
                )

            await emit(16, 7, mentioned=True)
            await emit(16, 7, mentioned=True)
            await emit(17, 7, out=True)
            topics = store.get_cached_topics("main", cid, require_complete=True)
            topic = next(t for t in topics if t["topic_id"] == 7)
            assert (topic["top_message_id"], topic["unread_count"], topic["unread_mentions_count"]) == (
                17,
                1,
                1,
            )
            assert execute_readonly_sql(db, "SELECT unread_count,unread_mentions_count FROM chats")[
                "rows"
            ] == [[2, 1]]
            await client.emit(
                events.Raw,
                types.UpdateReadChannelDiscussionInbox(channel_id=888, top_msg_id=7, read_max_id=17),
            )
            assert store.get_chat_sync_meta("main", cid)["unread_count"] == 1
            await emit(18, 9)
            assert not store.get_cached_topics("main", cid, require_complete=True)
        finally:
            await syncer.stop()
