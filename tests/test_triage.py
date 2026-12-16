import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from telethon import errors
from telethon.tl import functions as fn
from telethon.tl import types as t

from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_message_actions import FORUM, forum_msg
from tests.test_mirror_metadata import rows
from tests.test_tools import call_json, make_env
from tg_mcp.floodgate import FloodGate, RateLimitSpec
from tg_mcp.models import CallTimer, TgMcpError
from tg_mcp.security import ChatAccessPolicy
from tg_mcp.tools.triage import tg_triage_impl

NOW = datetime.now(UTC)


@pytest.fixture
def env(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    client.entities[10] = t.User(10, first_name="Alice", access_hash=1)
    client.entities[20] = t.User(20, first_name="Bob", access_hash=2)
    client.entities[FORUM] = t.Channel(
        888, "Forum", t.ChatPhotoEmpty(), NOW, access_hash=1, forum=True, megagroup=True
    )
    client.messages_by_chat[10] = [t.Message(3, t.PeerUser(10), NOW, message="test")]
    client.messages_by_chat[FORUM] = [forum_msg(15, 7), forum_msg(7, 8)]
    ctx.mirror.upsert_chats(
        "main",
        [
            {"chat_id": 10, "last_msg_id": 3, "unread_count": 1, "unread_mentions_count": 1},
            {"chat_id": FORUM, "is_forum": True, "last_msg_id": 15, "unread_count": 9},
        ],
    )
    ctx.mirror.upsert_topics(
        "main",
        [
            {
                "topic_id": tid,
                "title": "Title",
                "unread_count": n,
                "unread_mentions_count": 1,
                "unread_reactions_count": 2,
                "top_message_id": 15,
            }
            for tid, n in [(7, 5), (1, 4)]
        ],
        chat_id=FORUM,
        complete=True,
    )
    requests = []
    filters = {
        2: t.DialogFilter(
            2, t.TextWithEntities("Team", []), [], [t.InputPeerUser(20, 2)], [], color=3, emoticon="🌞"
        )
    }

    async def hook(req, default):
        assert bytes(req)
        requests.append(req)
        if isinstance(req, fn.messages.GetPeerDialogsRequest):
            channel = isinstance(req.peers[0].peer, t.InputPeerChannel)
            return NS(
                dialogs=[
                    NS(
                        peer=t.PeerChannel(888) if channel else t.PeerUser(10),
                        top_message=15 if channel else 3,
                    )
                ]
            )
        if isinstance(req, fn.messages.GetForumTopicsByIDRequest):
            return NS(
                topics=[
                    t.ForumTopic(
                        req.topics[0],
                        NOW,
                        t.PeerChannel(888),
                        "Test",
                        0,
                        15,
                        0,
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
        if isinstance(req, fn.messages.CreateForumTopicRequest):
            return NS(updates=[t.UpdateMessageID(99, req.random_id)])
        if isinstance(req, fn.messages.GetDialogFiltersRequest):
            await asyncio.sleep(0)
            return NS(filters=[t.DialogFilterDefault(), *filters.values()])
        if isinstance(req, fn.messages.UpdateDialogFilterRequest):
            await asyncio.sleep(0)
            if req.filter is None:
                del filters[req.id]
            else:
                filters[req.id] = req.filter
        return True

    c = _install_hooked_client(ctx, hook)

    async def call(action, chat=10, **kw):
        return await call_json(srv, "triage", {"action": action, "chat": chat, **kw})

    def read(table, chat=10):
        return rows(ctx.config.mirror.db_path, f"SELECT * FROM {table} WHERE chat_id=?", (chat,))

    yield call, ctx, c, requests, filters, read
    ctx.mirror.close()


async def test_mark_read_snapshots_top_and_uses_the_right_method(env):
    call, ctx, c, reqs, _, read = env
    data = (await call("mark_read", what=["history", "mentions"]))["data"]
    assert data["max_id"] == 3 and data["completed"] == ["history", "mentions"]
    assert [type(r) for r in reqs] == [
        fn.messages.GetPeerDialogsRequest,
        fn.messages.ReadHistoryRequest,
        fn.messages.ReadMentionsRequest,
    ]
    chat = read("chats")[0]
    assert chat["read_inbox_max_id"] == 3 and chat["unread_mentions_count"] == 0
    assert (await call("mark_read", FORUM))["ok"]
    assert isinstance(reqs[-1], fn.channels.ReadHistoryRequest)
    assert reqs[-1].channel.channel_id == 888 and reqs[-1].max_id == 15
    assert all(t["unread_count"] == 0 for t in read("topics", FORUM))


@pytest.mark.parametrize("tid", [1, 7])
async def test_scope_read_never_clears_another_topic(env, tid):
    call, ctx, c, reqs, _, read = env
    ctx.policy = ChatAccessPolicy([f"{FORUM}:{tid}"])
    result = await call("mark_read", FORUM, topic_id=tid, what=["history", "mentions", "reactions"])
    assert result["ok"], result
    assert reqs[0].topics == [tid]
    assert isinstance(reqs[1], fn.messages.ReadDiscussionRequest) and reqs[1].msg_id == tid
    assert reqs[1].read_max_id == 15 and reqs[2].top_msg_id == reqs[3].top_msg_id == tid
    for topic in read("topics", FORUM):
        changed = topic["topic_id"] == tid
        assert (topic["unread_count"] == 0) == changed
        assert topic["unread_mentions_count"] == (0 if changed else 1)
        assert topic["unread_reactions_count"] == (0 if changed else 2)
    chat = read("chats", FORUM)[0]
    assert chat["unread_count"] == (4 if tid == 7 else 5)
    assert chat["unread_reactions_count"] == 2 and chat["unread_mentions_count"] == 1
    assert not (await call("mark_read", FORUM))["ok"]
    assert not (await call("mark_read", FORUM, topic_id=tid, max_id=7))["ok"]
    for action in (
        "unread_mark",
        "pin_dialog",
        "archive",
        "leave",
        "set_alias",
        "create_topic",
        "folder_add",
    ):
        assert not (await call(action, FORUM, topic_id=tid))["ok"]
    assert len(reqs) == 4


async def test_read_parts_are_paginated_and_errors_report_applied_parts(env):
    call, ctx, c, reqs, _, read = env

    async def fail(req, default):
        reqs.append(req)
        if isinstance(req, fn.messages.ReadReactionsRequest):
            raise errors.FloodWaitError(req, capture=7)
        return NS(offset=1 if len(reqs) == 1 else 0)

    c._tl_hook = fail
    for fields in ({"what": []}, {"what": ["history", "history"]}, {"what": ["mentions"], "max_id": 3}):
        assert (await call("mark_read", **fields))["error"]["code"] == "INVALID_ARGUMENT"
    assert not reqs
    result = await call("mark_read", what=["mentions", "reactions"])
    assert len(reqs) == 3
    assert result["error"]["detail"]["completed"] == ["mentions"]
    assert result["error"]["detail"]["pending"] == ["reactions"]
    assert read("chats")[0]["unread_mentions_count"] == 0 and read("chats")[0]["unread_count"] == 1
    assert json.loads(ctx.audit.path.read_text().splitlines()[-1])["ok"] is False


async def test_dialog_toggles_and_notifications_preserve_other_settings(env):
    call, ctx, c, reqs, _, read = env
    assert (await call("unread_mark"))["ok"] and reqs[-1].unread
    assert (await call("pin_dialog"))["ok"] and reqs[-1].pinned
    assert (await call("archive"))["ok"] and reqs[-1].folder_peers[0].folder_id == 1
    assert (await call("mute"))["ok"] and reqs[-1].settings.mute_until.timestamp() == 2**31 - 1
    assert reqs[-1].settings.show_previews is None
    chat = read("chats")[0]
    assert chat["is_muted"] == chat["unread_mark"] == chat["is_archived"] == chat["is_pinned"] == 1
    assert (await call("mute", enabled=False))["ok"] and reqs[-1].settings.mute_until.timestamp() == 0
    assert read("chats")[0]["is_muted"] == 0
    for until in ("invalid", "2024-01-01", "2100-01-01T12:00Z"):
        assert not (await call("mute", until=until))["ok"]
    assert len(reqs) == 5
    future = (NOW + timedelta(days=1)).isoformat()
    result = await call("mute", FORUM, topic_id=7, until=future)
    assert result["ok"] and reqs[-1].peer.top_msg_id == 7
    assert [r["topic_id"] for r in read("topics", FORUM) if r["is_muted"]] == [7]
    assert read("chats", FORUM)[0]["is_muted"] == 0


async def test_topic_changes_do_not_assume_whole_forum_authorization(env):
    call, ctx, c, reqs, _, read = env
    assert (await call("create_topic", FORUM, title="Пример"))["data"]["topic_id"] == 99
    assert not ctx.mirror.get_sync_state(f"topics:main:{FORUM}")
    ctx.policy = ChatAccessPolicy([f"{FORUM}:7"])
    assert not (await call("create_topic", FORUM, title="x"))["ok"]
    assert not (await call("rename_topic", FORUM, topic_id=1, title="x"))["ok"]
    assert (await call("rename_topic", FORUM, topic_id=7, title="Topic"))["ok"]
    assert (await call("close_topic", FORUM, topic_id=7))["ok"] and reqs[-1].closed is True
    assert (await call("close_topic", FORUM, topic_id=7, enabled=False))["ok"] and reqs[-1].closed is False
    assert (await call("pin_topic", FORUM, topic_id=7))["ok"]
    topic = next(t for t in read("topics", FORUM) if t["topic_id"] == 7)
    assert topic["title"] == "Topic" and not topic["is_closed"] and topic["is_pinned"]


async def test_folders_keep_settings_and_membership_and_protect_shared_lists(env):
    call, ctx, c, reqs, filters, read = env
    created = await call("create_folder", title="Задачи")
    assert created["data"]["folder_id"] == 3
    assert filters[3].include_peers[0].user_id == 10
    assert json.loads(read("chats")[0]["folder_ids_json"]) == [3]
    assert (await call("folder_add", folder_id=2))["ok"]
    assert [p.user_id for p in filters[2].include_peers] == [20, 10]
    assert filters[2].color == 3 and filters[2].emoticon == "🌞"
    assert (await call("folder_remove", folder_id=2))["ok"]
    assert [p.user_id for p in filters[2].include_peers] == [20]
    assert (await call("folder_remove", folder_id=3))["error"]["code"] == "FOLDER_EMPTY"
    assert (await call("rename_folder", None, folder_id=3, title="Other"))["ok"]
    assert filters[3].title.text == "Other"
    assert (await call("delete_folder", None, folder_id=3))["ok"] and 3 not in filters
    assert [r["folder_id"] for r in ctx.mirror.list_folders("main")] == [2]
    assert json.loads(read("chats")[0]["folder_ids_json"]) == []
    filters[4] = t.DialogFilterChatlist(4, t.TextWithEntities("Shared", []), [], [])
    assert (await call("folder_add", folder_id=4))["error"]["code"] == "UNSUPPORTED_FOLDER"
    assert not (await call("delete_folder", folder_id=2))["ok"]
    assert "Задачи" not in ctx.audit.path.read_text()


async def test_folder_changes_serialize_and_cannot_rewrite_foreign_peers(env):
    call, ctx, c, reqs, filters, _ = env
    result = await asyncio.gather(call("folder_add", 10, folder_id=2), call("folder_add", FORUM, folder_id=2))
    assert all(r["ok"] for r in result)
    assert len(filters[2].include_peers) == 3
    ctx.policy = ChatAccessPolicy(["10", f"{FORUM}:7"])
    for args in (
        {"action": "folder_add"},
        {"action": "delete_folder", "chat": None},
        {"action": "rename_folder", "chat": None, "title": "Bad"},
    ):
        assert not (await call(folder_id=2, **args))["ok"]
    filters[2].groups = True
    filters[2].include_peers = []
    assert not (await call("folder_remove", folder_id=2))["ok"]
    assert len([r for r in reqs if isinstance(r, fn.messages.UpdateDialogFilterRequest)]) == 2


async def test_alias_unicode_collision_resolution_and_write_gate(env):
    call, ctx, c, reqs, filters, _ = env
    for alias in ("self", "ME", "@someuser", "+123", "-123", "t.me/c/12", "a\nb", ""):
        assert not (await call("set_alias", alias=alias))["ok"]
    assert (await call("set_alias", alias="Друзья"))["ok"]
    assert ctx.mirror.resolve_alias("main", "ДРУЗЬЯ") == 10
    assert (await call("set_alias", 20, alias="друзья"))["error"]["code"] == "ALIAS_CONFLICT"
    assert ctx.mirror.resolve_alias("main", "друзья") == 10
    assert not reqs
    assert (await call("pin_dialog", "друзья"))["ok"] and reqs[-1].peer.peer.user_id == 10
    ctx.policy = ChatAccessPolicy(["20"])
    assert not (await call("clear_alias", "ДРУЗЬЯ"))["ok"]
    ctx.policy = ChatAccessPolicy(["10"])
    assert (await call("clear_alias", "друзья"))["ok"]
    assert ctx.mirror.resolve_alias("main", "Друзья") is None
    assert "Друзья" not in ctx.audit.path.read_text()
    ctx.floodgate = FloodGate({"write": RateLimitSpec(0, 60)})
    assert not (await call("set_alias", alias="other"))["ok"]
    assert ctx.mirror.resolve_alias("main", "other") is None


async def test_triage_requires_explicit_capability_even_for_local_aliases(tmp_path):
    srv, ctx, _ = make_env(tmp_path, exposed_spec="read-only")
    with pytest.raises(TgMcpError) as err:
        await tg_triage_impl(ctx, timer=CallTimer(1), action="set_alias", chat=10, alias="test")
    assert err.value.code == "TOOL_DISABLED"
    with pytest.raises(TgMcpError) as err_leave:
        await tg_triage_impl(ctx, timer=CallTimer(1), action="leave", chat=FORUM)
    assert err_leave.value.code == "TOOL_DISABLED"
    ctx.mirror.close()


async def test_leave_channel_supergroup_and_basic_group_updates_mirror_and_audit(env):
    call, ctx, c, reqs, _, read = env
    chan_id = -1000000000999
    group_id = -555
    c.entities[chan_id] = t.Channel(999, "News", t.ChatPhotoEmpty(), NOW, access_hash=77, broadcast=True)
    c.entities[group_id] = t.Chat(555, "Legacy", t.ChatPhotoEmpty(), 4, NOW, 1)
    ctx.mirror.upsert_chats(
        "main",
        [
            {
                "chat_id": chan_id,
                "chat_type": "channel",
                "title": "News",
                "in_dialogs": True,
                "is_pinned": True,
                "is_archived": True,
                "unread_mark": True,
            },
            {
                "chat_id": FORUM,
                "chat_type": "supergroup",
                "title": "Forum",
                "is_forum": True,
                "in_dialogs": True,
                "is_pinned": True,
            },
            {
                "chat_id": group_id,
                "chat_type": "group",
                "title": "Legacy",
                "in_dialogs": True,
                "is_archived": True,
            },
            {"chat_id": 10, "in_dialogs": True, "is_pinned": True},
        ],
    )
    assert ctx.mirror.get_sync_state(f"topics:main:{FORUM}") == "1"

    res_chan = await call("leave", chan_id)
    assert res_chan["ok"] and res_chan["data"] == {"action": "leave", "chat_id": chan_id, "left": True}
    assert isinstance(reqs[-1], fn.channels.LeaveChannelRequest)
    assert reqs[-1].channel == t.InputChannel(999, 77)
    chan_row = read("chats", chan_id)[0]
    assert chan_row["in_dialogs"] == 0
    assert chan_row["is_pinned"] == 0 and chan_row["is_archived"] == 0 and chan_row["unread_mark"] == 0

    res_forum = await call("leave", FORUM)
    assert res_forum["ok"] and res_forum["data"] == {"action": "leave", "chat_id": FORUM, "left": True}
    assert isinstance(reqs[-1], fn.channels.LeaveChannelRequest)
    assert reqs[-1].channel == t.InputChannel(888, 1)
    assert read("chats", FORUM)[0]["in_dialogs"] == 0
    assert ctx.mirror.get_sync_state(f"topics:main:{FORUM}") is None

    res_group = await call("leave", group_id)
    assert res_group["ok"] and res_group["data"] == {"action": "leave", "chat_id": group_id, "left": True}
    assert isinstance(reqs[-1], fn.messages.DeleteChatUserRequest)
    assert reqs[-1].chat_id == 555
    assert isinstance(reqs[-1].user_id, t.InputUserSelf)
    assert reqs[-1].revoke_history is None
    assert read("chats", group_id)[0]["in_dialogs"] == 0
    assert read("chats", 10)[0]["in_dialogs"] == 1 and read("chats", 10)[0]["is_pinned"] == 1

    audit_entries = [json.loads(line) for line in ctx.audit.path.read_text().splitlines()]
    leave_entries = [e for e in audit_entries if e["tool"] == "triage" and e["action"] == "leave"]
    assert [(e["chat_id"], e["ok"], e["detail"].get("chat_type")) for e in leave_entries] == [
        (chan_id, None, "channel"),
        (chan_id, True, "channel"),
        (FORUM, None, "supergroup"),
        (FORUM, True, "supergroup"),
        (group_id, None, "group"),
        (group_id, True, "group"),
    ]


async def test_leave_rejects_private_migrated_deactivated_and_invalid_args(env):
    call, ctx, c, reqs, _, _ = env
    c.entities[30] = t.User(30, first_name="Helper", bot=True, access_hash=3)
    c.entities[40] = t.User(40, first_name="Me", is_self=True, access_hash=4)
    c.entities[-556] = t.Chat(556, "Old", t.ChatPhotoEmpty(), 2, NOW, 1, deactivated=True)
    c.entities[-557] = t.Chat(
        557, "Migrated", t.ChatPhotoEmpty(), 2, NOW, 1, migrated_to=t.InputChannel(888, 1)
    )

    for target in (10, 30, 40, -556, -557, None):
        res = await call("leave", target)
        assert not res["ok"] and res["error"]["code"] == "INVALID_ARGUMENT"

    for extra in ({"topic_id": 7}, {"enabled": False}, {"title": "x"}, {"folder_id": 2}):
        res = await call("leave", FORUM, **extra)
        assert not res["ok"] and res["error"]["code"] == "INVALID_ARGUMENT"

    assert not reqs


async def test_leave_enforces_allowlist_rate_limit_audit_and_preserves_mirror_on_rpc_error(env):
    call, ctx, c, reqs, _, read = env
    chan_id = -1000000000999
    c.entities[chan_id] = t.Channel(999, "News", t.ChatPhotoEmpty(), NOW, access_hash=77, broadcast=True)
    ctx.mirror.upsert_chats(
        "main", [{"chat_id": chan_id, "in_dialogs": True}, {"chat_id": FORUM, "in_dialogs": True}]
    )

    ctx.policy = ChatAccessPolicy([str(chan_id)])
    denied = await call("leave", FORUM)
    assert not denied["ok"] and denied["error"]["code"] == "CHAT_ACCESS_DENIED"
    assert not reqs

    ctx.policy = ChatAccessPolicy([f"{FORUM}:7"])
    assert (await call("leave", FORUM))["error"]["code"] == "TOPIC_ACCESS_DENIED"
    assert (await call("leave", FORUM, topic_id=7))["error"]["code"] == "INVALID_ARGUMENT"
    assert not reqs

    ctx.policy = ChatAccessPolicy([])
    prev_hook = c._tl_hook

    async def fail_rpc(req, default):
        reqs.append(req)
        raise errors.ChannelPrivateError(req)

    c._tl_hook = fail_rpc
    rpc_err = await call("leave", chan_id)
    assert not rpc_err["ok"] and rpc_err["error"]["code"] == "PERMISSION_DENIED"
    assert read("chats", chan_id)[0]["in_dialogs"] == 1
    assert json.loads(ctx.audit.path.read_text().splitlines()[-1])["ok"] is False

    c._tl_hook = prev_hook
    reqs.clear()
    ctx.floodgate = FloodGate({"write": RateLimitSpec(1, 60)})
    await ctx.floodgate.acquire("main", "write")
    rl_err = await call("leave", chan_id)
    assert not rl_err["ok"] and rl_err["error"]["code"] == "RATE_LIMITED"
    assert not reqs

    ctx.floodgate = FloodGate()

    async def broken_audit(*args, **kwargs):
        raise TgMcpError("AUDIT_UNAVAILABLE", "Audit log cannot be written.")

    ctx.audit.record = broken_audit
    audit_err = await call("leave", chan_id)
    assert not audit_err["ok"] and audit_err["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert not reqs
