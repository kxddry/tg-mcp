"""Regression tests for Fix Agent C audit findings (serializers, read_tools, health_tools, registry)."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors as tl_errors
from telethon import utils as tl_utils
from telethon.tl import functions, types

from tests.test_tools import FakeTelegramClient, call_json, make_env
from tg_mcp.clients import ClientPool
from tg_mcp.config import (
    AccountConfig,
    AppConfig,
    HttpConfig,
    MirrorConfig,
    SecurityConfig,
    TranscribeConfig,
    parse_exposed_tools,
)
from tg_mcp.floodgate import FloodGate, RateLimitSpec
from tg_mcp.models import CallTimer, TgMcpError
from tg_mcp.tools.read_tools import tg_chats_impl, tg_messages_impl, tg_sql_impl
from tg_mcp.tools.registry import SERVER_INSTRUCTIONS, build_server_instructions
from tg_mcp.tools.serializers import (
    chat_to_mirror_row,
    entity_id,
    extract_topic_id,
    mark_channel_id,
    message_to_mirror_row,
    resolve_chat_peer,
    serialize_chat,
    serialize_message,
    serialize_stats,
    serialize_user,
)


class _HookedClient(FakeTelegramClient):
    """FakeTelegramClient subclass supporting per-test __call__ interception."""

    def __init__(self, tl_hook: Any = None) -> None:
        super().__init__()
        self._tl_hook = tl_hook

    async def __call__(self, req: Any) -> Any:
        if self._tl_hook is not None:
            handled = await self._tl_hook(req, super().__call__)
            return handled
        return await super().__call__(req)


def _install_hooked_client(ctx: Any, tl_hook: Any) -> _HookedClient:
    hooked = _HookedClient(tl_hook=tl_hook)
    # Copy state from existing fake client if present
    prev = ctx.pool.client
    for attr in (
        "entities",
        "dialogs",
        "messages_by_chat",
        "scheduled_by_chat",
        "participants_by_chat",
        "admins_by_chat",
        "banned_by_chat",
        "topics_by_chat",
        "folders",
        "contacts",
        "common_chats",
        "profile_photos",
        "stories_active",
        "stories_pinned",
        "stories_archive",
        "stories_feed",
        "stories_by_id",
        "drafts",
        "public_chat_results",
        "public_posts_flood",
        "public_posts_response",
        "public_posts_error",
        "full_users",
        "full_channels",
        "stats_response",
        "msg_stats_response",
        "read_participants",
    ):
        setattr(hooked, attr, getattr(prev, attr))
    ctx.pool.client = hooked
    return hooked


# ---------------------------------------------------------------------------
# 1. CRITICAL #3: User.stories_max_id is types.RecentStory in Telethon 1.46
# ---------------------------------------------------------------------------


def test_serialize_user_recent_story_unwrapping() -> None:
    u_with_id = types.User(
        id=11,
        first_name="Alice",
        stories_max_id=types.RecentStory(live=False, max_id=42),
    )
    full = SimpleNamespace(full_user=SimpleNamespace(about="hi", stories=None))
    out = serialize_user(u_with_id, full_info=full)
    assert out["stories_max_id"] == 42

    u_live_no_id = types.User(
        id=12,
        first_name="Bob",
        stories_max_id=types.RecentStory(live=True, max_id=None),
    )
    out2 = serialize_user(u_live_no_id, full_info=full)
    assert "stories_max_id" not in out2

    u_bool_guard = SimpleNamespace(id=13, first_name="Bool", stories_max_id=True)
    out3 = serialize_user(u_bool_guard, full_info=full)
    assert "stories_max_id" not in out3

    u_plain_int = SimpleNamespace(id=14, first_name="Plain", stories_max_id=99)
    out4 = serialize_user(u_plain_int, full_info=full)
    assert out4["stories_max_id"] == 99


# ---------------------------------------------------------------------------
# 2. CRITICAL #5: around_id topic scope, scheduled topic filter, topic SearchRequest
# ---------------------------------------------------------------------------


async def test_tg_messages_around_id_enforces_topic_policy(tmp_path: Path) -> None:
    forum = types.Channel(
        id=710,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = forum
    base_dt = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    client.messages_by_chat[cid] = [
        SimpleNamespace(id=48, chat_id=cid, date=base_dt, raw_text="ok before", topic_id=10, out=False),
        SimpleNamespace(id=49, chat_id=cid, date=base_dt, raw_text="secret before", topic_id=20, out=False),
        SimpleNamespace(id=50, chat_id=cid, date=base_dt, raw_text="secret target", topic_id=20, out=False),
        SimpleNamespace(id=51, chat_id=cid, date=base_dt, raw_text="ok target", topic_id=10, out=False),
        SimpleNamespace(id=52, chat_id=cid, date=base_dt, raw_text="ok after", topic_id=10, out=False),
    ]

    # Target message 50 belongs to disallowed topic 20 -> must NOT be leaked!
    denied = await call_json(
        srv, "tg_messages", {"chat": cid, "topic_id": 10, "around_id": 50, "context_size": 2}
    )
    assert denied["ok"] is False
    assert denied["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # Even if iter_messages ignores reply_to and yields topic-20 neighbors, they are filtered out!
    async def leaky_iter_messages(entity: Any, limit: int | None = None, **kwargs: Any):
        for m in client.messages_by_chat[cid]:
            if kwargs.get("max_id") and m.id >= kwargs["max_id"]:
                continue
            if kwargs.get("min_id") and m.id <= kwargs["min_id"]:
                continue
            yield m

    client.iter_messages = leaky_iter_messages  # type: ignore[method-assign]
    ok = await call_json(
        srv, "tg_messages", {"chat": cid, "topic_id": 10, "around_id": 51, "context_size": 2}
    )
    assert ok["ok"] is True
    assert [m["id"] for m in ok["data"]["messages"]] == [48, 51, 52]
    ctx.mirror.close()


async def test_tg_messages_scheduled_filters_by_topic_and_policy(tmp_path: Path) -> None:
    forum = types.Channel(
        id=711,
        title="Sched Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = forum
    dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    sched_msgs = [
        SimpleNamespace(id=101, chat_id=cid, date=dt, raw_text="allowed sched", topic_id=10, out=True),
        SimpleNamespace(id=102, chat_id=cid, date=dt, raw_text="secret sched", topic_id=20, out=True),
    ]

    # Simulate real Telethon GetScheduledHistoryRequest which ignores reply_to!
    async def scheduled_ignores_reply_to(entity: Any, limit: int | None = None, **kwargs: Any):
        assert kwargs.get("scheduled") is True
        for m in sched_msgs:
            yield m

    client.iter_messages = scheduled_ignores_reply_to  # type: ignore[method-assign]
    res = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 10, "kind": "scheduled"})
    assert res["ok"] is True
    assert [m["id"] for m in res["data"]["messages"]] == [101]
    ctx.mirror.close()


async def test_tg_messages_topic_search_and_filter_uses_search_request(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    forum = types.Channel(
        id=712,
        title="Work Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    client.entities[cid] = forum
    alice = types.User(id=401, first_name="Alice", username="alice")
    dt = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    search_reqs: list[functions.messages.SearchRequest] = []

    async def get_input_entity(ent: Any) -> Any:
        return types.InputPeerChannel(channel_id=712, access_hash=999)

    async def handle_call(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.messages.SearchRequest):
            search_reqs.append(req)
            return types.messages.ChannelMessages(
                pts=1,
                count=1,
                messages=[
                    SimpleNamespace(
                        id=301,
                        chat_id=cid,
                        from_id=types.PeerUser(user_id=401),
                        date=dt,
                        raw_text="Invoice for Q4",
                        reply_to=types.MessageReplyHeader(
                            forum_topic=True, reply_to_top_id=10, reply_to_msg_id=10
                        ),
                        media=types.MessageMediaPhoto(),
                        pinned=True,
                        out=False,
                    )
                ],
                topics=[],
                chats=[forum],
                users=[alice],
            )
        return await default_call(req)

    hooked = _install_hooked_client(ctx, handle_call)
    hooked.get_input_entity = get_input_entity  # type: ignore[attr-defined]

    # 1. topic_id + query -> uses SearchRequest with top_msg_id=10 & InputMessagesFilterEmpty
    r1 = await call_json(
        srv,
        "tg_messages",
        {"chat": cid, "topic_id": 10, "query": "invoice", "after_id": 100, "before_id": 500, "limit": 5},
    )
    assert r1["ok"] is True
    assert len(search_reqs) == 1
    req1 = search_reqs[0]
    assert req1.top_msg_id == 10
    assert req1.q == "invoice"
    assert isinstance(req1.filter, types.InputMessagesFilterEmpty)
    assert req1.offset_id == 500
    assert req1.max_id == 500
    assert req1.min_id == 100
    assert isinstance(req1.peer, types.InputPeerChannel)
    assert r1["data"]["messages"][0]["sender"] == "Alice"
    assert r1["data"]["messages"][0]["pinned"] is True

    # 2. topic_id + kind="photos" -> uses SearchRequest with InputMessagesFilterPhotos
    r2 = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 10, "kind": "photos", "limit": 5})
    assert r2["ok"] is True
    assert len(search_reqs) == 2
    assert search_reqs[1].top_msg_id == 10
    assert isinstance(search_reqs[1].filter, types.InputMessagesFilterPhotos)

    # 3. RPCError from SearchRequest MUST propagate (not silently fall back to iter_messages)
    async def flood_call(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.messages.SearchRequest):
            err = tl_errors.FloodWaitError(request=None, capture=15)
            err.seconds = 15
            raise err
        return await default_call(req)

    hooked._tl_hook = flood_call
    r_err = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 10, "query": "invoice"})
    assert r_err["ok"] is False
    assert r_err["error"]["code"] == "FLOOD_WAIT"
    ctx.mirror.close()


async def test_tg_messages_topic_search_fallback_for_simple_mock(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    forum = types.Channel(
        id=713,
        title="Mock Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    client.entities[cid] = forum
    dt = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=1,
            chat_id=cid,
            date=dt,
            raw_text="Invoice photo",
            topic_id=10,
            media=types.MessageMediaPhoto(),
            pinned=False,
            out=False,
        ),
        SimpleNamespace(
            id=2,
            chat_id=cid,
            date=dt,
            raw_text="Invoice text only",
            topic_id=10,
            media=None,
            pinned=True,
            out=False,
        ),
        SimpleNamespace(
            id=3,
            chat_id=cid,
            date=dt,
            raw_text="Other topic photo",
            topic_id=20,
            media=types.MessageMediaPhoto(),
            pinned=True,
            out=False,
        ),
    ]

    # FakeTelegramClient raises AssertionError on SearchRequest -> falls back cleanly to local filtering!
    res = await call_json(
        srv, "tg_messages", {"chat": cid, "topic_id": 10, "query": "invoice", "kind": "photos"}
    )
    assert res["ok"] is True
    assert [m["id"] for m in res["data"]["messages"]] == [1]

    res_pin = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 10, "kind": "pinned"})
    assert res_pin["ok"] is True
    assert [m["id"] for m in res_pin["data"]["messages"]] == [2]
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 3. HIGH #7: Policy enforcement on tg_search (public_chats/public_posts) & tg_people
# ---------------------------------------------------------------------------


async def test_policy_enforced_across_tg_search_and_tg_people(tmp_path: Path) -> None:
    pub_allowed = types.Channel(
        id=910,
        title="Allowed Pub",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="allowed_pub",
        broadcast=True,
    )
    pub_blocked = types.Channel(
        id=911,
        title="Blocked Pub",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="blocked_pub",
        broadcast=True,
    )
    alice = types.User(id=101, first_name="Alice", username="alice")
    bob = types.User(id=202, first_name="Bob", username="bob")
    allowed_pub_cid = entity_id(pub_allowed)
    assert allowed_pub_cid is not None

    srv, ctx, client = make_env(tmp_path, allowed_chats=("101", str(allowed_pub_cid)))
    client.entities["alice"] = alice
    client.entities[101] = alice
    client.entities["bob"] = bob
    client.entities[202] = bob
    client.contacts = [alice, bob]
    client.profile_photos[101] = []
    client.profile_photos[202] = []
    ctx.mirror.set_alias("main", 101, "good_alias", username="alice")
    ctx.mirror.set_alias("main", 202, "secret_alias", username="bob")

    # 1. public_chats: prefers res.results over private my_results AND enforces policy!
    async def contacts_search_found(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.contacts.SearchRequest):
            return types.contacts.Found(
                my_results=[types.PeerUser(user_id=101), types.PeerUser(user_id=202)],
                results=[types.PeerChannel(channel_id=910), types.PeerChannel(channel_id=911)],
                chats=[pub_allowed, pub_blocked],
                users=[alice, bob],
            )
        return await default_call(req)

    hooked = _install_hooked_client(ctx, contacts_search_found)
    r_pub = await call_json(srv, "tg_search", {"query": "pub", "scope": "public_chats"})
    assert r_pub["ok"] is True
    # Only allowed global channel 910 returned; blocked channel 911 AND private users in my_results excluded!
    assert [x["username"] for x in r_pub["data"]["results"]] == ["allowed_pub"]

    # Also verify without allowlist: private contacts in my_results are NOT returned when global results exist
    srv_open, ctx_open, _ = make_env(tmp_path / "open")

    async def open_found(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.contacts.SearchRequest):
            return types.contacts.Found(
                my_results=[types.PeerUser(user_id=202)],
                results=[types.PeerChannel(channel_id=910)],
                chats=[pub_allowed],
                users=[bob],
            )
        return await default_call(req)

    _install_hooked_client(ctx_open, open_found)
    r_open = await call_json(srv_open, "tg_search", {"query": "pub", "scope": "public_chats"})
    assert r_open["ok"] is True
    assert [x["username"] for x in r_open["data"]["results"]] == ["allowed_pub"]
    ctx_open.mirror.close()

    # 2. public_posts: filters out disallowed channels
    hooked.public_posts_response = SimpleNamespace(
        messages=[
            SimpleNamespace(
                id=1,
                peer_id=types.PeerChannel(channel_id=910),
                date=datetime(2026, 12, 14, tzinfo=UTC),
                raw_text="allowed post",
                out=False,
            ),
            SimpleNamespace(
                id=2,
                peer_id=types.PeerChannel(channel_id=911),
                date=datetime(2026, 12, 14, tzinfo=UTC),
                raw_text="blocked post",
                out=False,
            ),
        ],
        chats=[pub_allowed, pub_blocked],
        users=[],
        next_rate=None,
    )
    r_posts = await call_json(srv, "tg_search", {"query": "post", "scope": "public_posts"})
    assert r_posts["ok"] is True
    assert [m["id"] for m in r_posts["data"]["results"]] == [1]

    # 3. tg_people single-target actions block bob (202) and allow alice (101)
    for act in ("resolve", "profile", "photos"):
        denied = await call_json(srv, "tg_people", {"action": act, "query": "@bob"})
        assert denied["ok"] is False, f"expected {act} on @bob to be denied"
        assert denied["error"]["code"] == "CHAT_ACCESS_DENIED"
        allowed = await call_json(srv, "tg_people", {"action": act, "query": "@alice"})
        assert allowed["ok"] is True, f"expected {act} on @alice to succeed"

    # 4. tg_people list actions filter contacts and aliases
    r_contacts = await call_json(srv, "tg_people", {"action": "contacts"})
    assert r_contacts["ok"] is True
    assert [c["id"] for c in r_contacts["data"]["contacts"]] == [101]

    r_aliases = await call_json(srv, "tg_people", {"action": "aliases"})
    assert r_aliases["ok"] is True
    assert [a["alias"] for a in r_aliases["data"]["aliases"]] == ["good_alias"]
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 4. HIGH #8: client.get_stats preference + StatsGraphAsync.token / StatsGraphError.error
# ---------------------------------------------------------------------------


async def test_stats_prefers_client_get_stats_and_serializes_async_and_error(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    chan = types.Channel(
        id=820,
        title="Metrics",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="metrics_ch",
        broadcast=True,
    )
    cid = entity_id(chan)
    assert cid is not None
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=55, chat_id=cid, date=datetime(2026, 12, 14, tzinfo=UTC), raw_text="post", out=False
        )
    ]

    get_stats_calls: list[tuple[Any, Any]] = []

    async def fake_get_stats(ent: Any, message: Any = None) -> Any:
        get_stats_calls.append((ent, message))
        if message is not None:
            return SimpleNamespace(
                views_graph=types.StatsGraphAsync(token="async_tok_55"),
                reactions_by_emotion_graph=types.StatsGraphError(error="STATS_UNAVAILABLE"),
            )
        return SimpleNamespace(
            followers=SimpleNamespace(current=1000, previous=950),
            views_graph=types.StatsGraphAsync(token="chan_tok"),
        )

    client.get_stats = fake_get_stats  # type: ignore[attr-defined]

    ch_res = await call_json(srv, "tg_chats", {"chat": cid, "include": ["stats"]})
    assert ch_res["ok"] is True
    assert ch_res["data"]["stats"]["followers"]["current"] == 1000.0
    assert ch_res["data"]["stats"]["views_graph"] == {"async_token": "chan_tok"}
    assert get_stats_calls[0] == (chan, None)

    msg_res = await call_json(srv, "tg_messages", {"chat": cid, "ids": [55], "include": ["stats"]})
    assert msg_res["ok"] is True
    st = msg_res["data"]["messages"][0]["stats"]
    assert st["views_graph"] == {"async_token": "async_tok_55"}
    assert st["reactions_by_emotion_graph"] == {"error": "STATS_UNAVAILABLE"}
    assert get_stats_calls[1] == (chan, 55)

    # Also verify zoom_token fallback in serialize_stats
    s_zoom = serialize_stats(SimpleNamespace(views_graph=SimpleNamespace(json=None, zoom_token="z_tok")))
    assert s_zoom["views_graph"] == {"async_token": "z_tok"}
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 5. HIGH #10 & LOW #28: Basic group profile (GetFullChatRequest) & full.users matching
# ---------------------------------------------------------------------------


async def test_tg_people_profile_basic_group_and_full_users_matching(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    basic_grp = types.Chat(
        id=333,
        title="Small Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        version=1,
    )
    grp_cid = entity_id(basic_grp)
    assert grp_cid is not None
    client.entities[grp_cid] = basic_grp

    other_user = types.User(id=9999, first_name="Wrong", username="wrong_first")
    target_user = types.User(id=505, first_name="Right", username="right_target")
    client.entities["right_target"] = target_user
    client.entities[505] = target_user
    client.full_users[505] = SimpleNamespace(
        full_user=SimpleNamespace(
            id=505, about="Matched by id", common_chats_count=2, personal_channel_id=None, stories=None
        ),
        users=[other_user, target_user],
    )

    full_chat_reqs: list[int] = []

    async def handle_call(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.messages.GetFullChatRequest):
            full_chat_reqs.append(req.chat_id)
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    about="Basic group bio",
                    participants=SimpleNamespace(participants=[1, 2, 3]),
                )
            )
        if isinstance(req, functions.channels.GetFullChannelRequest) and isinstance(req.channel, types.Chat):
            raise TypeError("GetFullChannelRequest must not be called on basic types.Chat")
        return await default_call(req)

    _install_hooked_client(ctx, handle_call)

    # HIGH #10: basic group profile uses GetFullChatRequest(chat_id=333)
    grp_prof = await call_json(srv, "tg_people", {"action": "profile", "query": str(grp_cid)})
    assert grp_prof["ok"] is True
    assert full_chat_reqs == [333]
    assert grp_prof["data"]["about"] == "Basic group bio"
    assert grp_prof["data"]["participants_count"] == 3

    # LOW #28: full.users picks u.id == full.full_user.id, not users[0]
    u_prof = await call_json(srv, "tg_people", {"action": "profile", "query": "@right_target"})
    assert u_prof["ok"] is True
    assert u_prof["data"]["id"] == 505
    assert u_prof["data"]["username"] == "right_target"
    assert u_prof["data"]["name"] == "Right"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 6. MEDIUM #15: Topic-scoped last_message omission & folder peer_id filtering
# ---------------------------------------------------------------------------


async def test_tg_chats_topic_scoped_last_message_and_folder_filtering(tmp_path: Path) -> None:
    forum = types.Channel(
        id=600,
        title="Scoped Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    # Dialog whose last message is in DISALLOWED topic 20
    dlg_secret_last = SimpleNamespace(
        id=cid,
        entity=forum,
        name="Scoped Forum",
        unread_count=1,
        archived=False,
        is_muted=False,
        message=SimpleNamespace(
            id=999,
            date=now,
            out=False,
            raw_text="Top secret topic 20 message",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_top_id=20, reply_to_msg_id=20),
            media=None,
        ),
    )
    client.dialogs = [dlg_secret_last]
    client.folders = [
        types.DialogFilter(
            id=3,
            title=types.TextWithEntities(text="Projects", entities=[]),
            pinned_peers=[
                types.InputPeerChannel(channel_id=600, access_hash=0),
                types.InputPeerUser(user_id=999, access_hash=0),
            ],
            include_peers=[
                types.InputPeerChannel(channel_id=600, access_hash=0),
                types.InputPeerUser(user_id=888, access_hash=0),
            ],
            exclude_peers=[types.InputPeerUser(user_id=777, access_hash=0)],
        )
    ]

    res = await call_json(srv, "tg_chats", {"include_last_message": True, "include": ["folders"]})
    assert res["ok"] is True
    assert len(res["data"]["chats"]) == 1
    assert "last_message" not in res["data"]["chats"][0]
    folder = res["data"]["folders"][0]
    assert folder["include_peer_ids"] == [cid]
    assert folder["pinned_peer_ids"] == [cid]
    assert folder["exclude_peer_ids"] == []

    # Now dialog's last message is in ALLOWED topic 10 -> last_message IS included
    dlg_secret_last.message = SimpleNamespace(
        id=1000,
        date=now,
        out=False,
        raw_text="Allowed topic 10 message",
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_top_id=10, reply_to_msg_id=10),
        media=None,
    )
    res2 = await call_json(srv, "tg_chats", {"include_last_message": True})
    assert res2["ok"] is True
    assert res2["data"]["chats"][0]["last_message"]["text"] == "Allowed topic 10 message"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 7. MEDIUM #16: FloodWait / rate limit NOT swallowed in read_by, stats, profile
# ---------------------------------------------------------------------------


async def test_floodwait_not_swallowed_in_read_by_stats_and_profile(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    chan = types.Channel(
        id=650,
        title="Chan",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        broadcast=True,
    )
    cid = entity_id(chan)
    assert cid is not None
    client.entities[cid] = chan
    alice = types.User(id=101, first_name="Alice", username="alice")
    client.entities["alice"] = alice
    client.entities[101] = alice
    client.messages_by_chat[cid] = [
        SimpleNamespace(id=10, chat_id=cid, date=datetime(2026, 12, 14, tzinfo=UTC), raw_text="hi", out=False)
    ]

    # 1. FloodWait in read_by propagates and records in FloodGate
    async def flood_read_by(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.messages.GetMessageReadParticipantsRequest):
            e = tl_errors.FloodWaitError(request=None, capture=12)
            e.seconds = 12
            raise e
        return await default_call(req)

    hooked = _install_hooked_client(ctx, flood_read_by)
    r1 = await call_json(srv, "tg_messages", {"chat": cid, "ids": [10], "include": ["read_by"]})
    assert r1["ok"] is False
    assert r1["error"]["code"] == "FLOOD_WAIT"
    assert ctx.floodgate.snapshot("main", "history").retry_after_sec > 0

    # Reset FloodGate and verify FloodPremiumWaitError in stats propagates too
    ctx.floodgate = FloodGate()

    async def flood_stats(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.stats.GetMessageStatsRequest):
            e = tl_errors.FloodPremiumWaitError(request=None, capture=9)
            e.seconds = 9
            raise e
        return await default_call(req)

    hooked._tl_hook = flood_stats
    r2 = await call_json(srv, "tg_messages", {"chat": cid, "ids": [10], "include": ["stats"]})
    assert r2["ok"] is False
    assert r2["error"]["code"] == "FLOOD_WAIT"
    assert ctx.floodgate.snapshot("main", "history").retry_after_sec > 0

    # Non-rate-limit error in read_by still captured gracefully
    ctx.floodgate = FloodGate()

    async def perm_read_by(req: Any, default_call: Any) -> Any:
        if isinstance(req, functions.messages.GetMessageReadParticipantsRequest):
            raise tl_errors.ChatAdminRequiredError(request=None)
        return await default_call(req)

    hooked._tl_hook = perm_read_by
    r_ok = await call_json(srv, "tg_messages", {"chat": cid, "ids": [10], "include": ["read_by"]})
    assert r_ok["ok"] is True
    assert r_ok["data"]["messages"][0]["read_by_error"] == "ChatAdminRequiredError"

    # 3. FloodWait in profile get_profile_photos propagates instead of being swallowed
    ctx.floodgate = FloodGate()
    hooked._tl_hook = None

    async def flood_photos(entity: Any, limit: int | None = None, **kwargs: Any) -> Any:
        e = tl_errors.FloodWaitError(request=None, capture=8)
        e.seconds = 8
        raise e

    hooked.get_profile_photos = flood_photos  # type: ignore[method-assign]
    r3 = await call_json(srv, "tg_people", {"action": "profile", "query": "@alice"})
    assert r3["ok"] is False
    assert r3["error"]["code"] == "FLOOD_WAIT"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 8. MEDIUM #18: Mirror calls offloaded via asyncio.to_thread
# ---------------------------------------------------------------------------


async def test_mirror_calls_offloaded_to_worker_thread(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    main_tid = threading.get_ident()
    observed: dict[str, list[int]] = {
        "upsert_chats": [],
        "upsert_topics": [],
        "upsert_messages": [],
        "list_aliases": [],
        "stats": [],
    }

    for method_name in list(observed):
        orig = getattr(ctx.mirror, method_name)

        def _make_wrapper(name: str, fn: Any) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                observed[name].append(threading.get_ident())
                return fn(*args, **kwargs)

            return _wrapped

        setattr(ctx.mirror, method_name, _make_wrapper(method_name, orig))

    forum = types.Channel(
        id=660,
        title="Thread Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    client.entities[cid] = forum
    client.topics_by_chat[cid] = [
        SimpleNamespace(id=1, title="Gen", closed=False, pinned=False, unread_count=0)
    ]
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=10, chat_id=cid, date=datetime(2026, 12, 14, tzinfo=UTC), raw_text="msg", out=False
        )
    ]

    await call_json(srv, "tg_chats", {"chat": cid, "include": ["topics"]})
    await call_json(srv, "tg_messages", {"chat": cid})
    await call_json(srv, "tg_people", {"action": "aliases"})
    await call_json(srv, "tg_health", {})

    for name, tids in observed.items():
        assert tids, f"expected {name} to be called"
        assert all(tid != main_tid for tid in tids), f"{name} ran on event-loop thread {main_tid}!"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 9. MEDIUM #19: chat_to_mirror_row & message_to_mirror_row preserve metadata
# ---------------------------------------------------------------------------


def test_mirror_row_preserves_optional_metadata_and_pinned() -> None:
    # Bare entity serialization does not clobber dialog metadata
    entity = types.Channel(
        id=700,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        broadcast=True,
    )
    entity_row = chat_to_mirror_row("main", serialize_chat(entity))
    assert entity_row["is_archived"] is None
    assert entity_row["is_muted"] is None
    assert entity_row["unread_count"] is None
    assert entity_row["folder_ids_json"] is None

    # Dialog serialization provides explicit metadata
    dlg = SimpleNamespace(
        id=entity_id(entity),
        entity=entity,
        unread_count=7,
        archived=True,
        is_muted=True,
        message=None,
    )
    dlg_dict = serialize_chat(dlg)
    dlg_row = chat_to_mirror_row("main", dlg_dict)
    assert dlg_row["is_archived"] == 1
    assert dlg_row["is_muted"] == 1
    assert dlg_row["unread_count"] == 7
    assert dlg_row["folder_ids_json"] is None

    dlg_dict["folder_ids"] = [2, 5]
    assert chat_to_mirror_row("main", dlg_dict)["folder_ids_json"] == "[2, 5]"

    # serialize_message + message_to_mirror_row pinned handling
    m_pinned = SimpleNamespace(id=1, chat_id=100, raw_text="a", pinned=True, out=False)
    m_unpinned = SimpleNamespace(id=2, chat_id=100, raw_text="b", pinned=False, out=False)
    m_unknown = SimpleNamespace(id=3, chat_id=100, raw_text="c", out=False)

    d_pinned = serialize_message(m_pinned)
    d_unpinned = serialize_message(m_unpinned)
    d_unknown = serialize_message(m_unknown)

    assert d_pinned["pinned"] is True
    assert d_unpinned["pinned"] is False
    assert "pinned" not in d_unknown

    assert message_to_mirror_row("main", d_pinned)["is_pinned"] == 1
    assert message_to_mirror_row("main", d_unpinned)["is_pinned"] == 0
    assert message_to_mirror_row("main", d_unknown)["is_pinned"] is None


# ---------------------------------------------------------------------------
# 10. MEDIUM #20: tg_wait passes chat_username to policy checks
# ---------------------------------------------------------------------------


async def test_tg_wait_passes_chat_username_to_policy(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path, allowed_chats=("@allowed_ch:10",))

    class FakeWaitBus:
        async def wait(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "boot_id": "boot1",
                "last_seq": 3,
                "reset": False,
                "gap": False,
                "settled": True,
                "events": [
                    {
                        "seq": 1,
                        "account": "main",
                        "kind": "new",
                        "chat_id": -100111,
                        "chat_username": "allowed_ch",
                        "topic_id": 10,
                        "msg_id": 1,
                        "text": "ok",
                    },
                    {
                        "seq": 2,
                        "account": "main",
                        "kind": "new",
                        "chat_id": -100111,
                        "chat_username": "allowed_ch",
                        "topic_id": 20,
                        "msg_id": 2,
                        "text": "wrong topic",
                    },
                    {
                        "seq": 3,
                        "account": "main",
                        "kind": "new",
                        "chat_id": -100222,
                        "chat_username": "other_ch",
                        "topic_id": 10,
                        "msg_id": 3,
                        "text": "wrong chat",
                    },
                ],
            }

    ctx.bus = FakeWaitBus()
    res = await call_json(srv, "tg_wait", {"after_seq": 0, "timeout": 1.0})
    assert res["ok"] is True
    assert [ev["msg_id"] for ev in res["data"]["events"]] == [1]
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 11. MEDIUM #22: linked_chat_id and personal_channel_id marked as -100...
# ---------------------------------------------------------------------------


async def test_linked_chat_id_and_personal_channel_id_marked(tmp_path: Path) -> None:
    assert mark_channel_id(123456) == tl_utils.get_peer_id(types.PeerChannel(123456))
    assert mark_channel_id(-100123456) == -100123456
    assert mark_channel_id(None) is None

    srv, ctx, client = make_env(tmp_path)
    chan = types.Channel(
        id=950,
        title="Broadcast",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="bcast",
        broadcast=True,
    )
    cid = entity_id(chan)
    assert cid is not None
    client.entities[cid] = chan
    client.entities["bcast"] = chan
    client.full_channels[cid] = SimpleNamespace(
        full_chat=SimpleNamespace(
            about="Broadcast bio",
            participants_count=50,
            online_count=5,
            linked_chat_id=123456789,
            slowmode_seconds=0,
        )
    )

    ch_full = await call_json(srv, "tg_chats", {"chat": "@bcast", "include": ["full"]})
    assert ch_full["ok"] is True
    expected_linked = tl_utils.get_peer_id(types.PeerChannel(123456789))
    assert ch_full["data"]["linked_chat_id"] == expected_linked

    ch_prof = await call_json(srv, "tg_people", {"action": "profile", "query": "@bcast"})
    assert ch_prof["ok"] is True
    assert ch_prof["data"]["linked_chat_id"] == expected_linked

    u = types.User(id=101, first_name="Owner", username="owner")
    client.entities["owner"] = u
    client.entities[101] = u
    client.full_users[101] = SimpleNamespace(
        full_user=SimpleNamespace(
            id=101, about="bio", common_chats_count=0, personal_channel_id=987654321, stories=None
        ),
        users=[u],
    )
    u_prof = await call_json(srv, "tg_people", {"action": "profile", "query": "@owner"})
    assert u_prof["ok"] is True
    assert u_prof["data"]["personal_channel_id"] == tl_utils.get_peer_id(types.PeerChannel(987654321))
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 12. MEDIUM #25, LOW #31: registry enums/tg_sql hiding, SERVER_INSTRUCTIONS,
#     truncated/scanned signals, extract_topic_id, double-resolve fix, username_lookup, warm_peer
# ---------------------------------------------------------------------------


async def test_registry_allowlist_hides_tg_sql_literal_enums_and_instructions(tmp_path: Path) -> None:
    assert "view/sheet/inspect" in SERVER_INSTRUCTIONS

    srv_allow, ctx_allow, _ = make_env(tmp_path / "allow", allowed_chats=("101",))
    allow_names = {t.name for t in await srv_allow.list_tools()}
    assert "tg_sql" not in allow_names
    with pytest.raises(TgMcpError) as exc:
        await tg_sql_impl(ctx_allow, timer=CallTimer(10.0), sql="SELECT 1")
    assert exc.value.code == "SQL_DISABLED_WITH_CHAT_ALLOWLIST"
    ctx_allow.mirror.close()

    srv_all, ctx_all, _ = make_env(tmp_path / "all", exposed_spec="all")
    tools = await srv_all.list_tools()
    by_name = {t.name: t.input_schema for t in tools}

    def _has_enum(prop_schema: dict[str, Any]) -> bool:
        if "enum" in prop_schema:
            return True
        return any("enum" in sub for sub in prop_schema.get("anyOf", []) if isinstance(sub, dict))

    assert _has_enum(by_name["tg_chats"]["properties"]["chat_type"])
    assert _has_enum(by_name["tg_messages"]["properties"]["kind"])
    assert _has_enum(by_name["tg_search"]["properties"]["scope"])
    assert _has_enum(by_name["tg_people"]["properties"]["action"])
    assert _has_enum(by_name["tg_people"]["properties"]["story_scope"])
    assert _has_enum(by_name["tg_media"]["properties"]["action"])
    assert _has_enum(by_name["tg_draft"]["properties"]["action"])
    assert _has_enum(by_name["tg_send"]["properties"]["parse_mode"])

    dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
    schema_bytes = len(json.dumps(dumped, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert schema_bytes <= 18 * 1024
    ctx_all.mirror.close()


async def test_honest_truncated_and_scanned_signals(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    forum = types.Channel(
        id=770,
        title="Big Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    client.entities[cid] = forum
    alice = types.User(id=101, first_name="Alice", username="alice")
    client.entities[101] = alice
    client.entities["alice"] = alice

    # 1. tg_chats single-chat topics/participants/admins/banned truncation & scanned
    client.topics_by_chat[cid] = [
        SimpleNamespace(id=i, title=f"Topic {i}", closed=False, pinned=False, unread_count=0)
        for i in range(1, 5)
    ]
    client.participants_by_chat[cid] = [types.User(id=i, first_name=f"U{i}") for i in range(1, 5)]
    client.admins_by_chat[cid] = [types.User(id=i, first_name=f"A{i}") for i in range(1, 5)]
    client.banned_by_chat[cid] = [types.User(id=i, first_name=f"B{i}") for i in range(1, 5)]

    c_res = await call_json(
        srv,
        "tg_chats",
        {"chat": cid, "include": ["topics", "participants", "admins", "banned"], "limit": 2},
    )
    assert c_res["ok"] is True
    assert len(c_res["data"]["topics"]) == 2
    assert len(c_res["data"]["participants"]) == 2
    assert len(c_res["data"]["admins"]) == 2
    assert len(c_res["data"]["banned"]) == 2
    assert c_res["meta"]["truncated"] is True
    assert c_res["meta"]["scanned"] >= 12
    assert set(c_res["meta"]["truncated_sections"]) == {"topics", "participants", "admins", "banned"}

    # 2. tg_messages fetch_cap exhaustion (100 yielded messages skipped by to_date -> truncated=True!)
    future_dt = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    client.messages_by_chat[cid] = [
        SimpleNamespace(id=i, chat_id=cid, date=future_dt, raw_text=f"m{i}", out=False) for i in range(1, 130)
    ]
    orig_iter = client.iter_messages

    async def iter_ignoring_offset_date(entity: Any, limit: int | None = None, **kwargs: Any):
        kwargs.pop("offset_date", None)
        async for m in orig_iter(entity, limit=limit, **kwargs):
            yield m

    client.iter_messages = iter_ignoring_offset_date  # type: ignore[method-assign]
    m_res = await call_json(srv, "tg_messages", {"chat": cid, "to_date": "2026-12-10", "limit": 5})
    assert m_res["ok"] is True
    assert m_res["data"]["messages"] == []
    assert m_res["meta"]["scanned"] == 100
    assert m_res["meta"]["truncated"] is True
    client.iter_messages = orig_iter  # type: ignore[method-assign]

    # 3. tg_search my_chats & public_chats scanned & truncated
    s_my = await call_json(srv, "tg_search", {"query": "m", "scope": "my_chats", "limit": 3})
    assert s_my["ok"] is True
    assert s_my["meta"]["scanned"] == 4
    assert s_my["meta"]["truncated"] is True

    client.public_chat_results = (
        [
            types.Channel(
                id=800 + i,
                title=f"C{i}",
                photo=types.ChatPhotoEmpty(),
                date=None,
                username=f"ch{i}",
                broadcast=True,
            )
            for i in range(4)
        ],
        [],
    )
    s_pub = await call_json(srv, "tg_search", {"query": "ch", "scope": "public_chats", "limit": 2})
    assert s_pub["ok"] is True
    assert len(s_pub["data"]["results"]) == 2
    assert s_pub["meta"]["scanned"] == 3
    assert s_pub["meta"]["truncated"] is True

    # 4. tg_people stories, photos, common_chats, contacts scanned & truncated
    client.stories_active[101] = [
        types.StoryItem(
            id=i, date=future_dt, expire_date=None, media=types.MessageMediaPhoto(), caption=f"s{i}"
        )
        for i in range(1, 5)
    ]
    st_res = await call_json(
        srv, "tg_people", {"action": "stories", "query": "@alice", "story_scope": "active", "limit": 2}
    )
    assert st_res["ok"] is True
    assert st_res["meta"]["scanned"] == 3
    assert st_res["meta"]["truncated"] is True

    client.profile_photos[101] = [
        types.Photo(id=900 + i, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2)
        for i in range(4)
    ]
    ph_res = await call_json(srv, "tg_people", {"action": "photos", "query": "@alice", "limit": 2})
    assert ph_res["ok"] is True
    assert ph_res["meta"]["scanned"] == 2
    assert ph_res["meta"]["truncated"] is True

    client.common_chats = [
        types.Channel(id=850 + i, title=f"Shared{i}", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)
        for i in range(4)
    ]
    cc_res = await call_json(srv, "tg_people", {"action": "common_chats", "query": "@alice", "limit": 2})
    assert cc_res["ok"] is True
    assert cc_res["meta"]["scanned"] == 3
    assert cc_res["meta"]["truncated"] is True

    client.contacts = [types.User(id=300 + i, first_name=f"Contact{i}") for i in range(4)]
    ct_res = await call_json(srv, "tg_people", {"action": "contacts", "limit": 2})
    assert ct_res["ok"] is True
    assert ct_res["meta"]["scanned"] == 4
    assert ct_res["meta"]["truncated"] is True
    ctx.mirror.close()


def test_extract_topic_id_supports_reply_to_top_id_and_top_msg_id() -> None:
    m1 = SimpleNamespace(
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_top_id=10, reply_to_msg_id=11)
    )
    assert extract_topic_id(m1) == 10

    m2 = SimpleNamespace(reply_to=types.InputReplyToMessage(reply_to_msg_id=15, top_msg_id=12))
    assert extract_topic_id(m2) == 12

    m3 = SimpleNamespace(reply_to=None, top_msg_id=18)
    assert extract_topic_id(m3) == 18

    m4 = SimpleNamespace(reply_to=None, topic_id=22)
    assert extract_topic_id(m4) == 22


async def test_no_double_resolve_charge_username_lookup_and_warm_peer(tmp_path: Path) -> None:
    # 1. Real ClientPool + FloodGate: tg_people(action="resolve") charges AT MOST 1 resolve slot on miss, 0 on hit!
    alice = types.User(id=101, first_name="Alice", username="alice_one")
    bob = types.User(id=202, first_name="Bob", username="bob_two")

    class PoolClient(FakeTelegramClient):
        def is_connected(self) -> bool:
            return True

        async def connect(self) -> None:
            return None

        async def is_user_authorized(self) -> bool:
            return True

        async def get_entity(self, target: Any) -> Any:
            if target in (101, "alice_one", "@alice_one"):
                return alice
            if target in (202, "bob_two", "@bob_two"):
                return bob
            raise ValueError(f"Cannot find any entity corresponding to {target!r}")

    pool_client = PoolClient()
    gate = FloodGate(limits={"resolve": RateLimitSpec(max_calls=8, window_sec=60.0)})
    exposed, allow_dl, allow_send = parse_exposed_tools("all")
    cfg = AppConfig(
        accounts=(AccountConfig(label="main", api_id=1, api_hash="h"),),
        default_account="main",
        security=SecurityConfig(
            exposed_tools=exposed,
            allow_media_download=allow_dl,
            allow_file_send=allow_send,
            allowed_chat_rules=(),
            allowed_roots=(tmp_path,),
            server_roots_only=True,
            download_subdir="",
            audit_log_path=tmp_path / "audit.jsonl",
        ),
        transcribe=TranscribeConfig(),
        mirror=MirrorConfig(db_path=tmp_path / "m.sqlite3"),
        http=HttpConfig(),
    )
    real_pool = ClientPool(cfg, floodgate=gate, client_factory=lambda _: pool_client)
    await real_pool.start()

    srv, ctx, _ = make_env(tmp_path / "env")
    ctx.pool = real_pool
    ctx.floodgate = gate

    # First resolve (@alice_one): cache miss -> exactly 1 resolve slot consumed (8 -> 7, NOT 6!)
    r1 = await call_json(srv, "tg_people", {"action": "resolve", "query": "@alice_one"})
    assert r1["ok"] is True
    assert r1["data"]["id"] == 101
    assert gate.snapshot("main", "resolve").remaining == 7

    # Second resolve (@alice_one): cache hit -> 0 resolve slots consumed (still 7!)
    r2 = await call_json(srv, "tg_people", {"action": "resolve", "query": "@alice_one"})
    assert r2["ok"] is True
    assert gate.snapshot("main", "resolve").remaining == 7

    # Profile on uncached @bob_two: 1 resolve slot (7 -> 6) + 1 default slot (no double resolve charge!)
    r3 = await call_json(srv, "tg_people", {"action": "profile", "query": "@bob_two"})
    assert r3["ok"] is True
    assert gate.snapshot("main", "resolve").remaining == 6

    await real_pool.stop()

    # 2. resolve_chat_peer passes username_lookup when pool.resolve_peer accepts it
    captured_kwargs: dict[str, Any] = {}

    class UsernameAwarePool:
        async def resolve_peer(
            self,
            client: Any,
            account: str,
            chat: int | str,
            *,
            alias_lookup: Any = None,
            username_lookup: Any = None,
        ) -> Any:
            captured_kwargs["alias_lookup"] = alias_lookup
            captured_kwargs["username_lookup"] = username_lookup
            assert username_lookup is not None
            assert username_lookup(account, "known_chan") == -100999
            return types.Channel(
                id=999, title="Known", photo=types.ChatPhotoEmpty(), date=None, username="known_chan"
            )

    ctx.mirror.resolve_chat_username = lambda acc, u: -100999 if u == "known_chan" else None  # type: ignore[attr-defined]
    ctx.pool = UsernameAwarePool()
    ent = await resolve_chat_peer(ctx, pool_client, "main", "@known_chan")
    assert entity_id(ent) == entity_id(types.PeerChannel(999))
    assert callable(captured_kwargs["alias_lookup"])
    assert callable(captured_kwargs["username_lookup"])

    # 3. tg_chats calls pool.warm_peer(account, entity) on fetched dialogs
    warmed: list[tuple[str, Any]] = []
    srv2, ctx2, client2 = make_env(tmp_path / "warm")
    ctx2.pool.warm_peer = lambda acc, entity: warmed.append((acc, entity))  # type: ignore[attr-defined]
    ch = types.Channel(
        id=123, title="WarmCh", photo=types.ChatPhotoEmpty(), date=None, username="warmch", broadcast=True
    )
    client2.dialogs = [
        SimpleNamespace(
            id=entity_id(ch), entity=ch, unread_count=0, archived=False, is_muted=False, message=None
        )
    ]

    res_warm = await call_json(srv2, "tg_chats", {"limit": 10})
    assert res_warm["ok"] is True
    assert warmed == [("main", ch)]

    ctx.mirror.close()
    ctx2.mirror.close()


# ---------------------------------------------------------------------------
# 13. Wave 2: Strict include validation, default archived=False, forum unread
#     reconciliation, global mute defaults, unread_mark, GetPeerDialogsRequest,
#     folder completeness, cursor pagination, account="all", General topic=1,
#     around_id forum topic inference, after_id ascending pagination, from_user,
#     mirror chat+coverage sync, cached transcripts, read_by/stats caps,
#     public_chats/public_posts/contacts/resolve/tg_wait, dynamic instructions,
#     and tg_health fields.
# ---------------------------------------------------------------------------


async def test_strict_include_validation_rejects_typos(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path)

    with pytest.raises(TgMcpError) as exc_chats:
        await tg_chats_impl(ctx, timer=CallTimer(10.0), include=["topic"])
    assert exc_chats.value.code == "INVALID_ARGUMENT"
    assert "topics" in exc_chats.value.message
    assert "folders" in exc_chats.value.message

    with pytest.raises(TgMcpError) as exc_msgs:
        await tg_messages_impl(ctx, timer=CallTimer(10.0), chat=101, include=["reaction"])
    assert exc_msgs.value.code == "INVALID_ARGUMENT"
    assert "reactions" in exc_msgs.value.message
    assert "buttons" in exc_msgs.value.message

    # Through MCPServer tool call, invalid Literal enum raises ToolError via schema validation
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError):
        await srv.call_tool("tg_chats", {"include": ["not_a_section"]})
    ctx.mirror.close()


async def test_tg_chats_default_archived_false_and_folder_archived_interaction(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    u_active = types.User(id=1, first_name="Active", contact=True)
    u_arch = types.User(id=2, first_name="Archived", contact=True)
    client.dialogs = [
        SimpleNamespace(
            id=1,
            entity=u_active,
            unread_count=1,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(id=10, date=now, out=False, raw_text="hi", media=None),
        ),
        SimpleNamespace(
            id=2,
            entity=u_arch,
            unread_count=2,
            archived=True,
            is_muted=False,
            message=SimpleNamespace(
                id=20, date=now - timedelta(minutes=5), out=False, raw_text="old", media=None
            ),
        ),
    ]
    client.folders = [
        types.DialogFilter(
            id=10,
            title=types.TextWithEntities(text="AllContacts", entities=[]),
            pinned_peers=[],
            include_peers=[],
            exclude_peers=[],
            contacts=True,
            exclude_archived=False,
        ),
        types.DialogFilter(
            id=11,
            title=types.TextWithEntities(text="InboxContacts", entities=[]),
            pinned_peers=[],
            include_peers=[],
            exclude_peers=[],
            contacts=True,
            exclude_archived=True,
        ),
    ]

    # Default excludes archived and passes archived=False to iter_dialogs
    r_def = await call_json(srv, "tg_chats", {})
    assert r_def["ok"] is True
    assert [c["id"] for c in r_def["data"]["chats"]] == [1]
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_dialogs"]
    assert iter_calls[-1]["archived"] is False

    # archived=True -> archive only
    r_arch = await call_json(srv, "tg_chats", {"archived": True})
    assert r_arch["ok"] is True
    assert [c["id"] for c in r_arch["data"]["chats"]] == [2]

    # archived=None -> both active and archived
    r_both = await call_json(srv, "tg_chats", {"archived": None})
    assert r_both["ok"] is True
    assert [c["id"] for c in r_both["data"]["chats"]] == [1, 2]

    # Folder without exclude_archived: default archived=False still skips archived; archived=None includes archived
    r_f_def = await call_json(srv, "tg_chats", {"folder": "AllContacts"})
    assert r_f_def["ok"] is True
    assert [c["id"] for c in r_f_def["data"]["chats"]] == [1]

    r_f_all = await call_json(srv, "tg_chats", {"folder": "AllContacts", "archived": None})
    assert r_f_all["ok"] is True
    assert [c["id"] for c in r_f_all["data"]["chats"]] == [1, 2]

    # Folder WITH exclude_archived=True + archived=None -> respects folder.exclude_archived
    r_f_excl = await call_json(srv, "tg_chats", {"folder": "InboxContacts", "archived": None})
    assert r_f_excl["ok"] is True
    assert [c["id"] for c in r_f_excl["data"]["chats"]] == [1]

    # Simple mock iter_dialogs that doesn't accept archived= falls back cleanly
    async def simple_iter_dialogs(limit: int | None = None):
        for d in client.dialogs[:limit]:
            yield d

    client.iter_dialogs = simple_iter_dialogs  # type: ignore[method-assign]
    r_fallback = await call_json(srv, "tg_chats", {})
    assert r_fallback["ok"] is True
    assert [c["id"] for c in r_fallback["data"]["chats"]] == [1]
    ctx.mirror.close()


async def test_tg_chats_forum_unread_reconciliation_hides_false_unread(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    # Forum 1 ("Команда42"): Telegram dialog.unread_count=14, unread_mark=False, but ALL topics have unread_count=0!
    f_false = types.Channel(
        id=901, title="Команда42", photo=types.ChatPhotoEmpty(), date=now, megagroup=True, forum=True
    )
    cid_false = entity_id(f_false)
    assert cid_false is not None

    # Forum 2: dialog.unread_count=20, topics actually sum to 3 unread (2 + 1)
    f_real = types.Channel(
        id=902, title="Real Forum", photo=types.ChatPhotoEmpty(), date=now, megagroup=True, forum=True
    )
    cid_real = entity_id(f_real)
    assert cid_real is not None

    # Forum 3: dialog.unread_count=5, all topics unread_count=0, BUT unread_mark=True -> still unread!
    f_marked = types.Channel(
        id=903, title="Marked Forum", photo=types.ChatPhotoEmpty(), date=now, megagroup=True, forum=True
    )
    cid_marked = entity_id(f_marked)
    assert cid_marked is not None

    client.dialogs = [
        SimpleNamespace(
            id=cid_false,
            entity=f_false,
            unread_count=14,
            unread_mark=False,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(id=100, date=now, out=False, raw_text="old", media=None),
        ),
        SimpleNamespace(
            id=cid_real,
            entity=f_real,
            unread_count=20,
            unread_mark=False,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(id=200, date=now, out=False, raw_text="new", media=None),
        ),
        SimpleNamespace(
            id=cid_marked,
            entity=f_marked,
            unread_count=5,
            unread_mark=True,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(id=300, date=now, out=False, raw_text="marked", media=None),
        ),
    ]
    client.topics_by_chat[cid_false] = [
        SimpleNamespace(
            id=1, title="General", closed=False, pinned=False, unread_count=0, top_message=90, date=now
        ),
        SimpleNamespace(
            id=10, title="Labs", closed=False, pinned=False, unread_count=0, top_message=100, date=now
        ),
    ]
    client.topics_by_chat[cid_real] = [
        SimpleNamespace(
            id=1,
            title="General",
            closed=False,
            pinned=False,
            unread_count=2,
            unread_mentions_count=1,
            top_message=195,
            date=now,
        ),
        SimpleNamespace(
            id=20,
            title="Tasks",
            closed=False,
            pinned=False,
            unread_count=1,
            unread_mentions_count=0,
            top_message=200,
            date=now,
        ),
    ]
    client.topics_by_chat[cid_marked] = [
        SimpleNamespace(
            id=1, title="General", closed=False, pinned=False, unread_count=0, top_message=300, date=now
        ),
    ]
    client.folders = [
        types.DialogFilter(
            id=5,
            title=types.TextWithEntities(text="UnreadGroups", entities=[]),
            pinned_peers=[],
            include_peers=[],
            exclude_peers=[],
            groups=True,
            exclude_read=True,
        )
    ]

    res = await call_json(srv, "tg_chats", {"unread_only": True})
    assert res["ok"] is True
    by_id = {c["id"]: c for c in res["data"]["chats"]}
    assert cid_false not in by_id  # False-unread forum hidden!
    assert cid_real in by_id
    assert by_id[cid_real]["unread_count"] == 3
    assert by_id[cid_real]["raw_dialog_unread_count"] == 20
    assert cid_marked in by_id
    assert by_id[cid_marked]["unread_count"] == 0
    assert by_id[cid_marked]["raw_dialog_unread_count"] == 5
    assert by_id[cid_marked]["unread_mark"] is True

    # Cached topics now exist in SQLite; calling again should NOT make new GetForumTopicsRequest calls!
    topic_reqs_before = sum(
        1 for c in client.calls if c[0] == "tl" and isinstance(c[1], functions.messages.GetForumTopicsRequest)
    )
    assert topic_reqs_before == 3

    res_folder = await call_json(srv, "tg_chats", {"folder": "UnreadGroups"})
    assert res_folder["ok"] is True
    assert {c["id"] for c in res_folder["data"]["chats"]} == {cid_real, cid_marked}
    topic_reqs_after = sum(
        1 for c in client.calls if c[0] == "tl" and isinstance(c[1], functions.messages.GetForumTopicsRequest)
    )
    assert topic_reqs_after == topic_reqs_before  # served from fresh 180s topic cache!
    ctx.mirror.close()


async def test_tg_chats_global_mute_defaults_and_unread_mark(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    refresh_calls = 0
    defaults_store: dict[str, dict[str, Any]] = {}

    def get_defaults(label: str) -> dict[str, dict[str, Any]]:
        return dict(defaults_store)

    async def refresh_defaults(label: str) -> dict[str, dict[str, Any]]:
        nonlocal refresh_calls
        refresh_calls += 1
        defaults_store.update(
            {
                "chats": {"silent": True, "mute_until": None},
                "users": {"silent": False, "mute_until": None},
                "broadcasts": {"silent": True, "mute_until": None},
            }
        )
        return dict(defaults_store)

    ctx.pool.get_notify_defaults = get_defaults  # type: ignore[attr-defined]
    ctx.pool.refresh_notify_defaults = refresh_defaults  # type: ignore[attr-defined]

    grp_inherited_mute = types.Channel(
        id=401, title="Inherited Muted", photo=types.ChatPhotoEmpty(), date=now, megagroup=True
    )
    grp_override_unmuted = types.Channel(
        id=402, title="Explicit Unmuted", photo=types.ChatPhotoEmpty(), date=now, megagroup=True
    )
    usr_unread_mark = types.User(id=403, first_name="MarkedDM")

    cid1 = entity_id(grp_inherited_mute)
    cid2 = entity_id(grp_override_unmuted)
    assert cid1 is not None and cid2 is not None

    client.dialogs = [
        SimpleNamespace(
            id=cid1,
            entity=grp_inherited_mute,
            unread_count=3,
            archived=False,
            dialog=SimpleNamespace(notify_settings=types.PeerNotifySettings(), unread_mark=False),
            message=SimpleNamespace(id=1, date=now, out=False, raw_text="a", media=None),
        ),
        SimpleNamespace(
            id=cid2,
            entity=grp_override_unmuted,
            unread_count=2,
            archived=False,
            dialog=SimpleNamespace(notify_settings=types.PeerNotifySettings(silent=False), unread_mark=False),
            message=SimpleNamespace(id=2, date=now, out=False, raw_text="b", media=None),
        ),
        SimpleNamespace(
            id=403,
            entity=usr_unread_mark,
            unread_count=0,
            archived=False,
            dialog=SimpleNamespace(notify_settings=types.PeerNotifySettings(), unread_mark=True),
            message=SimpleNamespace(id=3, date=now, out=False, raw_text="c", media=None),
        ),
    ]

    res = await call_json(srv, "tg_chats", {"unread_only": True, "unmuted_only": True})
    assert res["ok"] is True
    assert refresh_calls == 1
    # Group 401 muted via global "chats" default -> excluded!
    # Group 402 explicitly unmuted -> kept!
    # User 403 has unread_count=0 but unread_mark=True -> kept!
    assert [c["id"] for c in res["data"]["chats"]] == [cid2, 403]

    # Second call uses populated get_notify_defaults without calling refresh_notify_defaults again
    await call_json(srv, "tg_chats", {"unmuted_only": True})
    assert refresh_calls == 1
    ctx.mirror.close()


async def test_tg_chats_single_chat_peer_dialogs_and_rich_topics(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    ctx.pool.get_notify_defaults = lambda lbl: {"chats": {"silent": True, "mute_until": None}}  # type: ignore[attr-defined]

    forum = types.Channel(
        id=950,
        title="Ops Forum",
        photo=types.ChatPhotoEmpty(),
        date=now - timedelta(days=10),
        username="ops_forum",
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    client.entities[cid] = forum
    client.entities["ops_forum"] = forum

    tl_dlg = types.Dialog(
        peer=types.PeerChannel(channel_id=950),
        top_message=505,
        read_inbox_max_id=490,
        read_outbox_max_id=500,
        unread_count=12,
        unread_mentions_count=2,
        unread_reactions_count=1,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(silent=False),  # explicitly unmuted vs global mute
        pinned=True,
        unread_mark=True,
        folder_id=0,
    )
    client.peer_dialogs[cid] = tl_dlg
    alice = types.User(id=77, first_name="Alice", username="alice")
    top_topic_msg = SimpleNamespace(
        id=505,
        peer_id=types.PeerChannel(channel_id=950),
        from_id=types.PeerUser(user_id=77),
        date=now,
        raw_text="Deploy succeeded!",
        out=False,
        media=None,
    )
    client.peer_dialog_messages = [top_topic_msg]
    client.topics_by_chat[cid] = [
        types.ForumTopic(
            id=1,
            date=now - timedelta(days=10),
            peer=types.PeerChannel(channel_id=950),
            title="General",
            icon_color=0,
            top_message=505,
            read_inbox_max_id=500,
            read_outbox_max_id=500,
            unread_count=1,
            unread_mentions_count=1,
            unread_reactions_count=0,
            unread_poll_votes_count=0,
            from_id=types.PeerUser(user_id=77),
            notify_settings=types.PeerNotifySettings(),  # inherits parent dialog unmuted -> False!
            hidden=False,
        ),
        types.ForumTopic(
            id=2,
            date=now - timedelta(days=5),
            peer=types.PeerChannel(channel_id=950),
            title="Muted Topic",
            icon_color=0,
            top_message=400,
            read_inbox_max_id=400,
            read_outbox_max_id=400,
            unread_count=0,
            unread_mentions_count=0,
            unread_reactions_count=0,
            unread_poll_votes_count=0,
            from_id=types.PeerUser(user_id=77),
            notify_settings=types.PeerNotifySettings(silent=True),
            hidden=True,
        ),
    ]
    client.topic_messages_by_chat[cid] = [top_topic_msg]
    client.topic_users_by_chat[cid] = [alice]

    res = await call_json(
        srv, "tg_chats", {"chat": "@ops_forum", "include": ["topics"], "include_last_message": True}
    )
    assert res["ok"] is True
    d = res["data"]
    assert d["is_muted"] is False
    assert d["is_archived"] is False
    assert d["unread_mark"] is True
    assert d["read_inbox_max_id"] == 490
    assert d["read_outbox_max_id"] == 500
    assert d["raw_dialog_unread_count"] == 12
    assert d["unread_count"] == 1  # reconciled from topics (1 + 0)!
    assert d["unread_mentions_count"] == 1
    assert d["last_message"]["text"] == "Deploy succeeded!"

    t0, t1 = d["topics"]
    assert t0["id"] == 1
    assert t0["last_activity"] == "2026-12-14T15:00:00Z"
    assert t0["last_message"]["sender"] == "Alice"
    assert t0["last_message"]["text"] == "Deploy succeeded!"
    assert t0["is_muted"] is False
    assert t0["is_hidden"] is False
    assert t0["read_inbox_max_id"] == 500
    assert t1["is_muted"] is True
    assert t1["is_hidden"] is True

    # Without include=["topics"], cached topics still reconcile single-chat unread_count + raw_dialog_unread_count!
    res2 = await call_json(srv, "tg_chats", {"chat": "@ops_forum"})
    assert res2["ok"] is True
    assert res2["data"]["unread_count"] == 1
    assert res2["data"]["raw_dialog_unread_count"] == 12
    assert res2["data"]["read_inbox_max_id"] == 490
    ctx.mirror.close()


async def test_tg_chats_folder_completeness_input_peer_self_and_cursor_pagination(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    # 5 recent dialogs for cursor pagination
    for i in range(1, 6):
        u = types.User(id=i, first_name=f"User{i}")
        client.entities[i] = u
        client.dialogs.append(
            SimpleNamespace(
                id=i,
                entity=u,
                unread_count=0,
                archived=False,
                is_muted=False,
                message=SimpleNamespace(
                    id=100 - i,
                    date=now - timedelta(minutes=i),
                    out=False,
                    raw_text=f"m{i}",
                    media=None,
                ),
            )
        )

    # Old pinned folder peer (id=777) NOT in iter_dialogs, plus Saved Messages (InputPeerSelf -> me.id=999)
    old_vip = types.User(id=777, first_name="OldVIP", username="old_vip")
    client.entities[777] = old_vip
    client.entities[client.me.id] = client.me
    client.peer_dialogs[777] = types.Dialog(
        peer=types.PeerUser(user_id=777),
        top_message=55,
        read_inbox_max_id=50,
        read_outbox_max_id=50,
        unread_count=2,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(),
    )
    client.peer_dialogs[client.me.id] = types.Dialog(
        peer=types.PeerUser(user_id=client.me.id),
        top_message=88,
        read_inbox_max_id=88,
        read_outbox_max_id=88,
        unread_count=0,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(),
    )
    client.folders = [
        types.DialogFilter(
            id=9,
            title=types.TextWithEntities(text="PinBox", entities=[]),
            pinned_peers=[types.InputPeerUser(user_id=777, access_hash=0)],
            include_peers=[types.InputPeerSelf()],
            exclude_peers=[],
        )
    ]

    # 1. Folder resolves InputPeerSelf and fetches missing pinned/included peers via GetPeerDialogsRequest!
    fres = await call_json(srv, "tg_chats", {"folder": "PinBox", "include": ["folders"], "limit": 10})
    assert fres["ok"] is True
    assert client.me.id in fres["data"]["folders"][0]["include_peer_ids"]
    assert {c["id"] for c in fres["data"]["chats"]} == {777, client.me.id}

    # 2. Cursor pagination across 5 dialogs (page size 2 -> [1,2], [3,4], [5])
    p1 = await call_json(srv, "tg_chats", {"limit": 2})
    assert p1["ok"] is True
    assert [c["id"] for c in p1["data"]["chats"]] == [1, 2]
    assert p1["meta"]["truncated"] is True
    c1 = p1["meta"]["next_cursor"]
    assert c1

    p2 = await call_json(srv, "tg_chats", {"limit": 2, "cursor": c1})
    assert p2["ok"] is True
    assert [c["id"] for c in p2["data"]["chats"]] == [3, 4]
    assert p2["meta"]["truncated"] is True
    c2 = p2["meta"]["next_cursor"]
    assert c2

    p3 = await call_json(srv, "tg_chats", {"limit": 2, "cursor": c2})
    assert p3["ok"] is True
    assert [c["id"] for c in p3["data"]["chats"]] == [5]
    assert p3["meta"]["truncated"] is False
    assert "next_cursor" not in p3["meta"]

    # Malformed cursor rejected cleanly
    bad_cur = await call_json(srv, "tg_chats", {"cursor": "!!!not-base64!!!"})
    assert bad_cur["ok"] is False
    assert bad_cur["error"]["code"] == "INVALID_CURSOR"
    ctx.mirror.close()


async def test_account_all_fanout_for_chats_search_and_aliases(tmp_path: Path) -> None:
    srv, ctx, client_p = make_env(tmp_path)
    client_a = FakeTelegramClient()
    client_a.me = types.User(id=1000, first_name="Agency", username="agency_acc")
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    u_p1 = types.User(id=10, first_name="PersonalOld", username="p_old")
    u_p2 = types.User(id=11, first_name="PersonalNewest", username="p_new")
    u_a1 = types.User(id=20, first_name="AgencyMid", username="a_mid")

    client_p.dialogs = [
        SimpleNamespace(
            id=11,
            entity=u_p2,
            unread_count=1,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(id=110, date=now, out=False, raw_text="invoice newest", media=None),
        ),
        SimpleNamespace(
            id=10,
            entity=u_p1,
            unread_count=0,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(
                id=100, date=now - timedelta(hours=2), out=False, raw_text="old", media=None
            ),
        ),
    ]
    client_a.dialogs = [
        SimpleNamespace(
            id=20,
            entity=u_a1,
            unread_count=2,
            archived=False,
            is_muted=False,
            message=SimpleNamespace(
                id=200, date=now - timedelta(hours=1), out=False, raw_text="invoice mid", media=None
            ),
        ),
    ]
    client_p.messages_by_chat[11] = [
        SimpleNamespace(id=110, chat_id=11, chat=u_p2, date=now, raw_text="invoice personal", out=False)
    ]
    client_a.messages_by_chat[20] = [
        SimpleNamespace(
            id=200, chat_id=20, chat=u_a1, date=now - timedelta(hours=1), raw_text="invoice agency", out=False
        )
    ]

    rt_p = SimpleNamespace(label="personal", client=client_p, user_id=999, ready=True)
    rt_a = SimpleNamespace(label="agency", client=client_a, user_id=1000, ready=True)
    ctx.pool.iter_ready_runtimes = lambda: [rt_p, rt_a]  # type: ignore[attr-defined]

    # 1. tg_chats(account="all") fans out, tags account, sorts by last_msg_at desc, applies limit
    r_chats = await call_json(srv, "tg_chats", {"account": "all", "limit": 2})
    assert r_chats["ok"] is True
    assert r_chats["meta"]["account"] == "all"
    assert r_chats["meta"]["truncated"] is True
    assert [(c["account"], c["id"]) for c in r_chats["data"]["chats"]] == [
        ("personal", 11),
        ("agency", 20),
    ]

    # Reject account="all" for single-chat inspect and cursor
    r_bad_single = await call_json(srv, "tg_chats", {"account": "all", "chat": 11})
    assert r_bad_single["ok"] is False and r_bad_single["error"]["code"] == "INVALID_ARGUMENT"
    r_bad_cur = await call_json(srv, "tg_chats", {"account": "all", "cursor": "e30"})
    assert r_bad_cur["ok"] is False and r_bad_cur["error"]["code"] == "INVALID_ARGUMENT"

    # 2. tg_search(scope="my_chats", account="all") fans out, tags account, adds chat_type & chat_username
    r_search = await call_json(srv, "tg_search", {"query": "invoice", "scope": "my_chats", "account": "all"})
    assert r_search["ok"] is True
    assert r_search["meta"]["account"] == "all"
    hits = r_search["data"]["results"]
    assert [(h["account"], h["chat_id"]) for h in hits] == [("personal", 11), ("agency", 20)]
    assert hits[0]["chat_type"] == "user"
    assert hits[0]["chat_username"] == "p_new"
    assert hits[1]["chat_username"] == "a_mid"

    # Reject account="all" on public_posts
    r_bad_scope = await call_json(
        srv, "tg_search", {"query": "invoice", "scope": "public_posts", "account": "all"}
    )
    assert r_bad_scope["ok"] is False and r_bad_scope["error"]["code"] == "INVALID_ARGUMENT"

    # 3. tg_people(action="aliases", account="all") returns aliases across accounts
    ctx.mirror.set_alias("personal", 10, "mom", username="p_old")
    ctx.mirror.set_alias("agency", 20, "client_ceo", username="a_mid")
    r_al = await call_json(srv, "tg_people", {"action": "aliases", "account": "all"})
    assert r_al["ok"] is True
    assert r_al["meta"]["account"] == "all"
    assert {(a["account"], a["alias"]) for a in r_al["data"]["aliases"]} == {
        ("personal", "mom"),
        ("agency", "client_ceo"),
    }
    ctx.mirror.close()


async def test_tg_messages_general_topic_around_id_after_id_from_user_mirror_transcripts_and_caps(
    tmp_path: Path,
) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

    forum = types.Channel(
        id=880,
        title="Eng Forum",
        photo=types.ChatPhotoEmpty(),
        date=now - timedelta(days=30),
        username="eng_forum",
        megagroup=True,
        forum=True,
    )
    cid = entity_id(forum)
    assert cid is not None
    alice = types.User(id=101, first_name="Alice", username="alice")
    bob = types.User(id=202, first_name="Bob", username="bob")
    client.entities[cid] = forum
    client.entities[101] = alice
    client.entities["alice"] = alice
    client.entities[202] = bob
    client.entities["bob"] = bob

    voice_media = types.MessageMediaDocument(
        document=types.Document(
            id=55,
            access_hash=0,
            file_reference=b"",
            date=now,
            mime_type="audio/ogg",
            size=512,
            dc_id=2,
            attributes=[types.DocumentAttributeAudio(duration=5.0, voice=True)],
        )
    )
    photo_media = types.MessageMediaPhoto()

    # Interleaved General (topic 1) and Topic 10 messages
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=11,
            chat_id=cid,
            date=now + timedelta(minutes=1),
            sender=alice,
            sender_id=101,
            out=False,
            raw_text="gen 11",
            reply_to=None,
            media=None,
        ),
        SimpleNamespace(
            id=12,
            chat_id=cid,
            date=now + timedelta(minutes=2),
            sender=bob,
            sender_id=202,
            out=False,
            raw_text="t10 msg 12",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10),
            media=None,
        ),
        SimpleNamespace(
            id=13,
            chat_id=cid,
            date=now + timedelta(minutes=3),
            sender=bob,
            sender_id=202,
            out=False,
            raw_text="gen reply 13",
            reply_to=types.MessageReplyHeader(forum_topic=False, reply_to_msg_id=11),
            media=photo_media,
        ),
        SimpleNamespace(
            id=14,
            chat_id=cid,
            date=now + timedelta(minutes=4),
            sender=alice,
            sender_id=101,
            out=False,
            raw_text="t10 target 14",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10),
            media=None,
        ),
        SimpleNamespace(
            id=15,
            chat_id=cid,
            date=now + timedelta(minutes=5),
            sender=alice,
            sender_id=101,
            out=False,
            raw_text="",
            reply_to=None,
            media=voice_media,
        ),
        SimpleNamespace(
            id=16,
            chat_id=cid,
            date=now + timedelta(minutes=6),
            sender=bob,
            sender_id=202,
            out=False,
            raw_text="t10 after 16",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_top_id=10, reply_to_msg_id=14),
            media=None,
        ),
        SimpleNamespace(
            id=17,
            chat_id=cid,
            date=now + timedelta(minutes=7),
            sender=alice,
            sender_id=101,
            out=False,
            raw_text="gen 17",
            reply_to=None,
            media=None,
        ),
    ]
    client.scheduled_by_chat[cid] = [
        SimpleNamespace(
            id=999,
            chat_id=cid,
            date=now + timedelta(days=1),
            sender=alice,
            sender_id=101,
            out=True,
            raw_text="future sched",
            reply_to=None,
            media=None,
        )
    ]

    # Pre-cache voice transcript in SQLite mirror for msg 15
    ctx.mirror.save_transcript("main", cid, 15, "whisper-1", "Meet at 3pm in room B")

    # 1. General topic (topic_id=1): NEVER passes reply_to=1; keeps search/filter & client-side filters to topic 1!
    r_gen = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 1, "limit": 10})
    assert r_gen["ok"] is True
    assert [m["id"] for m in r_gen["data"]["messages"]] == [17, 15, 13, 11]
    assert all(m["topic_id"] == 1 for m in r_gen["data"]["messages"])
    # Check voice transcript attached zero-cost!
    m15 = next(m for m in r_gen["data"]["messages"] if m["id"] == 15)
    assert m15["transcript"] == "Meet at 3pm in room B"
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_messages"]
    assert iter_calls[-1]["reply_to"] is None

    # General topic + kind="photos" does NOT call SearchRequest(top_msg_id=1), keeps filter=Photos & filters topic 1!
    r_gen_photos = await call_json(srv, "tg_messages", {"chat": cid, "topic_id": 1, "kind": "photos"})
    assert r_gen_photos["ok"] is True
    assert [m["id"] for m in r_gen_photos["data"]["messages"]] == [13]
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_messages"]
    assert iter_calls[-1]["reply_to"] is None
    assert iter_calls[-1]["filter"] is types.InputMessagesFilterPhotos

    # 2. around_id in forum WITHOUT explicit topic_id -> derives effective_topic from target msg!
    # Target 14 is in topic 10 -> context ONLY includes topic 10 msgs [12, 14, 16] (not General 13, 15)!
    r_around_t10 = await call_json(srv, "tg_messages", {"chat": cid, "around_id": 14, "context_size": 1})
    assert r_around_t10["ok"] is True
    assert [m["id"] for m in r_around_t10["data"]["messages"]] == [12, 14, 16]
    assert r_around_t10["meta"]["order"] == "asc"

    # Target 13 is in General topic 1 -> context ONLY includes General msgs [11, 13, 15] without passing reply_to=1!
    r_around_gen = await call_json(srv, "tg_messages", {"chat": cid, "around_id": 13, "context_size": 1})
    assert r_around_gen["ok"] is True
    assert [m["id"] for m in r_around_gen["data"]["messages"]] == [11, 13, 15]
    assert r_around_gen["meta"]["order"] == "asc"

    # 3. Forward after_id pagination defaults to ascending order!
    r_asc = await call_json(srv, "tg_messages", {"chat": cid, "after_id": 11, "limit": 3})
    assert r_asc["ok"] is True
    assert [m["id"] for m in r_asc["data"]["messages"]] == [12, 13, 14]
    assert r_asc["meta"]["order"] == "asc"
    assert r_asc["meta"]["truncated"] is True

    # Explicit reverse=False overrides default ascending order
    r_desc = await call_json(srv, "tg_messages", {"chat": cid, "after_id": 11, "limit": 3, "reverse": False})
    assert r_desc["ok"] is True
    assert [m["id"] for m in r_desc["data"]["messages"]] == [17, 16, 15]
    assert r_desc["meta"]["order"] == "desc"

    # 4. from_user filtering
    r_from = await call_json(srv, "tg_messages", {"chat": cid, "from_user": "@alice", "limit": 10})
    assert r_from["ok"] is True
    assert [m["id"] for m in r_from["data"]["messages"]] == [17, 15, 14, 11]

    # 5. Honest read_by_capped_at & stats_capped_at when > 5 messages returned
    client.read_participants = [SimpleNamespace(user_id=101, date=now)]
    client.msg_stats_response = SimpleNamespace(views_graph=None, reactions_by_emotion_graph=None)
    r_caps = await call_json(srv, "tg_messages", {"chat": cid, "limit": 10, "include": ["read_by", "stats"]})
    assert r_caps["ok"] is True
    assert len(r_caps["data"]["messages"]) == 7
    assert r_caps["meta"]["read_by_capped_at"] == 5
    assert r_caps["meta"]["stats_capped_at"] == 5
    assert "read_by" in r_caps["data"]["messages"][4]
    assert "read_by" not in r_caps["data"]["messages"][5]

    # 6. Mirror sync: chat entity row exists (no orphans!), coverage updated, and scheduled NOT synced!
    await call_json(srv, "tg_messages", {"chat": cid, "kind": "scheduled"})
    chat_meta = ctx.mirror.get_chat_sync_meta("main", cid)
    assert chat_meta is not None
    assert chat_meta["synced_messages_count"] == 7
    assert chat_meta["oldest_synced_msg_id"] == 11
    # Verify scheduled message 999 was NOT written to mirror
    from tg_mcp.sql_guard import execute_readonly_sql

    sched_check = execute_readonly_sql(
        ctx.config.mirror.db_path, "SELECT msg_id FROM messages WHERE msg_id = 999"
    )
    assert sched_check["rows"] == []
    ctx.mirror.close()


async def test_search_normalization_peer_channel_sender_contacts_upsert_resolve_and_wait_username_policy(
    tmp_path: Path,
) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    pub_ch = types.Channel(
        id=910, title="AI Channel", photo=types.ChatPhotoEmpty(), date=now, username="ai_ch", broadcast=True
    )
    pub_user = types.User(id=305, first_name="Alex", last_name="Bot", username="alex_bot", bot=True)
    client.public_chat_results = ([pub_ch], [pub_user])

    # 1. public_chats normalizes both chats and users with id, type, title, name, username, bot, is_bot
    r_pub = await call_json(srv, "tg_search", {"query": "ai", "scope": "public_chats"})
    assert r_pub["ok"] is True
    assert len(r_pub["data"]["results"]) == 2
    for item in r_pub["data"]["results"]:
        for key in ("id", "type", "title", "name", "username", "bot", "is_bot"):
            assert key in item
    assert r_pub["data"]["results"][0]["name"] == "AI Channel"
    assert r_pub["data"]["results"][1]["title"] == "Alex Bot"
    assert r_pub["data"]["results"][1]["is_bot"] is True

    # 2. public_posts resolves PeerChannel senders
    client.public_posts_response = SimpleNamespace(
        messages=[
            SimpleNamespace(
                id=50,
                peer_id=types.PeerChannel(channel_id=910),
                from_id=types.PeerChannel(channel_id=910),
                date=now,
                raw_text="Channel authored post",
                out=False,
            )
        ],
        chats=[pub_ch],
        users=[],
        next_rate=None,
    )
    r_posts = await call_json(srv, "tg_search", {"query": "post", "scope": "public_posts"})
    assert r_posts["ok"] is True
    assert r_posts["data"]["scope"] == "public_posts"
    assert r_posts["data"]["results"][0]["sender"] == "AI Channel"

    # 3. tg_people(action="contacts") upserts contacts into mirror without losing existing alias
    alice = types.User(id=101, first_name="Alice", last_name="Smith", username="alice_s", phone="79001112233")
    ctx.mirror.set_alias("main", 101, "lead_dev", username="alice_s")
    client.contacts = [alice]
    r_ct = await call_json(srv, "tg_people", {"action": "contacts"})
    assert r_ct["ok"] is True
    assert ctx.mirror.stats()["contacts"] == 1
    assert ctx.mirror.get_alias("main", 101) == "lead_dev"

    # 4. tg_people(action="resolve") includes both name & title for users AND chats
    client.entities["alice_s"] = alice
    client.entities["ai_ch"] = pub_ch
    r_u = await call_json(srv, "tg_people", {"action": "resolve", "query": "@alice_s"})
    assert r_u["ok"] is True
    assert r_u["data"]["name"] == "Alice Smith"
    assert r_u["data"]["title"] == "Alice Smith"
    r_c = await call_json(srv, "tg_people", {"action": "resolve", "query": "@ai_ch"})
    assert r_c["ok"] is True
    assert r_c["data"]["title"] == "AI Channel"
    assert r_c["data"]["name"] == "AI Channel"
    ctx.mirror.close()

    # 5. tg_wait with username allowlist (@allowed_ch) called by numeric chat ID resolves username & allows!
    allowed_ch = types.Channel(
        id=555,
        title="Allowed Ch",
        photo=types.ChatPhotoEmpty(),
        date=now,
        username="allowed_ch",
        megagroup=True,
    )
    allowed_cid = entity_id(allowed_ch)
    assert allowed_cid is not None
    srv_w, ctx_w, client_w = make_env(tmp_path / "wait_policy", allowed_chats=("@allowed_ch",))
    client_w.entities[allowed_cid] = allowed_ch
    client_w.entities["allowed_ch"] = allowed_ch
    await ctx_w.bus.publish(
        account="main",
        kind="new",
        chat_id=allowed_cid,
        chat_type="supergroup",
        chat_title="Allowed Ch",
        chat_username="allowed_ch",
        msg_id=1,
        date_utc="2026-12-14T12:00:00Z",
        text="hello",
    )
    r_wait = await call_json(srv_w, "tg_wait", {"chat": allowed_cid, "after_seq": 0, "timeout": 0.5})
    assert r_wait["ok"] is True
    assert len(r_wait["data"]["events"]) == 1
    assert r_wait["data"]["events"][0]["msg_id"] == 1

    # Numeric ID of a NON-allowlisted chat is still denied
    other_ch = types.Channel(
        id=556, title="Other Ch", photo=types.ChatPhotoEmpty(), date=now, username="other_ch", megagroup=True
    )
    other_cid = entity_id(other_ch)
    assert other_cid is not None
    client_w.entities[other_cid] = other_ch
    r_wait_deny = await call_json(srv_w, "tg_wait", {"chat": other_cid, "after_seq": 0, "timeout": 0.5})
    assert r_wait_deny["ok"] is False
    assert r_wait_deny["error"]["code"] == "CHAT_ACCESS_DENIED"
    ctx_w.mirror.close()


def test_dynamic_server_instructions_and_no_boosters(tmp_path: Path) -> None:
    import re

    exposed, allow_dl, allow_send = parse_exposed_tools("all")
    cfg = AppConfig(
        accounts=(
            AccountConfig(label="personal", api_id=1, api_hash="a"),
            AccountConfig(label="agency", api_id=2, api_hash="b"),
            AccountConfig(label="work", api_id=3, api_hash="c"),
        ),
        default_account="personal",
        security=SecurityConfig(
            exposed_tools=exposed,
            allow_media_download=allow_dl,
            allow_file_send=allow_send,
            allowed_chat_rules=(),
            allowed_roots=(tmp_path,),
            server_roots_only=True,
            download_subdir="",
            audit_log_path=tmp_path / "audit.jsonl",
        ),
        transcribe=TranscribeConfig(),
        mirror=MirrorConfig(db_path=tmp_path / "m.sqlite3"),
        http=HttpConfig(),
    )
    inst = build_server_instructions(cfg)
    assert "Accounts: personal (default), agency, work." in inst
    assert 'account="all"' in inst
    assert "history_complete" in inst
    assert "synced_messages_count" in inst
    assert "drafts.topic_id=0" in inst
    assert "pragma_table_info('table')" in inst
    assert "sqlite_master" in inst
    assert len(inst.strip().splitlines()) <= 18
    assert not re.search(r"\b(IMPORTANT|CRITICAL|NEVER|MUST)\b", inst)
