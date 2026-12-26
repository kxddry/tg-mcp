from datetime import UTC, datetime

import httpx
import pytest
from telethon import utils
from telethon.tl import types as t

from gramgrep.security import ChatAccessPolicy
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_tools import call_json, make_env


@pytest.fixture
def env(tmp_path):
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    client.entities[101] = t.User(101)
    client.messages_by_chat[101] = [
        _make_doc_msg(
            i, 101, mime_type="audio/ogg", size=5, extra_attrs=[t.DocumentAttributeAudio(5, voice=True)]
        )
        for i in [1, 2]
    ]
    client.media_bytes.update({1: b"OggS1", 2: b"OggS2"})
    yield srv, ctx, client
    ctx.mirror.close()


async def test_info_ids_grouped_with_missing_messages_and_foreign_peers(env):
    srv, ctx, client = env
    client.messages_by_chat[101].append(_make_doc_msg(3, 999, mime_type="audio/ogg", size=5))
    res = await call_json(srv, "media", {"chat": 101, "msg_ids": [2, 1, 3, 4], "action": "info"})
    assert [i["msg_id"] for i in res["data"]["items"]] == [2, 1]
    assert [e["code"] for e in res["data"]["errors"]] == ["MESSAGE_NOT_FOUND"] * 2
    assert [c[1]["ids"] for c in client.calls if c[0] == "get_messages"] == [[2, 1, 3, 4]]
    assert not any(c[0] == "download_media" for c in client.calls)
    res = await call_json(srv, "media", {"chat": 101, "msg_id": 3, "action": "inspect"})
    assert res["error"]["code"] == "MESSAGE_NOT_FOUND"
    ctx.policy = ChatAccessPolicy(["101:1"])
    res = await call_json(srv, "media", {"chat": 101, "msg_ids": [1, 2]})
    assert res["error"]["code"] == "TOPIC_ACCESS_DENIED"


@pytest.mark.parametrize("blank", ["", " \n\t ", None, 123, [], {}])
async def test_blank_or_wrong_type_does_not_poison_cache(env, monkeypatch, blank):
    srv, ctx, _ = env
    responses = iter([blank, "first", blank, "new"])

    async def stt(*args, **kwargs):
        return httpx.Response(200, json={"text": next(responses)})

    monkeypatch.setattr(httpx.AsyncClient, "post", stt)
    target = dict(chat=101, msg_id=1, action="inspect")
    result = await call_json(srv, "media", target)
    assert result["error"]["code"] == "EMPTY_TRANSCRIPT"
    assert ctx.mirror.get_transcript("main", 101, 1) is None
    result = await call_json(srv, "media", target)
    assert result["data"]["transcript"] == "first"
    assert (await call_json(srv, "media", target))["data"]["cached"]
    result = await call_json(srv, "media", dict(target, force=True))
    assert result["error"]["code"] == "EMPTY_TRANSCRIPT"
    assert ctx.mirror.get_transcript("main", 101, 1)["text"] == "first"
    result = await call_json(srv, "media", dict(chat=101, msg_ids=[1], action="transcribe", force=True))
    assert result["data"]["items"][0]["transcript"] == "new"
    assert ctx.mirror.get_transcript("main", 101, 1)["text"] == "new"


async def test_batch_keeps_nonempty_results_and_redacts_provider_error(env, monkeypatch):
    srv, ctx, _ = env

    async def stt(*args, **kwargs):
        if kwargs["files"]["file"][1].read() == b"OggS2":
            return httpx.Response(500, text="sensitive data")
        return httpx.Response(200, text="speech")

    monkeypatch.setattr(httpx.AsyncClient, "post", stt)
    res = await call_json(srv, "media", dict(chat=101, msg_ids=[1, 2], action="transcribe"))
    assert res["data"]["items"][0]["transcript"] == "speech"
    assert res["data"]["errors"][0]["code"] == "TRANSCRIBE_HTTP_ERROR"
    assert "sensitive data" not in str(res)
    assert ctx.mirror.get_transcript("main", 101, 2) is None
    res = await call_json(srv, "media", dict(chat=101, msg_id=-1, action="transcribe"))
    assert res["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize("symlink", [True, False])
async def test_transcribe_checks_the_actual_temp_path_before_sending(env, tmp_path, monkeypatch, symlink):
    from pathlib import Path

    srv, ctx, c = env
    outside = tmp_path / "outside.ogg"
    outside.write_bytes(b"private")
    sent = []

    async def outside_download(obj, *, file, **kwargs):
        if symlink:
            Path(file).symlink_to(outside)
            return file
        return str(outside)

    async def stt(*args, **kwargs):
        sent.append(kwargs)
        return httpx.Response(200, json={"text": "bad"})

    monkeypatch.setattr(c, "download_media", outside_download)
    monkeypatch.setattr(httpx.AsyncClient, "post", stt)
    res = await call_json(srv, "media", {"action": "transcribe", "chat": 101, "msg_id": 1})
    assert res["error"]["code"] == "DOWNLOAD_FAILED"
    assert not sent and outside.read_bytes() == b"private"


async def test_media_preflight_requires_audit_and_transport_errors_are_redacted(env, monkeypatch):
    srv, ctx, c = env
    requests = []

    async def failing(*args, **kwargs):
        requests.append(1)
        raise httpx.ConnectError("sensitive provider URL or token")

    monkeypatch.setattr(httpx.AsyncClient, "post", failing)
    result = await call_json(srv, "media", {"chat": 101, "msg_id": 1, "action": "transcribe"})
    assert result["error"]["code"] == "TRANSCRIBE_HTTP_ERROR" and len(requests) == 1
    assert "sensitive" not in str(result) and "sensitive" not in ctx.audit.path.read_text()

    def no_audit(**kwargs):
        raise OSError("no space")

    monkeypatch.setattr(ctx.audit, "log", no_audit)
    for act in ("transcribe", "download"):
        result = await call_json(srv, "media", {"chat": 101, "msg_id": 1, "action": act})
        assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert len(requests) == 1 and not (ctx.sandbox.roots[0] / "downloads").exists()


@pytest.mark.parametrize(
    "target",
    [
        {"msg_id": True},
        {"msg_id": 1.99},
        {"msg_id": "1"},
        {"msg_id": 1, "acount": "second"},
        {"msg_id": 1, "chat": True},
        {"msg_id": 1, "account": []},
        {"story_id": 2**31},
    ],
)
async def test_malformed_media_target_cannot_reach_stt(env, target):
    srv, ctx, client = env
    result = await call_json(srv, "media", {"action": "transcribe", "chat": 101, "targets": [target]})
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert not client.calls and not ctx.audit.path.exists()


async def test_avatar_index_cannot_read_a_story_transcript(env):
    srv, ctx, client = env
    ctx.mirror.save_transcript("main", 101, -1_000_000, "model", "private story")
    for selector in [
        {"profile_photo_index": 0},
        {"targets": [{"chat": 101, "profile_photo_index": 0}]},
    ]:
        result = await call_json(srv, "media", {"action": "transcribe", "chat": 101, **selector})
        assert "private story" not in str(result) and "NO_AUDIO" in str(result)
    assert not any(c[0] == "download_media" for c in client.calls)


async def test_story_result_must_match_requested_id(env):
    from types import SimpleNamespace

    from tests.test_audit_fixes_read import _install_hooked_client

    srv, ctx, _ = env

    async def wrong_story(request, default):
        return SimpleNamespace(stories=[SimpleNamespace(id=201, caption="wrong story")])

    client = _install_hooked_client(ctx, wrong_story)
    r = await call_json(srv, "media", {"chat": 101, "story_id": 202, "action": "transcribe"})
    assert r["error"]["code"] == "STORY_NOT_FOUND"
    assert "wrong story" not in str(r) and not any(c[0] == "download_media" for c in client.calls)


@pytest.mark.parametrize("action", ["info", "sheet", "transcribe"])
@pytest.mark.parametrize(
    "selector",
    [
        {"msg_id": 8, "topic_id": 9},
        {"msg_ids": [8], "topic_id": 9},
        {"targets": [{"msg_id": 8, "topic_id": 9}]},
        {"targets": [{"msg_id": 8}], "topic_id": 9},
    ],
)
async def test_explicit_topic_checked_for_direct_grouped_and_cached_media(env, action, selector):
    srv, ctx, client = env
    forum = t.Channel(
        22, "Team", t.ChatPhotoEmpty(), datetime.now(UTC), forum=True, megagroup=True, access_hash=1
    )
    cid = utils.get_peer_id(forum)
    client.entities[cid] = forum
    client.messages_by_chat[cid] = [
        _make_doc_msg(
            8,
            cid,
            filename="audio.ogg",
            mime_type="audio/ogg",
            size=5,
            topic_id=7,
            extra_attrs=[t.DocumentAttributeAudio(5, voice=True)],
        )
    ]
    ctx.mirror.save_transcript("main", cid, 8, "model", "cached speech")
    result = await call_json(srv, "media", {"action": action, "chat": cid, **selector})
    assert "TOPIC_ACCESS_DENIED" in str(result) and "cached speech" not in str(result)
    if action == "transcribe":
        result = await call_json(srv, "media", {"action": action, "chat": cid, "msg_id": 8, "topic_id": 7})
        assert result["data"]["cached"] and result["data"]["transcript"] == "cached speech"
    assert not any(c[0] == "download_media" for c in client.calls)
