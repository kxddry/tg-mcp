from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from telethon.tl import functions as fn
from telethon.tl import types as t

from gramgrep.config import AccountConfig
from gramgrep.floodgate import FloodGate
from gramgrep.mirror import MirrorStore
from gramgrep.models import GramgrepError
from gramgrep.security import ChatAccessPolicy
from gramgrep.syncer import MirrorSyncer
from gramgrep.tools.serializers import entity_id
from tests.test_mirror_metadata import rows
from tests.test_syncer import (
    FakeBus,
    FakeClient,
    FakeFloodGate,
    FakePool,
    FakeRuntime,
    _make_config,
    _make_msg,
)

NOW = datetime.now(UTC)
FORUM = -1000000000888


def dialog(cid, **kwargs):
    if cid == FORUM:
        entity = t.Channel(888, "Forum", t.ChatPhotoEmpty(), NOW, megagroup=True, forum=True)
        peer = t.InputPeerChannel(888, 1)
    else:
        entity = t.User(cid, first_name=str(cid))
        peer = t.InputPeerUser(cid, 1)
    return NS(id=cid, entity=entity, input_entity=peer, message=_make_msg(cid, 20, "top"), **kwargs)


class Client(FakeClient):
    def __init__(self, main, archived=()):
        super().__init__(dialogs=main)
        self.archived = archived
        self.pin_requests = []
        self.forum_pages = []
        self.pin_count = 1

    async def iter_dialogs(self, limit, archived=False):
        for d in (self.archived if archived else self._dialogs)[:limit]:
            yield d

    async def iter_messages(self, entity, limit, reply_to=None, min_id=0, max_id=None):
        cid = entity_id(entity)
        self.iter_messages_calls.append((cid, limit, reply_to))
        matches = [
            m
            for m in self._messages_by_chat.get(cid, [])
            if m.id > min_id
            and (max_id is None or m.id < max_id)
            and (reply_to is None or m.topic_id == reply_to)
        ]
        for msg in matches[:limit]:
            yield msg

    async def __call__(self, req):
        if isinstance(req, fn.messages.GetDialogFiltersRequest):
            return NS(filters=[])
        if isinstance(req, fn.messages.GetAllDraftsRequest):
            return NS(updates=[], chats=[], users=[])
        if isinstance(req, fn.messages.GetForumTopicsRequest):
            assert bytes(req)
            self.forum_pages.append(req.offset_topic)
            tid = 1 if req.offset_topic == 0 else 4
            topic = NS(id=tid, date=NOW, top_message=tid + 10, unread_count=1, title=f"T{tid}")
            reply = t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=tid) if tid > 1 else None
            return NS(
                count=2,
                topics=[topic],
                messages=[
                    t.Message(tid + 10, t.PeerChannel(888), NOW, message=f"topic {tid}", reply_to=reply)
                ],
            )
        assert isinstance(req, fn.messages.SearchRequest) and bytes(req)
        assert isinstance(req.filter, t.InputMessagesFilterPinned)
        cid = entity_id(req.peer)
        self.pin_requests.append(cid)
        if cid == FORUM and self.pin_count:
            return NS(
                count=self.pin_count,
                messages=[
                    t.Message(
                        7,
                        t.PeerChannel(888),
                        NOW,
                        message="pin",
                        reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=4),
                    )
                ],
            )
        return NS(count=0, messages=[])


def make_sync(db, client, *, policy=(), gate=None, **config):
    rt = FakeRuntime(AccountConfig(label="main", api_id=1, api_hash="h"), client)
    hooks = NS(
        store=NS(
            active_watches=lambda: [
                {"account": "*", "chat_id": 902},
                {"account": "other", "chat_id": 901},
                {"account": "main", "chat_id": None},
            ]
        )
    )
    sync = MirrorSyncer(
        FakePool([rt]),
        db,
        FakeBus(),
        gate or FakeFloodGate(),
        ChatAccessPolicy(policy),
        _make_config(db.db_path, **config),
        webhooks=hooks,
    )
    return sync, rt


async def test_all_dialogs_priorities_and_archived_forum_snapshot(tmp_path):
    path = tmp_path / "db"
    main = [dialog(i) for i in range(1, 663)]
    main += [dialog(903, is_muted=True, pinned=True), dialog(1000, is_muted=True)]
    archived = [dialog(901), dialog(902), dialog(FORUM, unread_count=999)]
    client = Client(main, archived)
    gate = FloodGate()
    with MirrorStore(path) as db:
        db.upsert_chats("main", [{"chat_id": 5000, "in_dialogs": 1}])
        sync, rt = make_sync(db, client, gate=gate, boot_chats=1)
        summary = await sync.sync_account_once(rt)
        assert summary["chats"] == 667
        assert summary["topics"] == 2 and client.forum_pages == [0, 1]
        assert [x[0] for x in client.iter_messages_calls] == [1000, 902, 903, FORUM, 1]
        assert client.pin_requests[:4] == [1000, 902, 903, FORUM]
        assert gate.snapshot("main", "dialogs").remaining == gate.spec_for("dialogs").max_calls
        assert rows(path, "SELECT COUNT(*) AS n FROM chats WHERE in_dialogs=1") == [{"n": 667}]
        assert rows(path, "SELECT chat_id FROM chats WHERE is_saved_messages=1") == [{"chat_id": 1000}]
        assert not db.get_chat_sync_meta("main", 5000)["in_dialogs"]
        meta = db.get_chat_sync_meta("main", FORUM)
        assert meta["raw_dialog_unread_count"] == 999 and meta["unread_count"] == 2
        assert rows(
            path, "SELECT msg_id,topic_id,is_pinned FROM messages WHERE chat_id=? ORDER BY msg_id", (FORUM,)
        ) == [
            {"msg_id": 7, "topic_id": 4, "is_pinned": 1},
            {"msg_id": 11, "topic_id": 1, "is_pinned": 0},
            {"msg_id": 14, "topic_id": 4, "is_pinned": 0},
            {"msg_id": 20, "topic_id": 1, "is_pinned": 0},
        ]


async def test_partial_dialog_and_pin_snapshots_do_not_erase_prior_knowledge(tmp_path):
    path = tmp_path / "db"
    client = Client([dialog(FORUM), dialog(800)])
    with MirrorStore(path) as db:
        db.upsert_chats("main", [{"chat_id": 800, "in_dialogs": 1}])
        sync, rt = make_sync(db, client, dialog_limit=1)
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 800)["in_dialogs"]
        db.upsert_messages("main", [{"chat_id": FORUM, "msg_id": 6, "topic_id": 4, "is_pinned": 1}])
        client.pin_count = 2
        await sync.sync_account_once(rt)
        assert len(rows(path, "SELECT msg_id FROM messages WHERE is_pinned=1")) == 2
        client.pin_count = 0
        await sync.sync_account_once(rt)
        assert not rows(path, "SELECT msg_id FROM messages WHERE is_pinned=1")


async def test_general_scoping_filters_top_pins_and_history_even_if_id_matches(tmp_path):
    path = tmp_path / "db"
    client = Client([dialog(FORUM)])
    client._messages_by_chat[FORUM] = [
        _make_msg(FORUM, 1, "other", topic_id=4),
        _make_msg(FORUM, 19, "general"),
    ]
    with MirrorStore(path) as db:
        sync, rt = make_sync(db, client, policy=[f"{FORUM}:1"])
        await sync.sync_account_once(rt)
        assert client.iter_messages_calls == [(FORUM, 20, None)]
        assert rows(path, "SELECT DISTINCT topic_id FROM messages") == [{"topic_id": 1}]
        assert rows(path, "SELECT topic_id FROM topics") == [{"topic_id": 1}]
        assert not db.get_sync_state(f"topics:main:{FORUM}")
        assert not db.get_chat_sync_meta("main", FORUM)["history_complete"]


async def test_missed_increment_survives_dialog_upsert_and_full_page_gap(tmp_path):
    path = tmp_path / "db"
    client = Client([dialog(500)])
    client._messages_by_chat[500] = [_make_msg(500, 20, "old")]
    with MirrorStore(path) as db:
        gate = FakeFloodGate()
        sync, rt = make_sync(db, client, gate=gate, boot_messages_per_chat=2)
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 500)["history_complete"]
        client._dialogs[0].message = _make_msg(500, 23, "after")
        client._messages_by_chat[500] = [_make_msg(500, i, "new") for i in (23, 22, 21)]
        sync._floodgate = FakeFloodGate(fail_on_call=5)
        await sync.sync_account_once(rt)
        meta = db.get_chat_sync_meta("main", 500)
        assert meta["last_msg_id"] == 23 and meta["backfill_msg_id"] == 20
        assert not meta["history_complete"]
        sync._floodgate = gate
        await sync.sync_account_once(rt)
        meta = db.get_chat_sync_meta("main", 500)
        assert meta["backfill_msg_id"] == 23 and not meta["history_complete"]
        assert meta["synced_messages_count"] == 3
        assert meta["backfill_before_id"] == 22

    # A new process can recover a gap using only persisted coverage state.
    with MirrorStore(path) as db:
        sync, rt = make_sync(db, client, boot_messages_per_chat=2)
        client._messages_by_chat[500].append(_make_msg(500, 20, "old"))
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 500)["backfill_before_id"] == 20
        await sync.sync_account_once(rt)
        meta = db.get_chat_sync_meta("main", 500)
        assert meta["history_complete"] and meta["backfill_before_id"] is None
        assert meta["synced_messages_count"] == 4 and meta["backfill_msg_id"] == 23


async def test_rpc_cooldowns_cross_local_budgets():
    gate = FloodGate()
    await gate.acquire("a", "sync_dialogs")
    assert gate.snapshot("a", "dialogs").remaining == gate.spec_for("dialogs").max_calls
    gate.record_flood_wait("a", "sync_dialogs", 15)
    for category in ("dialogs", "peer_dialogs", "sync_dialogs"):
        with pytest.raises(GramgrepError, match="FloodWait"):
            await gate.acquire("a", category)
    await gate.acquire("a", "media")
    await gate.acquire("b", "dialogs")


async def test_priority_backfill_across_new_arrival_and_retention(tmp_path):
    path = tmp_path / "db"
    client = Client([dialog(1000), *[dialog(i, is_muted=True) for i in range(1, 20)]])
    client._messages_by_chat[1000] = [
        _make_msg(1000, i, str(i), date=NOW - timedelta(days=91 if i < 17 else 1)) for i in range(20, 12, -1)
    ]
    with MirrorStore(path) as db:
        sync, rt = make_sync(db, client, boot_messages_per_chat=2, boot_chats=1)
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 1000)["backfill_before_id"] == 19
        client._dialogs[0].message = _make_msg(1000, 21, "new")
        client._messages_by_chat[1000].insert(0, client._dialogs[0].message)
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 1000)["backfill_before_id"] == 19
        await sync.sync_account_once(rt)
        assert db.get_chat_sync_meta("main", 1000)["backfill_before_id"] == 17
        await sync.sync_account_once(rt)
        meta = db.get_chat_sync_meta("main", 1000)
        assert meta["backfill_before_id"] is None and not meta["history_complete"]
        assert meta["synced_messages_count"] == 5 and meta["oldest_synced_msg_id"] == 17
        assert client.pin_requests.count(1000) == 4 and len(set(client.pin_requests)) == 20
        await sync.sync_account_once(rt)
        assert len(client.iter_messages_calls) == 4


async def test_on_demand_coverage_does_not_create_dialog_membership(tmp_path):
    path = tmp_path / "db"
    client = Client([])
    client._messages_by_chat[77] = [_make_msg(77, 1, "first"), _make_msg(77, 2, "second")]
    with MirrorStore(path) as db:
        sync, _ = make_sync(db, client)
        assert await sync.sync_chat("main", 77) == 2
        meta = db.get_chat_sync_meta("main", 77)
        assert meta["synced_messages_count"] == 2 and meta["history_complete"] and not meta["in_dialogs"]
