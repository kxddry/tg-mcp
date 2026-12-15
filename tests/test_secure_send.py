import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from telethon.tl import functions as fn
from telethon.tl import types as t

from tests.test_audit_fixes_read import _install_hooked_client
from tests.test_tools import call_json, make_env

CID = -1000000000888


@pytest.fixture
def env(tmp_path):
    srv, ctx, _ = make_env(tmp_path, allowed_chats=(f"{CID}:7",))
    requests = []
    uploads = []

    async def hook(req, default):
        assert bytes(req)
        requests.append(req)
        if isinstance(req, fn.messages.SendMessageRequest):
            return NS(id=35)
        if isinstance(req, fn.messages.UploadMediaRequest):
            return t.MessageMediaDocument(
                document=t.Document(
                    len(requests), 1, b"r", datetime.now(UTC), "application/octet-stream", 12, 1, []
                )
            )
        assert isinstance(req, fn.messages.SendMultiMediaRequest)
        return NS(
            updates=[
                t.UpdateMessageID(200 + i, item.random_id)
                for i, item in reversed(list(enumerate(req.multi_media)))
            ]
        )

    cli = _install_hooked_client(ctx, hook)
    cli.entities[CID] = t.Channel(
        888, "Forum", t.ChatPhotoEmpty(), datetime.now(UTC), forum=True, megagroup=True, access_hash=1
    )
    cli.messages_by_chat[CID] = [
        t.Message(
            14,
            t.PeerChannel(888),
            datetime.now(UTC),
            message="🦦 Цена и Цена",
            reply_to=t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7),
        )
    ]

    async def upload(fp, **kwargs):
        uploads.append(fp.read())
        file = t.InputFile(12, 1, "part", "mock")
        return file, t.InputMediaUploadedDocument(file, "application/octet-stream", []), False

    cli._file_to_media = upload
    yield srv, ctx, cli, requests, uploads
    ctx.mirror.close()


async def test_quoted_text_uses_utf16_and_no_webpage(env):
    srv, ctx, cli, requests, _ = env
    args = {
        "chat": CID,
        "topic_id": 7,
        "text": "https://example.org",
        "reply_to": 14,
        "quote": "Цена",
        "link_preview": False,
    }
    sent = await call_json(srv, "send", args)
    assert sent["ok"] and requests[0].no_webpage
    header = requests[0].reply_to
    assert header.reply_to_msg_id == 14 and header.top_msg_id == 7
    assert header.quote_text == "Цена" and header.quote_offset == 3
    assert (await call_json(srv, "send", dict(args, quote_offset=10)))["ok"]
    assert requests[1].reply_to.quote_offset == 10
    for extra in ({"quote": "не было"}, {"quote_offset": 2}, {"reply_to": None}):
        assert not (await call_json(srv, "send", dict(args, **extra)))["ok"]
    assert len(requests) == 2
    assert "Цена" not in ctx.audit.path.read_text()


async def test_album_is_one_group_in_requested_order_and_all_paths_checked_first(env, tmp_path):
    srv, ctx, _, requests, uploads = env
    first = ctx.sandbox.roots[0] / "private.docx"
    second = first.with_suffix(".pdf")
    first.write_bytes(b"contract")
    second.write_bytes(b"price")
    bad = tmp_path / "outside"
    bad.write_bytes(b"confidential")
    link = first.with_suffix(".link")
    link.symlink_to(bad)
    args = {
        "chat": CID,
        "topic_id": 7,
        "reply_to": 14,
        "quote": "Цена",
        "text": "**Report**",
        "parse_mode": "md",
        "silent": True,
    }
    for paths in [[first], [first] * 11, [first, link], [first, bad]]:
        blocked = await call_json(srv, "send", dict(args, file_paths=list(map(str, paths))))
        assert not blocked["ok"] and not uploads and not requests
    result = await call_json(srv, "send", dict(args, file_paths=[str(first), str(second)]))
    assert result["data"]["message_ids"] == [200, 201]
    assert result["data"]["album_size"] == 2
    assert uploads == [b"contract", b"price"] and len(requests) == 3
    req = requests[-1]
    assert req.silent and req.reply_to.quote_text == "Цена" and req.reply_to.top_msg_id == 7
    assert [i.message for i in req.multi_media] == ["Report", ""]
    assert isinstance(req.multi_media[0].entities[0], t.MessageEntityBold)
    assert all(isinstance(item.media, t.InputMediaDocument) for item in req.multi_media)
    raw = ctx.audit.path.read_text()
    assert "private.docx" not in raw and "Report" not in raw and "Цена" not in raw
    assert [json.loads(line)["ok"] for line in raw.splitlines()][-2:] == [None, True]


async def test_send_refuses_audit_failure_wrong_chat_and_disallowed_side_effect(env, monkeypatch, tmp_path):
    srv, ctx, cli, requests, uploads = env
    cli.messages_by_chat[CID][0].peer_id = t.PeerUser(10)
    r = await call_json(srv, "send", {"chat": CID, "topic_id": 7, "reply_to": 14, "text": "x"})
    assert r["error"]["code"] == "PEER_MISMATCH"

    def fail(**kw):
        raise OSError("no space")

    monkeypatch.setattr(ctx.audit, "log", fail)
    r = await call_json(srv, "send", {"chat": CID, "topic_id": 7, "text": "x"})
    assert r["error"]["code"] == "AUDIT_UNAVAILABLE" and not cli.sent_messages and not requests
    minimal, other, c = make_env(tmp_path / "local", exposed_spec="read-only+send_message")
    c.entities[10] = t.User(10, first_name="Bob")
    for args, code in [
        ({"file_paths": ["/a", "/b"]}, "FILE_SEND_DISABLED"),
        ({"clear_draft": True}, "TOOL_DISABLED"),
    ]:
        result = await call_json(minimal, "send", dict(chat=10, text="x", **args))
        assert result["error"]["code"] == code
    assert not c.sent_messages and not c.saved_drafts
    other.mirror.close()


async def test_rejected_draft_update_preserves_cached_draft_and_successful_send(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    client.entities[201] = t.User(201, access_hash=15)
    target = {"chat": 201}
    assert (await call_json(srv, "draft", {**target, "action": "save", "text": "old draft"}))["ok"]

    async def reject(req, default):
        assert isinstance(req, fn.messages.SaveDraftRequest)
        assert req.peer.user_id == 201 and bytes(req)
        return False

    _install_hooked_client(ctx, reject)
    for args in ({"action": "save", "text": "new draft"}, {"action": "clear"}):
        result = await call_json(srv, "draft", {**target, **args})
        assert result["error"]["code"] == "WRITE_REJECTED"

    sent = await call_json(srv, "send", {**target, "text": "delivered", "clear_draft": True})
    assert sent["data"]["sent"] and not sent["data"]["draft_cleared"]
    row = ctx.mirror._conn.execute("SELECT text FROM drafts WHERE chat_id=201").fetchone()
    assert row[0] == "old draft"
    log = [json.loads(line) for line in ctx.audit.path.read_text().splitlines()]
    assert [r["ok"] for r in log if r["tool"] == "draft"] == [None, True, None, False, None, False]
    ctx.mirror.close()


@pytest.mark.parametrize(
    "tool,args", [("draft", {"action": "save", "text": "x"}), ("send", {"msg_id": 8, "reaction": "👍"})]
)
async def test_reactions_and_drafts_reject_changed_input_peer(tmp_path, tool, args):
    srv, ctx, c = make_env(tmp_path)
    c.entities[201] = t.User(201, access_hash=15)
    c.messages_by_chat[201] = [NS(id=8, chat_id=201)]

    async def wrong_peer(entity):
        return t.InputPeerUser(202, 77)

    c.get_input_entity = wrong_peer
    result = await call_json(srv, tool, {"chat": 201, **args})
    assert result["error"]["code"] == "PEER_MISMATCH"
    assert not c.saved_drafts and not c.sent_reactions
    ctx.mirror.close()
