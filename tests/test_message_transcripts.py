from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, events
from telethon.tl import functions
from telethon.tl import types as t

from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_auto_stt import ENV
from tests.test_tools import FakeTelegramClient, call_json, make_env
from tg_mcp.config import load_config
from tg_mcp.security import ChatAccessPolicy
from tg_mcp.tools import message_transcripts


def voice(mid, cid=101):
    return _make_doc_msg(
        mid, cid, mime_type="audio/ogg", size=5, extra_attrs=[t.DocumentAttributeAudio(5, voice=True)]
    )


@pytest.fixture
def env(tmp_path):
    srv, ctx, _ = make_env(tmp_path)
    ctx.config = replace(ctx.config, transcribe=replace(ctx.config.transcribe, telegram_on_read=True))
    requests = []
    handlers = []

    class VoiceClient(FakeTelegramClient):
        transcribe = AsyncMock(return_value=t.messages.TranscribedAudio(70, "  Hi\u202e! "))

        async def __call__(self, req):
            if isinstance(req, functions.messages.TranscribeAudioRequest):
                requests.append(req)
                return await self.transcribe(req)
            return await super().__call__(req)

        def add_event_handler(self, cb, builder):
            assert isinstance(builder, events.Raw)
            handlers.append(cb)

        def remove_event_handler(self, cb):
            handlers.remove(cb)

    client = VoiceClient()
    ctx.pool.client = client
    client.entities[101] = t.User(101)
    client.messages_by_chat[101] = [voice(1), voice(2)]
    runtime = SimpleNamespace(is_premium=True)
    ctx.pool.ensure_connected = AsyncMock(return_value=("main", client, runtime))
    yield srv, ctx, client, runtime, handlers, requests
    ctx.mirror.close()
    assert not handlers


def test_telegram_voice_opt_in_is_independent_of_uploads():
    assert not load_config(environ=ENV).transcribe.telegram_on_read
    cfg = load_config(
        environ=dict(ENV, TELEGRAM_TRANSCRIBE_ON_READ="true", TELEGRAM_TRANSCRIBE_OPENAI_API_KEY="")
    )
    assert cfg.transcribe.telegram_on_read and not cfg.transcribe.configured


async def test_inline_telegram_voice_cache_and_replacement(env):
    srv, ctx, client, _, _, requests = env
    ctx.mirror.save_transcript("main", 101, 2, "whisper", "existing", source_id="document:2")
    ctx.mirror.save_transcript("main", 101, 1, "whisper", "obsolete", source_id="document:999")
    for _ in range(2):
        result = await call_json(srv, "messages", {"chat": 101, "ids": [1, 2]})
        assert {m["id"]: m["transcript"] for m in result["data"]["messages"]} == {1: "Hi!", 2: "existing"}
    assert [(r.peer.id, r.msg_id) for r in requests] == [(101, 1)]
    cached = ctx.mirror.get_transcript("main", 101, 1)
    assert cached["model"] == "telegram" and cached["source_id"] == "document:1"
    assert not any(name == "download_media" for name, _ in client.calls)


@pytest.mark.parametrize("reason", ["disabled", "free", "denied", "no_media", "music", "ephemeral"])
async def test_no_native_request(env, reason):
    srv, ctx, client, runtime, _, requests = env
    if reason == "disabled":
        ctx.config = replace(ctx.config, transcribe=replace(ctx.config.transcribe, telegram_on_read=False))
    elif reason == "free":
        runtime.is_premium = False
    elif reason == "denied":
        ctx.policy = ChatAccessPolicy(["102"])
    elif reason == "no_media":
        ctx.config = replace(
            ctx.config, security=replace(ctx.config.security, exposed_tools=frozenset({"messages"}))
        )
    elif reason == "ephemeral":
        client.messages_by_chat[101][0].media.ttl_seconds = 10
    else:
        client.messages_by_chat[101][0].media.document.attributes[0].voice = False
    result = await call_json(srv, "messages", {"chat": 101, "ids": [1]})
    assert result["ok"] == (reason != "denied")
    assert not requests


async def test_early_updates_match_peer_message_and_transcription(env):
    srv, ctx, client, _, handlers, _ = env

    async def respond(req):
        for peer, mid, tid, partial in [
            (102, 1, 70, False),
            (101, 2, 70, False),
            (101, 1, 71, False),
            (101, 1, 70, True),
        ]:
            await handlers[0](t.UpdateTranscribedAudio(t.PeerUser(peer), mid, tid, "wrong", pending=partial))
        await handlers[0](t.UpdateTranscribedAudio(t.PeerUser(101), 1, 70, "final"))
        return t.messages.TranscribedAudio(70, "partial", pending=True)

    client.transcribe = respond
    result = await call_json(srv, "messages", {"chat": 101, "ids": [1], "sync_to_db": False})
    item = result["data"]["messages"][0]
    assert item["transcript"] == "final" and "transcript_pending" not in item
    assert not handlers and ctx.mirror.get_transcript("main", 101, 1) is None


async def test_pending_and_empty_are_never_cached(env, monkeypatch):
    srv, ctx, client, _, handlers, _ = env
    monkeypatch.setattr(message_transcripts, "_WAIT_SECONDS", 0.05)
    client.transcribe.side_effect = [
        t.messages.TranscribedAudio(70, "partial", True),
        t.messages.TranscribedAudio(71, " "),
    ]
    result = await call_json(srv, "messages", {"chat": 101, "ids": [1, 2]})
    first, second = result["data"]["messages"]
    assert first["transcript_pending"] and "partial" not in str(first)
    assert second["transcript_error"] == "EMPTY_TRANSCRIPT"
    assert not handlers and not any(ctx.mirror.get_transcript("main", 101, i) for i in [1, 2])


async def test_flood_wait_preserves_history_and_stops_requests(env):
    srv, ctx, client, _, _, requests = env
    client.transcribe.side_effect = errors.FloodWaitError(request=None, capture=18)
    result = await call_json(srv, "messages", {"chat": 101, "ids": [1, 2]})
    first, second = result["data"]["messages"]
    assert first["transcript_error"] == "FLOOD_WAIT" and second["transcript_skipped"] == "limit"
    assert len(requests) == 1 and ctx.floodgate.snapshot("main", "media").remaining == 0


async def test_budget_shared_across_chats(env):
    srv, _, client, _, _, requests = env
    for cid in (101, 102):
        client.entities[cid] = t.User(cid)
        client.messages_by_chat[cid] = [voice(i, cid) for i in range(1, 5)]
    result = await call_json(srv, "messages", {"chats": [101, 102]})
    assert result["ok"] and len(requests) == 5
    assert str(result["data"]).count("transcript_skipped") == 3
