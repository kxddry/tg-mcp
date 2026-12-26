from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from telethon import utils
from telethon.tl import functions as fn
from telethon.tl import types as t

from gramgrep.cursors import Cursors
from gramgrep.models import GramgrepError
from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_tools import FakeTelegramClient, call_json, make_env

NOW = datetime(2026, 1, 1, 18, tzinfo=UTC)


async def test_filter_global_results_and_keep_cursor_private(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    alice = t.User(5, first_name="Alice", access_hash=12345678, contact=True)
    chan = t.Channel(101, "News", t.ChatPhotoEmpty(), NOW, broadcast=True, access_hash=222)
    muted = t.User(6, first_name="Bob", access_hash=111, contact=True)
    client.folders = [t.DialogFilter(4, t.TextWithEntities("Team", []), [], [], [], contacts=True)]
    page = [t.Message(i, t.PeerUser(uid), NOW, message="hit") for i, uid in [(8, 6), (7, 5), (6, 5)]]
    page.insert(0, t.Message(9, t.PeerChannel(101), NOW, message="hit"))
    searches = []

    async def hook(req, default):
        if isinstance(req, fn.messages.SearchGlobalRequest):
            assert bytes(req)
            assert req.min_date == datetime(2026, 1, 1, tzinfo=UTC)
            assert req.max_date == datetime(2026, 1, 2, tzinfo=UTC)
            searches.append(req)
            rows = [m for m in page if not req.offset_id or m.id < req.offset_id]
            return NS(messages=rows, users=[alice, muted], chats=[chan], count=len(rows))
        if isinstance(req, fn.messages.GetPeerDialogsRequest):
            peers = {utils.get_peer_id(d.peer) for d in req.peers}
            assert peers <= {5, 6}
            return NS(
                dialogs=[
                    NS(
                        peer=t.PeerUser(uid),
                        notify_settings=t.PeerNotifySettings(
                            mute_until=datetime(2037, 1, 1, tzinfo=UTC)
                            if uid == 6
                            else datetime.fromtimestamp(0, UTC)
                        ),
                    )
                    for uid in peers
                ]
            )
        return await default(req)

    _install_hooked_client(ctx, hook)
    args = dict(
        query="hit",
        limit=1,
        folder="Team",
        unmuted_only=True,
        exclude_channels=True,
        from_date="2026-01-01",
        to_date="2026-01-01",
    )
    a = await call_json(srv, "search", args)
    assert a["ok"], a
    assert [m["id"] for m in a["data"]["results"]] == [7]
    cursor = a["meta"]["next_cursor"]
    assert a["meta"]["truncated"] and "12345678" not in cursor
    b = await call_json(srv, "search", dict(args, cursor=cursor))
    assert [m["id"] for m in b["data"]["results"]] == [6] and not b["meta"]["truncated"]
    assert searches[-1].offset_peer.user_id == 5 and searches[-1].offset_id == 7
    changed = await call_json(srv, "search", dict(args, cursor=cursor, chat_type="bot"))
    assert changed["error"]["code"] == "INVALID_CURSOR"
    ctx.mirror.close()


async def test_search_rate_and_filter_only_page(tmp_path):
    srv, ctx, _ = make_env(tmp_path, allowed_chats=("10",))
    seen = []

    async def hook(req, default):
        if not isinstance(req, fn.messages.SearchGlobalRequest):
            return await default(req)
        seen.append((req.offset_rate, req.offset_id))
        i = len(seen)
        uid = 10 if i == 4 else 20
        return NS(
            messages=[t.Message(10 - i, t.PeerUser(uid), NOW, message="hit")],
            users=[t.User(uid, first_name="Allowed" if uid == 10 else "Excluded", access_hash=1)],
            next_rate=50 + i if i < 4 else None,
        )

    _install_hooked_client(ctx, hook)
    a = await call_json(srv, "search", dict(query="hit", chat_type="user"))
    assert a["data"]["results"] == [] and a["meta"]["truncated"]
    b = await call_json(srv, "search", dict(query="hit", cursor=a["meta"]["next_cursor"], chat_type="user"))
    assert b["data"]["results"][0]["chat_id"] == 10
    assert seen == [(0, 0), (51, 9), (52, 8), (53, 7)]
    ctx.mirror.close()


async def test_fanout_cursor_preserves_each_accounts_unreturned_hits(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    clients = [client, FakeTelegramClient()]
    for idx, cl in enumerate(clients):
        peer = t.User(idx + 10, first_name=f"Peer {idx}", access_hash=1)
        cl.messages_by_chat[idx + 10] = [
            NS(chat=peer, chat_id=peer.id, id=i, date=NOW + timedelta(seconds=i * 2 + idx), raw_text="hit")
            for i in [3, 2, 1]
        ]
    ctx.pool.iter_ready_runtimes = lambda: [
        NS(client=cl, label=f"acc{i}", user_id=50 + i) for i, cl in enumerate(clients)
    ]
    args = dict(query="hit", limit=3, account="all")
    a = await call_json(srv, "search", args)
    b = await call_json(srv, "search", dict(args, cursor=a["meta"]["next_cursor"]))
    assert [(r["account"], r["id"]) for r in a["data"]["results"] + b["data"]["results"]] == [
        ("acc1", 3),
        ("acc0", 3),
        ("acc1", 2),
        ("acc0", 2),
        ("acc1", 1),
        ("acc0", 1),
    ]
    assert not b["meta"]["truncated"]
    ctx.mirror.close()


def test_bounded_cursors_expire(monkeypatch):
    state = Cursors()
    now = 0
    monkeypatch.setattr("gramgrep.cursors.time.monotonic", lambda: now)
    first = state.save(("scope",), 0)
    for i in range(512):
        last = state.save(("scope",), i)
    with pytest.raises(GramgrepError):
        state.load(("scope",), first)
    assert state.load(("scope",), last) == 511
    now = 901
    with pytest.raises(GramgrepError):
        state.load(("scope",), last)


async def test_dialog_continuation_does_not_depend_on_hidden_top_message(tmp_path):
    cid = -1000000000210
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:42", "301", "302"))
    forum = t.Channel(210, "Team", t.ChatPhotoEmpty(), NOW, megagroup=True, forum=True, access_hash=110011)
    requests = []
    dialogs = [
        NS(
            id=301,
            entity=t.User(301, first_name="Old Pin"),
            pinned=True,
            message=t.Message(1, t.PeerUser(301), NOW - timedelta(days=20), message="pin"),
        ),
        NS(
            id=cid,
            entity=forum,
            input_entity=t.InputPeerChannel(210, 110011),
            message=t.Message(
                8833,
                t.PeerChannel(210),
                NOW,
                message="private topic",
                reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=43),
            ),
        ),
        NS(
            id=302,
            entity=t.User(302, first_name="Another"),
            message=t.Message(8833, t.PeerUser(302), NOW, message="last"),
        ),
    ]

    async def iterate(**kwargs):
        requests.append(kwargs)
        if kwargs.get("offset_id"):
            assert kwargs["ignore_pinned"] and kwargs["offset_peer"].channel_id == 210
            assert kwargs["offset_id"] == 8833 and kwargs["offset_date"] == NOW
            yield dialogs[2]
            return
        for d in dialogs:
            yield d

    client.iter_dialogs = iterate
    args = {"limit": 1, "include_last_message": True}
    first = await call_json(srv, "chats", args)
    assert first["data"]["chats"][0]["id"] == 301
    second = await call_json(srv, "chats", dict(args, cursor=first["meta"]["next_cursor"]))
    (card,) = second["data"]["chats"]
    assert card["id"] == cid and "last_message" not in card and "last_msg_id" not in card
    assert "private topic" not in str(second)
    token = second["meta"]["next_cursor"]
    assert "110011" not in token
    changed = await call_json(srv, "chats", dict(args, cursor=token, archived=True))
    assert changed["error"]["code"] == "INVALID_CURSOR"
    last = await call_json(srv, "chats", dict(args, cursor=token))
    assert last["data"]["chats"][0]["id"] == 302 and not last["meta"]["truncated"]
    assert len(requests) == 3
    ctx.mirror.close()


async def test_folder_supplements_paginate_without_cross_channel_previews(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    peers = [t.InputPeerChannel(i, 10) for i in [31, 32, 33]]
    client.folders = [t.DialogFilter(4, t.TextWithEntities("Team", []), [], peers, [])]
    for p in peers:
        cid = utils.get_peer_id(p)
        client.entities[cid] = t.Channel(
            p.channel_id, "News", t.ChatPhotoEmpty(), NOW, access_hash=10, broadcast=True
        )
        client.peer_dialogs[cid] = NS(peer=t.PeerChannel(p.channel_id), top_message=99)
    client.peer_dialog_messages = [t.Message(99, t.PeerChannel(32), NOW, message="only in 32")]
    args = {"limit": 1, "folder": "Team", "include_last_message": True}
    for i, peer in enumerate(peers):
        result = await call_json(srv, "chats", args)
        assert result["ok"], result
        (item,) = result["data"]["chats"]
        assert item["id"] == utils.get_peer_id(peer)
        assert ("last_message" in item) == (i == 1)
        if i < 2:
            args["cursor"] = result["meta"]["next_cursor"]
        else:
            assert not result["meta"]["truncated"]
    ctx.mirror.close()


async def test_folder_larger_than_one_supplement_page(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    peers = [t.InputPeerUser(i, 20) for i in range(1, 36)]
    client.folders = [t.DialogFilter(4, t.TextWithEntities("Team", []), [], peers, [])]
    for p in peers[1:]:
        client.entities[p.user_id] = t.User(p.user_id, first_name="Member", access_hash=p.access_hash)
        client.peer_dialogs[p.user_id] = NS(peer=t.PeerUser(p.user_id), top_message=p.user_id)
    args = {"limit": 60, "folder": 4}
    a = await call_json(srv, "chats", args)
    assert a["meta"]["truncated"]
    b = await call_json(srv, "chats", dict(args, cursor=a["meta"]["next_cursor"]))
    assert not b["meta"]["truncated"]
    assert [row["id"] for response in [a, b] for row in response["data"]["chats"]] == list(range(2, 36))
    ctx.mirror.close()


async def test_ranked_search_replays_partial_page_until_server_rate_is_consumed(tmp_path):
    srv, ctx, _ = make_env(tmp_path)
    seen = []
    users = [t.User(1, access_hash=100), t.User(2, access_hash=200)]
    page = [(1, 9), (2, 9), (1, 8)]

    async def hook(req, default):
        if not isinstance(req, fn.messages.SearchGlobalRequest):
            return await default(req)
        seen.append((req.offset_rate, req.offset_id, req.limit))
        if req.offset_rate == 0:
            rows = page[: req.limit]
            rate = 555
        else:
            assert req.offset_rate == 555 and req.offset_id == 8 and req.offset_peer.user_id == 1
            rows = [(2, 7)]
            rate = None
        return NS(
            messages=[t.Message(mid, t.PeerUser(uid), NOW, message="hit") for uid, mid in rows],
            users=users,
            count=4,
            next_rate=rate,
        )

    _install_hooked_client(ctx, hook)
    args = dict(query="hit", limit=1, chat_type="user")
    ids = []
    cursors = []
    for limit in [1, 1, 2]:
        args["limit"] = limit
        r = await call_json(srv, "search", args)
        assert r["ok"], r
        ids.extend((m["chat_id"], m["id"]) for m in r["data"]["results"])
        args["cursor"] = r["meta"].get("next_cursor")
        cursors.append(args["cursor"])
    assert ids == [*page, (2, 7)]
    assert seen == [(0, 0, 30)] * 3 + [(555, 8, 30)]
    assert not r["meta"]["truncated"]
    del page[0]
    r = await call_json(srv, "search", dict(args, cursor=cursors[0]))
    assert r["error"]["code"] == "INVALID_CURSOR"
    ctx.mirror.close()


@pytest.mark.parametrize("failure", ["disconnect", "timeout", "flood"])
async def test_fanout_cursor_preserves_unavailable_account_position(tmp_path, failure):
    srv, ctx, _ = make_env(tmp_path)
    ready = [True, True]
    problem = False

    class Client(FakeTelegramClient):
        async def __call__(self, req):
            if isinstance(req, fn.messages.SearchGlobalRequest) and problem and self.index == 0:
                if failure == "timeout":
                    raise TimeoutError
                raise GramgrepError("FLOOD_WAIT", "later", retry_after_sec=60)
            return await super().__call__(req)

    clients = [Client(), Client()]
    for idx, cl in enumerate(clients):
        cl.index = idx
        peer = t.User(idx + 10, access_hash=1)
        cl.messages_by_chat[idx + 10] = [
            NS(chat=peer, chat_id=peer.id, id=i, date=NOW + timedelta(seconds=i * 2 + idx), raw_text="hit")
            for i in [3, 2, 1]
        ]
    ctx.pool.iter_ready_runtimes = lambda: [
        NS(client=cl, label=f"acc{i}", user_id=50 + i) for i, cl in enumerate(clients) if ready[i]
    ]
    args = dict(query="hit", account="all", limit=2)
    a = await call_json(srv, "search", args)
    problem = True
    if failure == "disconnect":
        ready[0] = False
    b = await call_json(srv, "search", dict(args, cursor=a["meta"]["next_cursor"]))
    assert b["meta"]["truncated"] and "acc0" in b["meta"]["account_errors"]
    if failure == "flood":
        assert b["meta"]["account_retry_after_sec"] == {"acc0": 60}
    ready[0] = True
    problem = False
    c = await call_json(srv, "search", dict(args, cursor=b["meta"]["next_cursor"]))
    assert not c["meta"]["truncated"]
    hits = [(r["account"], r["id"]) for page in [a, b, c] for r in page["data"]["results"]]
    assert sorted(hits) == [(acc, mid) for acc in ("acc0", "acc1") for mid in (1, 2, 3)]
    ctx.mirror.close()
