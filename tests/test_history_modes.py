from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from telethon import errors, utils
from telethon.tl import functions as fn
from telethon.tl import types as t

from gramgrep.security import ChatAccessPolicy
from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_tools import call_json, make_env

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


@pytest.mark.parametrize("with_sources", [False, True])
async def test_empty_saved_tags_preserve_other_sections(env, with_sources):
    srv, ctx, client = env
    client.entities["me"] = t.User(10, is_self=True)
    requests = []

    async def hook(req, default):
        if isinstance(req, fn.messages.GetSavedReactionTagsRequest):
            requests.append(req)
            assert req.hash == 0
            return t.messages.SavedReactionTagsNotModified()
        if isinstance(req, fn.messages.GetSavedDialogsRequest):
            requests.append(req)
            assert req.hash == 0
            if not with_sources:
                return t.messages.SavedDialogsNotModified(count=0)
            return t.messages.SavedDialogs(
                [t.SavedDialog(t.PeerUser(20), 8)], [], [], [t.User(20, first_name="Alice")]
            )
        return await default(req)

    _install_hooked_client(ctx, hook)
    result = await call_json(srv, "chats", {"chat": "me", "include": ["saved_tags", "saved_dialogs"]})
    assert result["ok"], result
    assert result["data"]["saved_tags"] == []
    assert [s["peer_id"] for s in result["data"]["saved_dialogs"]] == ([20] if with_sources else [])
    assert not result["meta"]["truncated"] and not result["meta"].get("next_cursor")
    assert len(requests) == 2


async def test_missing_nonempty_saved_dialog_page_is_not_reported_as_empty(env):
    srv, ctx, client = env
    client.entities["me"] = t.User(10, is_self=True)

    async def hook(req, default):
        if isinstance(req, fn.messages.GetSavedDialogsRequest):
            return t.messages.SavedDialogsNotModified(count=8)
        return await default(req)

    _install_hooked_client(ctx, hook)
    result = await call_json(srv, "chats", {"chat": "me", "include": ["saved_dialogs"]})
    assert result["error"]["code"] == "DIALOG_STATE_UNAVAILABLE"


async def test_unchanged_empty_contacts_page(env):
    srv, ctx, _ = env

    async def hook(req, default):
        if isinstance(req, fn.contacts.GetContactsRequest):
            assert req.hash == 0
            return t.contacts.ContactsNotModified()
        return await default(req)

    _install_hooked_client(ctx, hook)
    result = await call_json(srv, "people", {"action": "contacts"})
    assert result["ok"] and result["data"]["contacts"] == []
    assert not result["meta"]["truncated"] and result["meta"]["scanned"] == 0


@pytest.mark.parametrize("count", [0, 3])
async def test_zero_hash_message_page_without_a_vector(env, count):
    srv, ctx, _ = env

    async def hook(req, default):
        assert isinstance(req, fn.messages.SearchRequest) and req.hash == 0
        return t.messages.MessagesNotModified(count=count)

    _install_hooked_client(ctx, hook)
    result = await call_json(srv, "messages", {"kind": "calls"})
    if count:
        assert result["error"]["code"] == "DIALOG_STATE_UNAVAILABLE"
    else:
        assert result["ok"] and not result["data"]["messages"] and not result["meta"]["truncated"]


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


async def test_other_private_chats_cannot_be_read_or_indexed_under_allowed_id(env):
    srv, ctx, c = env
    ctx.policy = ChatAccessPolicy(["12"])
    c.entities[12] = t.User(12, first_name="Allowed")
    c.messages_by_chat[12] = [
        t.Message(42, t.PeerUser(14), NOW, message="private"),
        t.Message(41, t.PeerUser(12), NOW, message="ok"),
        t.MessageEmpty(40, t.PeerUser(12)),
    ]
    for args in ({"ids": [42, 41, 40]}, {}):
        result = await call_json(srv, "messages", {"chat": 12, **args})
        assert [m["id"] for m in result["data"]["messages"]] == [41]
        assert "private" not in str(result)
    assert ctx.mirror.get_chat_sync_meta("main", 12)["synced_messages_count"] == 1
    result = await call_json(srv, "messages", {"chat": 12, "around_id": 42})
    assert result["error"]["code"] == "MESSAGE_NOT_FOUND"


async def test_forum_unread_uses_topic_position_without_cross_topic_fallback(env):
    srv, ctx, c = env
    cid = -1000000000888
    ctx.policy = ChatAccessPolicy([f"{cid}:7"])
    c.entities[cid] = t.Channel(
        888, "Forum", t.ChatPhotoEmpty(), NOW, access_hash=1, forum=True, megagroup=True
    )
    c.messages_by_chat[cid] = [
        t.Message(
            i,
            t.PeerChannel(888),
            NOW,
            message="ok",
            reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_top_id=7, reply_to_msg_id=i - 1),
        )
        for i in [8, 9, 10]
    ]
    calls = []

    async def hook(req, default):
        calls.append(req)
        assert isinstance(req, fn.messages.GetForumTopicsByIDRequest)
        return NS(
            topics=[
                t.ForumTopic(
                    7,
                    NOW,
                    t.PeerChannel(888),
                    "Topic",
                    0,
                    10,
                    9,
                    0,
                    1,
                    1,
                    1,
                    0,
                    t.PeerUser(10),
                    t.PeerNotifySettings(),
                )
            ]
        )

    _install_hooked_client(ctx, hook)
    response = await call_json(srv, "messages", {"chat": cid, "topic_id": 7, "unread_only": True})
    assert response["ok"], response
    assert [m["id"] for m in response["data"]["messages"]] == [10]
    assert len(calls) == 1 and calls[0].topics == [7]


async def test_wrong_peer_and_unverified_forum_counters_in_single_chat(env):
    srv, ctx, c = env
    cid = -1000000000888
    c.entities[cid] = t.Channel(
        888, "Forum", t.ChatPhotoEmpty(), NOW, access_hash=1, forum=True, megagroup=True
    )
    c.peer_dialogs[cid] = NS(peer=t.PeerChannel(888), unread_count=25, top_message=42)
    c.peer_dialog_messages = [t.Message(42, t.PeerChannel(777), NOW, message="foreign")]
    res = await call_json(srv, "chats", {"chat": cid, "include_last_message": True})
    assert "foreign" not in str(res)
    assert res["data"]["unread_unverified"] and res["data"]["unread_count"] is None
    ctx.policy = ChatAccessPolicy([f"{cid}:7"])
    res = await call_json(srv, "chats", {"chat": cid, "include_last_message": True})
    for key in ("raw_dialog_unread_count", "last_msg_id", "last_message", "read_inbox_max_id"):
        assert key not in res["data"]


async def test_forum_preview_requires_exact_peer_and_topic(env):
    srv, ctx, client = env
    channel = t.Channel(88, "Work", t.ChatPhotoEmpty(), NOW, megagroup=True, forum=True, access_hash=1)
    cid = utils.get_peer_id(channel)
    ctx.policy = ChatAccessPolicy([f"{cid}:7"])
    client.entities[cid] = channel
    client.topics_by_chat[cid] = [NS(id=7, peer=t.PeerChannel(88), title="Team", top_message=35, date=NOW)]
    for raw_id, topic in [(87, 7), (88, 8), (88, 7)]:
        client.topic_messages_by_chat[cid] = [
            t.Message(
                35,
                t.PeerChannel(raw_id),
                NOW,
                message="content",
                reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic),
            )
        ]
        page = await call_json(srv, "chats", {"chat": cid, "include": ["topics"]})
        assert page["ok"], page
        [card] = page["data"]["topics"]
        assert ("last_message" in card) == (raw_id == 88 and topic == 7)
    client.topics_by_chat[cid][0].peer = t.PeerChannel(89)
    page = await call_json(srv, "chats", {"chat": cid, "include": ["topics"]})
    assert page["meta"]["truncated"] and page["data"]["topics"] == []


async def test_saved_source_paging_skips_pins_and_preserves_hidden_positions(env):
    srv, ctx, c = env
    c.entities["me"] = t.User(10, first_name="Owner", is_self=True)
    ids = [21, 22, 23, 24, 25, 26, 27]
    allowed = {10, 21, 22, 23, 25, 27}
    ctx.policy = ChatAccessPolicy(list(map(str, allowed)))
    dialogs = [t.SavedDialog(t.PeerUser(uid), 100 + uid, pinned=uid in {21, 22}) for uid in ids]
    requests = []

    async def hook(req, default):
        if not isinstance(req, fn.messages.GetSavedDialogsRequest):
            return await default(req)
        assert bytes(req)
        requests.append(req)
        rows = [d for d in dialogs if not (req.exclude_pinned and d.pinned)]
        if req.offset_id:
            assert req.offset_date == NOW
            assert req.offset_peer.user_id + 100 == req.offset_id
            rows = [d for d in rows if d.top_message > req.offset_id]
        rows = rows[:3]
        peers = [
            t.User(d.peer.user_id, first_name=f"user{d.peer.user_id}", access_hash=3124789) for d in rows
        ]
        messages = [t.Message(d.top_message, t.PeerUser(10), NOW, saved_peer_id=d.peer) for d in rows]
        return t.messages.SavedDialogsSlice(len(ids), rows, messages, [], peers)

    _install_hooked_client(ctx, hook)
    args = {"chat": "me", "include": ["saved_dialogs"], "limit": 1}
    found = []
    for _ in range(7):
        result = await call_json(srv, "chats", args)
        assert result["ok"], result
        assert "3124789" not in str(result) and "user24" not in str(result)
        found.extend(item["peer_id"] for item in result["data"]["saved_dialogs"])
        if not result["meta"]["truncated"]:
            break
        args["cursor"] = result["meta"]["next_cursor"]
    assert found == [21, 22, 23, 25, 27] and not result["meta"]["truncated"]
    assert [r.exclude_pinned for r in requests[:3]] == [False, False, True]
    assert requests[3].offset_peer.user_id == 24
    assert (await call_json(srv, "chats", {"cursor": args["cursor"]}))["error"]["code"] == "INVALID_CURSOR"


async def test_saved_dialogs_continue_after_100_sources(env):
    srv, ctx, c = env
    c.entities["me"] = t.User(10, is_self=True)

    async def hook(req, default):
        if not isinstance(req, fn.messages.GetSavedDialogsRequest):
            return await default(req)
        assert bytes(req)
        assert req.offset_id in (0, 199)
        ids = range(200, 201) if req.offset_id else range(100, 200)
        return t.messages.SavedDialogsSlice(
            101,
            [t.SavedDialog(t.PeerUser(i), i) for i in ids],
            [],
            [],
            [t.User(i, access_hash=10) for i in ids],
        )

    _install_hooked_client(ctx, hook)
    args = {"chat": "me", "include": ["saved_dialogs"], "limit": 100}
    first = await call_json(srv, "chats", args)
    assert len(first["data"]["saved_dialogs"]) == 100
    last = await call_json(srv, "chats", dict(args, cursor=first["meta"]["next_cursor"]))
    assert [d["peer_id"] for d in last["data"]["saved_dialogs"]] == [200]
    assert not last["meta"]["truncated"]


async def test_newer_forum_dialog_overrides_stale_snapshot_and_zero_is_respected(env):
    srv, ctx, c = env
    forum = t.Channel(812, "Team", t.ChatPhotoEmpty(), NOW, megagroup=True, forum=True, access_hash=1)
    cid = utils.get_peer_id(forum)
    c.entities[cid] = forum
    c.dialogs = [
        NS(
            id=cid,
            entity=forum,
            archived=False,
            unread_count=1,
            message=NS(id=70, date=NOW, out=False, media=None),
        )
    ]
    c.peer_dialogs[cid] = NS(peer=t.PeerChannel(812), unread_count=0, top_message=70)
    ctx.mirror.upsert_topics(
        "main", [{"topic_id": 1, "top_message_id": 60, "unread_count": 0}], chat_id=cid, complete=True
    )

    c.topics_by_chat[cid] = [NS(id=1, title="General", unread_count=1, top_message=70, date=NOW)]
    page = await call_json(srv, "chats", {"unread_only": True})
    assert [(chat["id"], chat["unread_count"]) for chat in page["data"]["chats"]] == [(cid, 1)]
    single = await call_json(srv, "chats", {"chat": cid})
    assert single["data"]["unread_count"] == 0
