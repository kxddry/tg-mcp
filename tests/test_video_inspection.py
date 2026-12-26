import asyncio
import base64
import io
import json
from datetime import UTC, datetime

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image
from telethon import utils
from telethon.tl import types as t

from gramgrep import motion
from gramgrep.motion_cache import Preview, VideoCache
from gramgrep.motion_selection import Inspection
from gramgrep.security import ChatAccessPolicy
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_motion import make_video
from tests.test_tools import call_json, make_env
from tests.test_video_sampling import video_tools


@pytest.fixture
def env(tmp_path, monkeypatch):
    s, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    forum = t.Channel(
        22, "Forum", t.ChatPhotoEmpty(), datetime.now(UTC), forum=True, megagroup=True, access_hash=1
    )
    cid = utils.get_peer_id(forum)
    client.entities[cid] = forum
    path = tmp_path / "test.mp4"
    make_video(path, 3, "960x540", audio=True)
    msg = _make_doc_msg(
        20,
        cid,
        mime_type="video/mp4",
        size=path.stat().st_size,
        topic_id=7,
        extra_attrs=[t.DocumentAttributeVideo(3, 960, 540)],
    )
    client.messages_by_chat[cid] = [msg]
    client.media_bytes[20] = path.read_bytes()

    async def no_upload(*args, **kwargs):
        pytest.fail("A visual inspection must never dispatch audio")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_upload)
    yield s, ctx, client, msg, dict(chat=cid, msg_id=20, action="inspect")
    ctx.close_decoder()
    ctx.mirror.close()


@video_tools
async def test_window_then_detail_mcp_jpeg_and_separate_cache_entries(env):
    s, ctx, c, _, target = env
    window = dict(target, start_sec=1, end_sec=2.5, frames=7)
    reply = await s.call_tool("media", window)
    data = json.loads(reply.content[0].text)["data"]
    assert data["frames"] == 7 and data["selection"] == "uniform" and not data["video_cached"]
    assert data["frame_manifest"][0]["time_sec"] == 1.0
    assert data["frame_manifest"][-1]["time_sec"] == 2.375
    assert data["transcribe_skipped"] == "visual_only"
    point = dict(target, at_sec=1.15)
    shot = await s.call_tool("media", point)
    data = json.loads(shot.content[0].text)["data"]
    assert data["requested_at_sec"] == 1.15 and data["time_sec"] == 1.125
    assert data["selection"] == "frame" and not data["video_cached"]
    with Image.open(io.BytesIO(base64.b64decode(shot.content[1].data))) as image:
        assert image.size == (960, 540)
    assert (await call_json(s, "media", window))["data"]["video_cached"]
    hit = await s.call_tool("media", point)
    assert hit.content[1].data == shot.content[1].data
    assert not (await call_json(s, "media", dict(point, force=True)))["data"]["video_cached"]
    assert len([c for name, c in c.calls if name == "download_media"]) == 3
    assert ctx.video_cache.status()["entries"] == 2
    assert not ctx.audit.path.exists()


@video_tools
async def test_video_cache_checks_live_document_caption_topic_and_deletion(env):
    s, ctx, c, msg, target = env
    target["at_sec"] = 1
    ctx.policy = ChatAccessPolicy([f"{target['chat']}:7"])
    assert not (await call_json(s, "media", target))["data"]["video_cached"]
    msg.raw_text = "updated"
    same = (await call_json(s, "media", target))["data"]
    assert same["video_cached"] and same["caption"] == "updated"
    msg.media.document.id += 1
    assert not (await call_json(s, "media", target))["data"]["video_cached"]
    msg.reply_to.reply_to_top_id = msg.reply_to.reply_to_msg_id = 9
    assert (await call_json(s, "media", target))["error"]["code"] == "TOPIC_ACCESS_DENIED"
    c.messages_by_chat[target["chat"]] = []
    assert (await call_json(s, "media", target))["error"]["code"] == "MESSAGE_NOT_FOUND"
    assert sum(name == "download_media" for name, _ in c.calls) == 2
    assert sum(name == "get_messages" for name, _ in c.calls) == 5


@video_tools
async def test_concurrent_same_key_decodes_once(env):
    s, _, c, _, target = env
    left, right = await asyncio.gather(*(call_json(s, "media", dict(target, frames=4)) for _ in range(2)))
    assert {left["data"]["video_cached"], right["data"]["video_cached"]} == {False, True}
    assert sum(name == "download_media" for name, _ in c.calls) == 1


@video_tools
async def test_bad_selectors_never_fall_back_to_thumbnail_or_transcription(env):
    s, _, c, _, target = env
    for extra in (
        {"frames": 3, "at_sec": 1},
        {"start_sec": 1, "end_sec": 1},
        {"action": "download", "at_sec": 2},
        {"action": "transcribe", "frames": 2},
        {"frames": 17},
        {"action": "info", "at_sec": 0},
        {"end_sec": 2, "from_date": "2025-01-01"},
    ):
        result = await call_json(s, "media", dict(target, **extra))
        assert result["error"]["code"] == "INVALID_ARGUMENT"
    for extra in ({"frames": True}, {"frames": "7"}, {"at_sec": "1"}, {"at_sec": True}):
        with pytest.raises(ToolError):
            await s.call_tool("media", dict(target, **extra))
    assert not c.calls
    result = await call_json(s, "media", dict(target, at_sec=3))
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    c.media_bytes[20] = b"invalid video"
    bad = await call_json(s, "media", dict(target, at_sec=1))
    assert bad["error"]["code"] == "VIDEO_DECODE_FAILED"
    assert not any(name == "download_media" and call.get("thumb") is not None for name, call in c.calls)


async def test_video_request_cannot_be_applied_to_an_audio_or_pdf(tmp_path):
    s, ctx, c = make_env(tmp_path)
    c.entities[101] = t.User(101)
    c.messages_by_chat[101] = [
        _make_doc_msg(
            2, 101, mime_type="audio/ogg", size=123, extra_attrs=[t.DocumentAttributeAudio(5, voice=True)]
        ),
        _make_doc_msg(3, 101, mime_type="application/pdf", size=20),
    ]
    for mid in (2, 3):
        result = await call_json(s, "media", dict(action="inspect", chat=101, msg_id=mid, frames=2))
        assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert not any(name == "download_media" for name, _ in c.calls)
    ctx.mirror.close()


def test_bounded_private_cache_and_expiry():
    cache = VideoCache()
    base = ("main", 11, 12, "document:3")
    request = Inspection(at_sec=0)
    item = Preview(motion.Video(3, 512, 512, 25, 75, False, 0), b"abc", {})
    cache.put(base, request, item)
    assert cache.get(base, request) == item
    for other in (
        ("other", 11, 12, "document:3"),
        ("main", 12, 12, "document:3"),
        ("main", 11, -12, "document:3"),
        None,
    ):
        assert cache.get(other, request) is None
    cache._items.expire(cache._items.timer() + 301)
    assert cache.get(base, request) is None
    for i in range(200):
        cache.put(base, Inspection(at_sec=i), item)
    assert cache.status()["entries"] <= 64
    assert cache.get(base, request) is None
    huge = Preview(item.video, b"a" * (8 * 1024 * 1024 + 1), {})
    cache.put(base, request, huge)
    assert cache.get(base, request) is None
