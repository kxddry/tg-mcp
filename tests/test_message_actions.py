import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from telethon import errors
from telethon.tl import functions as fn
from telethon.tl import types as t

from gramgrep.floodgate import FloodGate, RateLimitSpec
from gramgrep.models import CallTimer, GramgrepError
from gramgrep.security import ChatAccessPolicy
from gramgrep.tools.message_actions import tg_message_action_impl
from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_mirror_metadata import rows
from tests.test_tools import call_json, make_env

NOW = datetime.now(UTC)
FORUM = -1000000000888


def forum_msg(mid, tid):
    return t.Message(
        mid,
        t.PeerChannel(888),
        NOW,
        message="thread",
        reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=tid),
    )


@pytest.fixture
def env(tmp_path):
    srv, ctx, c = make_env(tmp_path)
    c.entities[10] = t.User(10, first_name="Sender", access_hash=1)
    c.entities[20] = t.User(20, first_name="Dest", access_hash=2)
    c.entities[FORUM] = t.Channel(
        888, "Forum", t.ChatPhotoEmpty(), NOW, access_hash=1, forum=True, megagroup=True
    )
    c.messages_by_chat[10] = [t.Message(i, t.PeerUser(10), NOW, message="old", out=True) for i in [3, 4]]
    c.messages_by_chat[FORUM] = [forum_msg(15, 7), forum_msg(7, 8)]
    requests = []

    async def hook(req, default):
        assert bytes(req)
        requests.append(req)
        if isinstance(req, fn.messages.GetBotCallbackAnswerRequest):
            return t.messages.BotCallbackAnswer(10, alert=True, message="done")
        if isinstance(req, fn.messages.ForwardMessagesRequest):
            return NS(updates=[t.UpdateMessageID(i + 100, r) for i, r in enumerate(req.random_id)])
        if isinstance(req, fn.messages.EditMessageRequest):
            update = t.UpdateEditMessage(
                t.Message(req.id, t.PeerUser(10), NOW, message=req.message, out=True), 2, 1
            )
            return NS(updates=[update])
        if isinstance(req, fn.messages.SendVoteRequest):
            result = t.PollResults(
                results=[t.PollAnswerVoters(o, chosen=True, voters=1) for o in req.options]
            )
            return NS(updates=[t.UpdateMessagePoll(88, result)])
        return True

    client = _install_hooked_client(ctx, hook)

    async def call(action, **args):
        return await call_json(srv, "message_action", {"chat": 10, "msg_id": 3, "action": action, **args})

    yield call, client, ctx, requests
    ctx.mirror.close()


def inline(*types):
    return t.ReplyInlineMarkup(
        [t.KeyboardInlineButtonRow([t.KeyboardInlineButton("Confirm", b) for b in types])]
    )


async def test_current_keyboard_is_authoritative_binary_callbacks_and_plain_reply(env):
    call, c, ctx, requests = env
    msg = c.messages_by_chat[10][0]
    msg.reply_markup = inline(t.InlineButtonTypeCallback(b"\xff\x01"))
    result = await call("click_button", callback_hex="ff01")
    assert result["data"]["message"] == "done" and result["data"]["alert"]
    assert requests[0].data == b"\xff\x01"
    assert not (await call("click_button", callback_data="arbitrary"))["ok"]
    msg.reply_markup = inline(t.InlineButtonTypeCallback(b"sensitive_data"))
    assert (await call("click_button", callback_data="sensitive_data"))["ok"]
    msg.reply_markup = t.ReplyKeyboardMarkup(
        [t.KeyboardButtonRow([t.KeyboardButton("**literal**", t.ButtonTypeDefault())])]
    )
    result = await call("click_button", button="**literal**")
    assert result["data"]["keyboard"] == "reply"
    assert isinstance(requests[-1], fn.messages.SendMessageRequest) and requests[-1].message == "**literal**"
    audit = ctx.audit.path.read_text()
    assert "sensitive_data" not in audit and "literal" not in audit and "ff01" not in audit


async def test_refuse_privileged_buttons_duplicate_labels_and_unlisted_payloads(env):
    call, c, ctx, requests = env
    msg = c.messages_by_chat[10][0]
    for markup in [
        inline(t.InlineButtonTypeCallback(b"ok", requires_password=True)),
        inline(t.InlineButtonTypeUrl("https://invalid.invalid")),
        inline(t.InlineButtonTypeWebView("https://invalid.invalid")),
        inline(t.InlineButtonTypeBuy()),
        inline(t.InlineButtonTypeCallback(b"a"), t.InlineButtonTypeCallback(b"b")),
        t.ReplyKeyboardMarkup(
            [t.KeyboardButtonRow([t.KeyboardButton("Confirm", t.ButtonTypeRequestPhone())])]
        ),
        t.ReplyKeyboardMarkup(
            [t.KeyboardButtonRow([t.KeyboardButton("Confirm", t.ButtonTypeRequestGeoLocation())])]
        ),
    ]:
        msg.reply_markup = markup
        assert not (await call("click_button", button="Confirm"))["ok"]
    assert not requests
    assert ctx.floodgate.snapshot("main", "write").remaining == ctx.floodgate.spec_for("write").max_calls


async def test_poll_revalidation_opaque_tokens_and_retraction(env):
    call, c, ctx, requests = env
    msg = c.messages_by_chat[10][0]
    poll = t.Poll(
        88,
        t.TextWithEntities("choose", []),
        [
            t.PollAnswer(t.TextWithEntities(name, []), value)
            for name, value in [("A", b"\xff"), ("B", b"ff"), ("C", b"\x00")]
        ],
        hash=0,
    )
    msg.media = t.MessageMediaPoll(poll, t.PollResults())
    for invalid in [None, ["unknown"], ["ff", "ff"], ["ff", "hex:ff"]]:
        assert not (await call("vote_poll", options=invalid))["ok"]
    poll.multiple_choice = True
    r = await call("vote_poll", options=["hex:ff", "ff", "hex:00"])
    assert r["ok"] and requests[0].options == [b"\xff", b"ff", b"\x00"]
    stored = rows(ctx.mirror.db_path, "SELECT poll_json FROM messages")[0]
    assert all(a["chosen"] for a in json.loads(stored["poll_json"])["answers"])
    assert (await call("vote_poll", options=[]))["data"]["retracted"]
    poll.quiz = True
    assert not (await call("vote_poll", options=[]))["ok"]
    poll.closed = True
    assert (await call("vote_poll", options=["ff"]))["error"]["code"] == "POLL_CLOSED"
    assert len(requests) == 2


async def test_edit_pin_delete_private_and_channel(env):
    call, c, ctx, requests = env
    r = await call("edit", text="**New**", parse_mode="md", link_preview=False)
    assert r["ok"] and requests[-1].no_webpage and requests[-1].message == "New"
    assert rows(ctx.mirror.db_path, "SELECT text FROM messages") == [{"text": "New"}]
    for act in ["pin", "unpin"]:
        assert (await call(act))["data"]["pinned"] == (act == "pin")
        assert requests[-1].unpin == (act == "unpin")
        assert rows(ctx.mirror.db_path, "SELECT is_pinned FROM messages")[0]["is_pinned"] == int(act == "pin")
    r = await call("delete", msg_id=None, msg_ids=[3, 4])
    assert r["ok"] and not r["data"]["revoked"]
    assert isinstance(requests[-1], fn.messages.DeleteMessagesRequest) and requests[-1].id == [3, 4]
    assert rows(ctx.mirror.db_path, "SELECT is_deleted FROM messages")[0]["is_deleted"] == 1
    assert not (await call("delete", chat=FORUM, msg_id=15, revoke=False))["ok"]
    assert (await call("delete", chat=FORUM, msg_id=15))["data"]["revoked"]
    assert (
        isinstance(requests[-1], fn.channels.DeleteMessagesRequest) and requests[-1].channel.channel_id == 888
    )


async def test_forward_both_peers_and_topics_access_control(env):
    call, c, ctx, requests = env
    ctx.policy = ChatAccessPolicy(["10", f"{FORUM}:7"])
    for args in [
        {"to_chat": 20},
        {"chat": 20, "to_chat": 10},
        {"to_chat": FORUM},
        {"to_chat": FORUM, "to_topic_id": 8},
        {"chat": FORUM, "msg_id": 7, "topic_id": 7, "to_chat": 10},
        {"chat": FORUM, "msg_id": None, "msg_ids": [15, 7], "topic_id": 7, "to_chat": 10},
    ]:
        assert not (await call("forward", **args))["ok"]
    assert not requests
    r = await call("forward", msg_id=None, msg_ids=[3, 4], to_chat=FORUM, to_topic_id=7, silent=True)
    assert r["data"]["forwarded_ids"] == [100, 101] and requests[0].top_msg_id == 7
    assert requests[0].to_peer.channel_id == 888 and requests[0].from_peer.user_id == 10
    assert ctx.floodgate.snapshot("main", "write").remaining == ctx.floodgate.spec_for("write").max_calls - 2


async def test_cross_peer_missing_or_duplicate_ids_fail_before_mutation(env):
    call, c, ctx, requests = env
    c.messages_by_chat[10][1].peer_id = t.PeerUser(20)
    for ids in ([3, 4], [3, 3], [3, 5], [], [0], [1] * 101):
        r = await call("delete", msg_id=None, msg_ids=ids)
        assert not r["ok"]
    assert not (await call("edit", msg_id=4, text="x"))["ok"]
    assert not (await call("pin", options=["x"]))["ok"]
    assert not requests


async def test_floodgate_and_audit_failure_deny_before_dispatch(env, monkeypatch):
    call, c, ctx, requests = env
    ctx.floodgate = FloodGate({"write": RateLimitSpec(1, 60)})
    await ctx.floodgate.acquire("main", "write")
    assert (await call("pin"))["error"]["code"] == "RATE_LIMITED"
    ctx.floodgate = FloodGate()

    def no_audit(**kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(ctx.audit, "log", no_audit)
    assert (await call("delete"))["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert not requests


async def test_forward_flood_wait_stops_subsequent_writes(env):
    call, c, ctx, requests = env

    async def flood(req, default):
        requests.append(req)
        raise errors.FloodWaitError(request=None, capture=10)

    c._tl_hook = flood
    assert (await call("forward", to_chat=20))["error"]["code"] == "FLOOD_WAIT"
    assert not (await call("pin"))["ok"] and len(requests) == 1


async def test_opt_in_and_batch_boundary(tmp_path):
    srv, ctx, _ = make_env(tmp_path, exposed_spec="read-only+send")
    assert "message_action" not in {t.name for t in await srv.list_tools()}
    with pytest.raises(GramgrepError, match="disabled"):
        await tg_message_action_impl(ctx, timer=CallTimer(None), action="pin", chat=10, msg_id=2)
    r = await call_json(
        srv,
        "batch",
        {
            "steps": [
                {"id": "x", "tool": "message_action", "args": {"chat": 10, "action": "pin", "msg_id": 2}}
            ]
        },
    )
    assert r["error"]["code"] == "BATCH_TOOL_FORBIDDEN"
    ctx.mirror.close()


async def test_channel_from_message_keeps_its_own_id_namespace(env):
    call, client, _, requests = env

    async def resolve(entity):
        return t.InputPeerChannelFromMessage(t.InputPeerUser(10, 123), 3, 888)

    client.get_input_entity = resolve
    result = await call("delete", chat=FORUM, msg_id=15)
    assert result["ok"] and result["data"]["revoked"]
    assert isinstance(requests[-1], fn.channels.DeleteMessagesRequest)
    assert isinstance(requests[-1].channel, t.InputChannelFromMessage)
    assert requests[-1].channel.channel_id == 888
    assert (await call("delete"))["error"]["code"] == "PEER_MISMATCH"
    assert len(requests) == 1


async def test_confirmed_mutation_survives_local_projection_failure(env, monkeypatch, caplog):
    call, _, ctx, requests = env

    def fail_projection(*args, **kwargs):
        raise ValueError("private message text")

    monkeypatch.setattr("gramgrep.tools.message_actions.serialize_message", fail_projection)
    result = await call("edit", text="private message text")
    assert result["ok"] and len(requests) == 1
    assert "private message text" not in caplog.text
    assert json.loads(ctx.audit.path.read_text().splitlines()[-1])["ok"] is True
