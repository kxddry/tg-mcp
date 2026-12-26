import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace as NS

import httpx
import pytest
from telethon.tl import types as t

from gramgrep.config import load_config
from gramgrep.security import ChatAccessPolicy
from gramgrep.server import build_server
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_syncer import FakeRuntime
from tests.test_tools import FakePool, FakeTelegramClient

ENV = {
    "TELEGRAM_API_ID": "1",
    "TELEGRAM_API_HASH": "test",
    "TELEGRAM_SESSION_NAME_MAIN": "main",
    "TELEGRAM_EXPOSED_TOOLS": "read-only",
    "TELEGRAM_TRANSCRIBE_OPENAI_API_KEY": "test-key",
}


def test_only_explicit_account_chat_scopes():
    assert not load_config(environ=ENV).transcribe.auto_chats
    env = dict(ENV, TG_MIRROR_AUTO_STT="main:10, main:-1000000000888:5")
    assert load_config(environ=env).transcribe.auto_chats == {("main", 10, None), ("main", -1000000000888, 5)}
    for entry in ("all", "1", "*:10", "main:0", "main:10:*", "other:10", "main:*", "main:10:-5"):
        with pytest.raises(ValueError, match="AUTO_STT"):
            load_config(environ=dict(env, TG_MIRROR_AUTO_STT=entry))
    for k, v in (
        ("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", ""),
        ("TELEGRAM_EXPOSED_TOOLS", "health"),
        ("TG_MIRROR_SYNC_ENABLED", "0"),
    ):
        with pytest.raises(ValueError, match="AUTO_STT"):
            load_config(environ=dict(env, **{k: v}))


@pytest.fixture
async def running(tmp_path):
    cfg = load_config(environ=dict(ENV, TG_DATA_DIR=str(tmp_path), TG_MIRROR_AUTO_STT="main:101,main:103:7"))
    _, ctx = build_server(replace(cfg, webhooks=None))
    client = FakeTelegramClient()
    ctx.pool = FakePool(client)
    rt = FakeRuntime(cfg.accounts[0], client)
    for cid in (101, 102, 103):
        client.entities[cid] = NS(id=cid, first_name="Contact", forum=cid == 103)
        msg = _make_doc_msg(
            cid,
            cid,
            mime_type="audio/ogg",
            size=5,
            extra_attrs=[t.DocumentAttributeAudio(5, voice=True)],
            topic_id=7 if cid == 103 else None,
        )
        msg.out = False
        client.messages_by_chat[cid] = [msg]
        client.media_bytes[cid] = b"abcde"
    await ctx.syncer.start()
    try:
        yield ctx, client, rt
    finally:
        await ctx.syncer.stop()
        ctx.mirror.close()


async def test_live_event_queue_privacy_redaction_and_cache(running, monkeypatch):
    ctx, client, rt = running
    worker = ctx.syncer.auto_stt
    assert worker.status()["running"]
    calls = []

    async def stt(_client, url, **kwargs):
        calls.append(kwargs["files"]["file"][1].read())
        return httpx.Response(200, json={"text": "private speech"})

    monkeypatch.setattr(httpx.AsyncClient, "post", stt)

    async def emit(cid, kind="new", out=False):
        msg = client.messages_by_chat[cid][0]
        msg.out = out
        event = NS(message=msg, chat_id=cid, chat=client.entities[cid])
        await ctx.syncer._handle_message_event(rt, event, kind=kind)
        await asyncio.wait_for(worker.queue.join(), 2)

    await emit(101, "edit")
    await emit(101, out=True)
    await emit(102)
    assert not calls
    await emit(101)
    await emit(101)
    assert calls == [b"abcde"]
    assert ctx.mirror.get_transcript("main", 101, 101)["text"] == "private speech"
    assert ctx.syncer.status()["auto_stt"]["completed"] == 1
    assert ctx.floodgate.snapshot("main", "media").remaining == ctx.floodgate.spec_for("media").max_calls
    audit = ctx.audit.path.read_text()
    assert [json.loads(line)["detail"]["phase"] for line in audit.splitlines()] == ["attempt", "completed"]
    assert [json.loads(line)["ok"] for line in audit.splitlines()] == [None, True]
    assert "private speech" not in audit and "test-key" not in audit


async def test_recheck_topic_and_policy_before_upload(running, monkeypatch):
    ctx, client, _ = running
    worker = ctx.syncer.auto_stt
    row = {"chat_id": 103, "msg_id": 103, "media_type": "voice", "topic_id": 7, "out": False}
    worker.submit("main", row, None)
    worker.submit("main", row, None)
    worker.submit("main", dict(row, msg_id=104, topic_id=8), None)
    assert worker.status()["pending"] == 1
    client.messages_by_chat[103][0].reply_to.reply_to_msg_id = 8
    client.messages_by_chat[103][0].reply_to.reply_to_top_id = 8
    await worker.queue.join()
    worker.submit("main", row, None)
    ctx.policy = ChatAccessPolicy(["103:9"])
    await worker.queue.join()
    assert not any(c[0] == "download_media" for c in client.calls)
    assert not ctx.audit.path.exists()
    assert not ctx.mirror.get_transcript("main", 103, 103)


async def test_bounded_queue_and_redacted_failure(running, monkeypatch):
    ctx, _, _ = running
    worker = ctx.syncer.auto_stt
    row = {"chat_id": 101, "msg_id": 101, "media_type": "voice", "topic_id": None, "out": False}

    def no_audit(**kwargs):
        raise OSError("sensitive provider")

    monkeypatch.setattr(ctx.audit, "log", no_audit)
    worker.submit("main", row, None)
    await worker.queue.join()
    assert worker.status()["failed"] == 1 and "sensitive" not in str(worker.status())
    for i in range(50):
        worker.submit("main", dict(row, msg_id=i + 1), None)
    assert worker.status()["pending"] == 16 and worker.status()["dropped"] == 34
    await ctx.syncer.stop()
    assert worker.status()["pending"] == 0 and not worker.status()["running"]
