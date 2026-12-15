from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from telethon import errors, utils
from telethon.tl import functions as fn
from telethon.tl import types as t

from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_tools import call_json, make_env
from tg_mcp.security import ChatAccessPolicy

NOW = datetime.now(UTC)


@pytest.fixture
def env(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    yield srv, ctx, client
    ctx.mirror.close()


async def test_calls_can_use_global_history_or_local_filter(env):
    srv, ctx, client = env
    client.entities[12] = t.User(12, first_name="Alice")
    calls = [
        t.MessageService(
            id=i, peer_id=t.PeerUser(uid), date=NOW, action=t.MessageActionPhoneCall(i, duration=34)
        )
        for i, uid in [(42, 14), (41, 12), (38, 12)]
    ]
    requests = []

    async def hook(req, default):
        requests.append(req)
        assert isinstance(req, fn.messages.SearchRequest)
        assert isinstance(req.filter, t.InputMessagesFilterPhoneCalls)
        assert isinstance(req.peer, t.InputPeerEmpty)
        assert bytes(req)
        return NS(
            messages=[m for m in calls if not req.offset_id or m.id < req.offset_id][: req.limit],
            users=[client.entities[12], t.User(14)],
            count=len(calls),
        )

    _install_hooked_client(ctx, hook)
    page = await call_json(srv, "messages", {"kind": "calls", "limit": 2})
    assert page["meta"]["next_before_id"] == 41 and page["meta"]["truncated"]
    assert [m["chat_id"] for m in page["data"]["messages"]] == [14, 12]
    page2 = await call_json(srv, "messages", {"kind": "calls", "before_id": 41})
    assert [m["id"] for m in page2["data"]["messages"]] == [38]
    ctx.policy = ChatAccessPolicy(["12"])
    for args in ({"chat": 12}, {}):
        result = await call_json(srv, "messages", dict(args, kind="calls"))
        assert [m["id"] for m in result["data"]["messages"]] == [41, 38]
        assert result["data"]["messages"][0]["action"]["duration"] == 34
    n = len(requests)
    denied = await call_json(srv, "messages", {"chat": 14, "kind": "calls"})
    assert denied["error"]["code"] == "CHAT_ACCESS_DENIED" and len(requests) == n


async def test_comments_use_discussion_ids_and_both_policies(env):
    srv, ctx, client = env
    channel = t.Channel(100, "Channel", t.ChatPhotoEmpty(), NOW, broadcast=True, access_hash=1)
    group = t.Channel(101, "Discussion", t.ChatPhotoEmpty(), NOW, megagroup=True, access_hash=2)
    cid, gid = map(utils.get_peer_id, (channel, group))
    client.entities[cid] = channel
    requests = []

    async def hook(req, default):
        requests.append(req)
        if isinstance(req, fn.messages.GetDiscussionMessageRequest):
            assert req.msg_id == 9
            return t.messages.DiscussionMessage(
                [t.Message(70, t.PeerChannel(101), NOW), t.Message(9, t.PeerChannel(100), NOW)],
                1,
                [group, channel],
                [],
            )
        assert isinstance(req, fn.messages.GetRepliesRequest) and req.msg_id == 70
        assert utils.get_peer_id(req.peer) == gid
        return NS(
            messages=[
                t.Message(71, t.PeerChannel(101), NOW, message="reply", from_id=t.PeerUser(4)),
                t.Message(72, t.PeerChannel(102), NOW, message="unrelated"),
            ],
            chats=[group],
            users=[t.User(4, first_name="Bob")],
        )

    _install_hooked_client(ctx, hook)
    args = {"chat": cid, "comments_of": 9}
    for allowed, num in [([str(gid)], 0), ([str(cid)], 1), ([str(cid), f"{gid}:1"], 1)]:
        requests.clear()
        ctx.policy = ChatAccessPolicy(allowed)
        res = await call_json(srv, "messages", args)
        assert not res["ok"] and len(requests) == num
    ctx.policy = ChatAccessPolicy([str(cid), str(gid)])
    res = await call_json(srv, "messages", args)
    assert res["data"]["chat_id"] == gid and res["data"]["thread_id"] == 70
    assert [(m["id"], m["sender"]) for m in res["data"]["messages"]] == [(71, "Bob")]
    assert ctx.mirror.get_chat_sync_meta("main", gid)
    assert ctx.mirror.get_chat_sync_meta("main", cid) is None


async def test_saved_messages_sources_tags_and_filters(env):
    srv, ctx, client = env
    client.entities["me"] = t.User(10, first_name="Owner", is_self=True)
    client.entities[20] = t.User(20, first_name="Alice")

    async def hook(req, default):
        if isinstance(req, fn.messages.GetSavedDialogsRequest):
            return t.messages.SavedDialogs(
                [t.SavedDialog(t.PeerUser(20), 8, pinned=True)], [], [], [client.entities[20]]
            )
        if isinstance(req, fn.messages.GetSavedReactionTagsRequest):
            return t.messages.SavedReactionTags(
                [t.SavedReactionTag(t.ReactionCustomEmoji(666), 2, "Docs")], 0
            )
        if isinstance(req, (fn.messages.SearchRequest, fn.messages.GetSavedHistoryRequest)):
            if isinstance(req, fn.messages.SearchRequest):
                assert req.saved_reaction[0].document_id == 666 and req.saved_peer_id.id == 20
            else:
                assert req.peer.id == 20
            return NS(messages=[t.Message(8, t.PeerUser(10), NOW, saved_peer_id=t.PeerUser(20))])
        return await default(req)

    _install_hooked_client(ctx, hook)
    res = await call_json(srv, "chats", {"chat": "me", "include": ["saved_dialogs", "saved_tags"]})
    assert res["data"]["is_saved_messages"] is True
    assert res["data"]["saved_tags"] == [{"reaction": "custom:666", "title": "Docs", "count": 2}]
    assert res["data"]["saved_dialogs"][0]["title"] == "Alice"
    for extra in ({}, {"saved_tag": "custom:666"}):
        page = await call_json(srv, "messages", {"chat": "me", "saved_peer": 20, **extra})
        assert page["data"]["messages"][0]["saved_peer_id"] == 20
    invalid = await call_json(srv, "messages", {"chat": 20, "saved_tag": "👍"})
    assert invalid["error"]["code"] == "INVALID_ARGUMENT"


async def test_enrichment_only_for_eligible_messages_and_one_name_batch(env):
    srv, ctx, client = env
    peer = t.Channel(9, "Test", t.ChatPhotoEmpty(), NOW, megagroup=True, access_hash=1)
    cid = utils.get_peer_id(peer)
    client.entities[cid] = peer
    reactions = t.MessageReactions(
        [], recent_reactions=[t.MessagePeerReaction(t.PeerUser(22), NOW, t.ReactionEmoji("👍"))]
    )
    client.messages_by_chat[cid] = [
        t.Message(i, t.PeerChannel(9), NOW, out=i % 2 == 0, reactions=reactions) for i in range(1, 9)
    ]
    reads, stats, names = [], [], []

    async def hook(req, default):
        if isinstance(req, fn.messages.GetMessageReadParticipantsRequest):
            reads.append(req.msg_id)
            return [21]
        if isinstance(req, fn.stats.GetMessageStatsRequest):
            stats.append(req.msg_id)
            raise errors.ChatAdminRequiredError(request=req)
        if isinstance(req, fn.users.GetUsersRequest):
            names.append([i.user_id for i in req.id])
            return [t.User(21, first_name="Reader"), t.User(22, first_name="Reactor")]
        return await default(req)

    _install_hooked_client(ctx, hook)
    result = await call_json(srv, "messages", {"chat": cid, "include": ["read_by", "stats", "reactions"]})
    assert reads == [8, 6, 4, 2] and stats == [8] and len(names) == 1
    assert result["meta"]["stats_error"] == "ChatAdminRequiredError"
    messages = result["data"]["messages"]
    assert "read_by" not in messages[1]
    assert messages[0]["read_by"] == [{"user_id": 21, "name": "Reader"}]
    assert messages[0]["recent_reactions"][0]["name"] == "Reactor"


async def test_contacts_page_past_100_and_independent_peer_budget(env):
    srv, ctx, client = env
    client.contacts = [t.User(i + 1, first_name=f"Name {i}") for i in range(301)]
    res = await call_json(srv, "people", {"action": "contacts", "limit": 300})
    assert res["meta"]["returned"] == 300 and res["meta"]["truncated"] is True
    tail = await call_json(srv, "people", {"action": "contacts", "cursor": res["meta"]["next_cursor"]})
    assert [c["id"] for c in tail["data"]["contacts"]] == [301]
    before = ctx.floodgate.snapshot("main", "dialogs")
    for uid in range(11):
        res = await call_json(srv, "chats", {"chat": 100 + uid})
        assert res["ok"]
    assert ctx.floodgate.snapshot("main", "dialogs").remaining == before.remaining


async def test_forum_short_pages_and_unknown_counts_are_not_unreads(env):
    srv, ctx, client = env
    for i in range(1, 10):
        peer = t.Channel(i, "Team", t.ChatPhotoEmpty(), NOW, megagroup=True, forum=True, access_hash=1)
        client.dialogs.append(
            NS(
                id=utils.get_peer_id(peer),
                entity=peer,
                unread_count=99,
                archived=False,
                message=NS(id=55, date=NOW, out=False, media=None),
            )
        )
    seen = []

    async def hook(req, default):
        if not isinstance(req, fn.messages.GetForumTopicsRequest):
            return await default(req)
        cid = utils.get_peer_id(req.peer)
        seen.append((cid, req.offset_topic))
        if cid == utils.get_peer_id(client.dialogs[-1].entity):
            raise errors.ChatAdminRequiredError(request=req)
        if not req.offset_topic:
            return NS(
                count=2,
                topics=[NS(id=1, title="General", unread_count=0, top_message=55, date=NOW)],
                messages=[t.Message(55, t.PeerChannel(1), NOW)],
            )
        assert req.offset_id == 55 and req.offset_date == NOW
        unread = int(cid == client.dialogs[-2].id)
        return NS(count=2, topics=[NS(id=5, title="Other", unread_count=unread, top_message=50, date=NOW)])

    _install_hooked_client(ctx, hook)
    ctx.mirror.upsert_topics("main", [{"topic_id": 99, "unread_count": 20}], chat_id=client.dialogs[0].id)
    res = await call_json(srv, "chats", {"unread_only": True})
    assert [(c["id"], c["unread_count"]) for c in res["data"]["chats"]] == [(client.dialogs[-2].id, 1)]
    assert res["meta"]["unverified_forums"] == [client.dialogs[-1].id]
    assert res["meta"]["truncated"] and len(seen) == 17
    topics = ctx.mirror.get_cached_topics("main", client.dialogs[0].id, require_complete=True)
    assert {t["topic_id"] for t in topics} == {1, 5}
    assert ctx.floodgate.snapshot("main", "dialogs").remaining == 9


async def test_legacy_dialogs_hidden_without_losing_direct_resolution(env):
    srv, ctx, client = env
    legacy = t.Chat(5, "old", t.ChatPhotoEmpty(), 3, NOW, 1, migrated_to=t.InputChannel(90, 1))
    client.entities[-5] = legacy
    client.dialogs.append(NS(id=-5, entity=legacy, archived=False))
    result = await call_json(srv, "chats", {})
    assert result["data"]["chats"] == []
    explicit = await call_json(srv, "chats", {"include": ["migrated"]})
    assert explicit["data"]["chats"][0]["migrated_to"] == -1000000000090
    card = await call_json(srv, "chats", {"chat": -5})
    assert card["data"]["migrated_to"] == -1000000000090
