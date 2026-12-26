"""Tests for native multi-peer & stories feed batching in gramgrep.tools.media_tools."""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver import Image
from mcp.types import TextContent
from PIL import Image as PILImage
from telethon import errors as tl_errors
from telethon.client.downloads import DownloadMethods
from telethon.tl import functions, types

from gramgrep.floodgate import FloodGate, RateLimitSpec
from gramgrep.models import GramgrepError
from gramgrep.tools import media_tools
from gramgrep.tools.media_tools import tg_media_impl
from tests.test_audit_fixes_media_write import _fake_track, _make_doc_msg, _MultiAccountPool
from tests.test_tools import FakeTelegramClient, _fake_eid, make_env, make_png_bytes


def _decode_b64_cursor(cursor: str) -> dict[str, Any]:
    padded = cursor + "=" * (-len(cursor) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))


def _make_photo_story(
    story_id: int,
    *,
    dt: datetime,
    caption: str = "",
    views: int = 10,
    size: int = 50_000,
) -> types.StoryItem:
    photo = types.Photo(
        id=story_id * 100,
        access_hash=0,
        file_reference=b"",
        date=dt,
        sizes=[types.PhotoSize(type="y", w=1080, h=1920, size=size)],
        dc_id=2,
    )
    media = types.MessageMediaPhoto(photo=photo)
    return types.StoryItem(
        id=story_id,
        date=dt,
        expire_date=dt + timedelta(hours=24),
        media=media,
        caption=caption,
        views=types.StoryViews(views_count=views),
    )


def _make_video_story(
    story_id: int,
    *,
    dt: datetime,
    caption: str = "",
    views: int = 42,
    size: int = 40 * 1024 * 1024,
    thumbs: list[Any] | None = None,
) -> types.StoryItem:
    doc = types.Document(
        id=story_id * 100,
        access_hash=0,
        file_reference=b"",
        date=dt,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        thumbs=thumbs,
        attributes=[types.DocumentAttributeVideo(duration=15, w=1080, h=1920)],
    )
    media = types.MessageMediaDocument(document=doc)
    return types.StoryItem(
        id=story_id,
        date=dt,
        expire_date=dt + timedelta(hours=24),
        media=media,
        caption=caption,
        views=types.StoryViews(views_count=views),
    )


def _assert_sheet_result(res: Any) -> tuple[dict[str, Any], bytes]:
    assert isinstance(res, list) and len(res) == 2
    assert isinstance(res[0], TextContent)
    assert isinstance(res[1], Image)
    assert res[1]._format == "jpeg"
    assert res[1].data is not None
    raw_bytes = res[1].data
    # Verify JPEG is valid and decodable
    with PILImage.open(io.BytesIO(raw_bytes)) as img:
        assert img.format == "JPEG"
        assert img.width > 0 and img.height > 0
    return json.loads(res[0].text), raw_bytes


# ---------------------------------------------------------------------------
# 1. Static document thumbnail selection
# ---------------------------------------------------------------------------


def test_pick_static_document_thumb_prefers_largest_static_and_ignores_video_size() -> None:
    stripped = types.PhotoStrippedSize(type="i", bytes=b"tiny")
    small = types.PhotoSize(type="m", w=160, h=280, size=4_000)
    large = types.PhotoSize(type="x", w=320, h=568, size=18_000)
    prog = types.PhotoSizeProgressive(type="y", w=640, h=1136, sizes=[5_000, 15_000, 32_000])
    vid = types.VideoSize(type="v", w=320, h=568, size=120_000)
    path_sz = types.PhotoPathSize(type="j", bytes=b"svg")
    empty_sz = types.PhotoSizeEmpty(type="z")

    def _wrap(thumbs: list[Any] | None) -> types.MessageMediaDocument:
        return types.MessageMediaDocument(
            document=types.Document(
                id=1,
                access_hash=0,
                file_reference=b"",
                date=None,
                mime_type="video/mp4",
                size=50_000_000,
                dc_id=2,
                thumbs=thumbs,
                attributes=[types.DocumentAttributeVideo(duration=10, w=720, h=1280)],
            )
        )

    # Picks largest static PhotoSize and NEVER picks VideoSize
    m1 = _wrap([stripped, small, large, vid, path_sz])
    t1 = media_tools._pick_static_document_thumb(m1)
    assert t1 is large
    assert DownloadMethods._get_thumb(m1.document.thumbs, t1) is large

    # Picks PhotoSizeProgressive and resolves via Telethon's _get_thumb
    m2 = _wrap([stripped, small, prog, vid])
    t2 = media_tools._pick_static_document_thumb(m2)
    assert t2 == "y"
    assert DownloadMethods._get_thumb(m2.document.thumbs, t2) is prog

    # Returns None when no static thumb exists (empty, None, or only VideoSize/Empty/Path)
    assert media_tools._pick_static_document_thumb(_wrap([])) is None
    assert media_tools._pick_static_document_thumb(_wrap(None)) is None
    assert media_tools._pick_static_document_thumb(_wrap([vid, empty_sz, path_sz])) is None


# ---------------------------------------------------------------------------
# 2. Stories feed contact sheet & info (mixed photo/video, cursor, account="all", policy)
# ---------------------------------------------------------------------------


async def test_stories_feed_sheet_mixed_photo_video_and_no_thumb_placeholder(tmp_path: Path) -> None:
    _, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice", username="alice_dev")
    bob = types.User(id=102, first_name="Bob", username="bob_vid")
    carol = types.User(id=103, first_name="CarolLongDisplayNameWithoutUser")
    client.contacts = [alice, bob, carol]

    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    small_th = types.PhotoSize(type="m", w=160, h=280, size=3_000)
    large_th = types.PhotoSize(type="x", w=320, h=568, size=14_000)
    vid_th = types.VideoSize(type="v", w=320, h=568, size=90_000)

    photo_story = _make_photo_story(11, dt=t0 + timedelta(minutes=30), caption="Morning view", views=55)
    # 40 MB video story (exceeds MAX_SHEET_ITEM_BYTES!) with static thumb -> downloads thumb ONLY!
    video_story_with_thumb = _make_video_story(
        22,
        dt=t0 + timedelta(minutes=20),
        caption="Reel clip",
        views=120,
        size=40 * 1024 * 1024,
        thumbs=[small_th, large_th, vid_th],
    )
    video_story_no_thumb = _make_video_story(
        33,
        dt=t0 + timedelta(minutes=10),
        caption="No thumb clip",
        views=5,
        size=30 * 1024 * 1024,
        thumbs=[],
    )
    deleted_story = types.StoryItemDeleted(id=44)
    skipped_story = types.StoryItemSkipped(id=45, date=t0, expire_date=t0 + timedelta(hours=24))

    client.stories_feed = [
        SimpleNamespace(peer=types.PeerUser(user_id=102), stories=[video_story_with_thumb, deleted_story]),
        SimpleNamespace(peer=types.PeerUser(user_id=103), stories=[video_story_no_thumb, skipped_story]),
        SimpleNamespace(peer=types.PeerUser(user_id=101), stories=[photo_story]),
    ]

    client.media_bytes[id(photo_story.media)] = make_png_bytes(1080, 1920, (20, 140, 220))
    client.thumb_bytes[id(video_story_with_thumb.media)] = make_png_bytes(320, 568, (220, 90, 40))
    # Intentionally put non-image bytes on full video media_bytes to prove full video is NEVER downloaded!
    client.media_bytes[id(video_story_with_thumb.media)] = b"\x00\x00\x00\x18ftypmp42" * 50
    client.media_bytes[id(video_story_no_thumb.media)] = b"\x00\x00\x00\x18ftypmp42" * 50

    res = await tg_media_impl(ctx, chat="feed", action="sheet")
    payload, _ = _assert_sheet_result(res)

    assert payload["ok"] is True
    data = payload["data"]
    assert data["action"] == "sheet"
    assert data["source"] == "stories_feed"
    assert data["count"] == 3
    assert data["errors"] == []
    assert data["grid"]["cols"] == 2 and data["grid"]["rows"] == 2
    assert payload["meta"]["returned"] == 3
    assert payload["meta"]["scanned"] == 3
    assert payload["meta"]["truncated"] is False
    assert "next_cursor" not in payload["meta"]

    # Sorted newest-first: #1 alice photo (s:11), #2 bob video (s:22), #3 carol video no thumb (s:33)
    items = data["items"]
    assert [it["story_id"] for it in items] == [11, 22, 33]
    assert items[0]["tile"] == "#1 @alice_dev s:11"
    assert items[0]["peer_username"] == "alice_dev"
    assert items[0]["caption"] == "Morning view"
    assert items[0]["media_type"] == "photo"
    assert items[0]["views"] == 55
    assert items[0]["account"] == "main"
    assert items[0]["date"] is not None and items[0]["expire_date"] is not None

    assert items[1]["tile"] == "#2 @bob_vid s:22 [VID]"
    assert items[1]["media_type"] == "video"
    assert "placeholder" not in items[1]

    assert items[2]["tile"] == "#3 @CarolLongDispl s:33 [VID]"
    assert items[2]["peer_username"] is None
    assert items[2]["placeholder"] is True

    # Verify download_media calls: ONLY photo_story (no thumb) and video_story_with_thumb (thumb=large_th)!
    # video_story_no_thumb NEVER called download_media!
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 2
    assert dl_calls[0]["target"] is photo_story.media
    assert dl_calls[0]["thumb"] is None
    assert dl_calls[1]["target"] is video_story_with_thumb.media
    assert dl_calls[1]["thumb"] is large_th
    for call_args in dl_calls:
        assert call_args["file"] is not bytes
        assert isinstance(call_args["file"], str)

    ctx.mirror.close()


async def test_stories_feed_pagination_cursor_all_accounts_and_policy_filter(tmp_path: Path) -> None:
    _, ctx, _ = make_env(tmp_path, allowed_chats=("101", "201"))
    cli_p = FakeTelegramClient()
    cli_a = FakeTelegramClient()

    u_alice = types.User(id=101, first_name="Alice", username="alice")
    u_blocked = types.User(id=999, first_name="Secret", username="secret_peer")
    u_bob = types.User(id=201, first_name="Bob", username="bob")
    cli_p.contacts = [u_alice, u_blocked]
    cli_a.contacts = [u_bob]

    base = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
    s1 = _make_photo_story(1, dt=base + timedelta(minutes=10), caption="oldest")
    s2 = _make_photo_story(2, dt=base + timedelta(minutes=20), caption="second")
    s3 = _make_photo_story(3, dt=base + timedelta(minutes=30), caption="third")
    s4 = _make_photo_story(4, dt=base + timedelta(minutes=40), caption="fourth")
    s5 = _make_photo_story(5, dt=base + timedelta(minutes=50), caption="newest")
    s_blocked = _make_photo_story(99, dt=base + timedelta(minutes=60), caption="blocked")

    for st in (s1, s3, s5, s_blocked):
        cli_p.media_bytes[id(st.media)] = make_png_bytes(400, 400, (50, 120, 200))
    for st in (s2, s4):
        cli_a.media_bytes[id(st.media)] = make_png_bytes(400, 400, (200, 120, 50))

    cli_p.stories_feed = [
        SimpleNamespace(peer=types.PeerUser(user_id=101), stories=[s1, s3, s5]),
        SimpleNamespace(peer=types.PeerUser(user_id=999), stories=[s_blocked]),
    ]
    cli_a.stories_feed = [
        SimpleNamespace(peer=types.PeerUser(user_id=201), stories=[s2, s4]),
    ]
    ctx.pool = _MultiAccountPool({"personal": cli_p, "agency": cli_a}, default_label="personal")

    # Page 1 (limit=2, account="all")
    r1 = await tg_media_impl(ctx, chat="feed", action="sheet", account="all", limit=2)
    p1, _ = _assert_sheet_result(r1)
    assert p1["meta"]["account"] == "all"
    assert p1["meta"]["returned"] == 2
    assert p1["meta"]["scanned"] == 5  # blocked peer story excluded!
    assert p1["meta"]["truncated"] is True
    assert _decode_b64_cursor(p1["meta"]["next_cursor"]) == {"offset": 2}
    assert [(it["account"], it["story_id"]) for it in p1["data"]["items"]] == [
        ("personal", 5),
        ("agency", 4),
    ]

    # Page 2 via cursor + account="*"
    r2 = await tg_media_impl(
        ctx,
        chat="stories_feed",
        action="sheet",
        account="*",
        limit=2,
        cursor=p1["meta"]["next_cursor"],
    )
    p2, _ = _assert_sheet_result(r2)
    assert p2["meta"]["returned"] == 2
    assert p2["meta"]["scanned"] == 5
    assert p2["meta"]["truncated"] is True
    assert _decode_b64_cursor(p2["meta"]["next_cursor"]) == {"offset": 4}
    assert [(it["account"], it["story_id"]) for it in p2["data"]["items"]] == [
        ("personal", 3),
        ("agency", 2),
    ]

    # Page 3 (final page)
    r3 = await tg_media_impl(
        ctx,
        chat="feed",
        action="sheet",
        account="all",
        limit=2,
        cursor=p2["meta"]["next_cursor"],
    )
    p3, _ = _assert_sheet_result(r3)
    assert p3["meta"]["returned"] == 1
    assert p3["meta"]["scanned"] == 5
    assert p3["meta"]["truncated"] is False
    assert "next_cursor" not in p3["meta"]
    assert [(it["account"], it["story_id"]) for it in p3["data"]["items"]] == [("personal", 1)]

    # action="info" returns JSON string without downloading media
    dl_count_before = len([c for c in cli_p.calls if c[0] == "download_media"]) + len(
        [c for c in cli_a.calls if c[0] == "download_media"]
    )
    info_raw = await tg_media_impl(ctx, chat="stories_feed", action="info", account="all", limit=3)
    assert isinstance(info_raw, str)
    info_json = json.loads(info_raw)
    assert info_json["ok"] is True
    assert info_json["data"]["action"] == "info"
    assert info_json["data"]["source"] == "stories_feed"
    assert [it["story_id"] for it in info_json["data"]["items"]] == [5, 4, 3]
    assert info_json["meta"]["returned"] == 3
    assert info_json["meta"]["scanned"] == 5
    assert info_json["meta"]["truncated"] is True
    assert _decode_b64_cursor(info_json["meta"]["next_cursor"]) == {"offset": 3}
    dl_count_after = len([c for c in cli_p.calls if c[0] == "download_media"]) + len(
        [c for c in cli_a.calls if c[0] == "download_media"]
    )
    assert dl_count_after == dl_count_before

    # Invalid action and invalid cursor fail fast
    with pytest.raises(GramgrepError) as exc_act:
        await tg_media_impl(ctx, chat="feed", action="view")
    assert exc_act.value.code == "INVALID_ARGUMENT"

    with pytest.raises(GramgrepError) as exc_cur:
        await tg_media_impl(ctx, chat="feed", action="info", cursor="not-valid-b64!!!")
    assert exc_cur.value.code == "INVALID_CURSOR"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 3. Chat photos-by-date contact sheet + cursor pagination + General topic 1
# ---------------------------------------------------------------------------


async def test_chat_photos_by_date_sheet_pagination_and_general_topic_1(tmp_path: Path) -> None:
    chan = types.Channel(
        id=710,
        title="Receipts Forum",
        username="receipts_forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    _, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:1",))
    client.entities[cid] = chan
    sender_alice = types.User(id=101, first_name="Alice")
    sender_bob = types.User(id=102, first_name="Bob")

    # Mix of dates, General topic (plain + non-forum reply), topic 20, and non-photo message
    msgs = [
        SimpleNamespace(
            id=10,
            chat_id=cid,
            date=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),  # before from_date
            sender=sender_alice,
            raw_text="too old",
            reply_to=None,
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=20,
            chat_id=cid,
            date=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),  # General plain (in range)
            sender=sender_alice,
            raw_text="Receipt Dec 5",
            reply_to=None,
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=25,
            chat_id=cid,
            date=datetime(2026, 12, 6, 14, 0, tzinfo=UTC),  # Non-photo text (excluded)
            sender=sender_alice,
            raw_text="Just text",
            reply_to=None,
            media=None,
        ),
        SimpleNamespace(
            id=30,
            chat_id=cid,
            date=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),  # Topic 20 photo (excluded by topic_id=1)
            sender=sender_bob,
            raw_text="Topic 20 photo",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=40,
            chat_id=cid,
            date=datetime(2026, 12, 8, 18, 0, tzinfo=UTC),  # General reply (in range)
            sender=sender_bob,
            raw_text="Receipt Dec 8",
            reply_to=types.MessageReplyHeader(forum_topic=False, reply_to_msg_id=20),
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=50,
            chat_id=cid,
            date=datetime(2026, 12, 10, 23, 30, tzinfo=UTC),  # End of to_date day (in range)
            sender=sender_alice,
            raw_text="Receipt Dec 10",
            reply_to=None,
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=60,
            chat_id=cid,
            date=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),  # After to_date
            sender=sender_bob,
            raw_text="too new",
            reply_to=None,
            media=types.MessageMediaPhoto(),
        ),
    ]
    client.messages_by_chat[cid] = msgs
    for mid in (10, 20, 30, 40, 50, 60):
        client.media_bytes[mid] = make_png_bytes(1200, 900, (30, 80, mid * 3))

    # Page 1: limit=2 -> returns #50 (12-10) and #40 (12-08) with next_cursor={"max_id": 40}
    r1 = await tg_media_impl(
        ctx,
        chat=cid,
        action="sheet",
        from_date="2026-12-05",
        to_date="2026-12-10",
        topic_id=1,
        limit=2,
    )
    p1, _ = _assert_sheet_result(r1)
    assert p1["ok"] is True
    assert p1["data"]["action"] == "sheet"
    assert p1["data"]["source"] == "chat_photos"
    assert p1["data"]["chat_id"] == cid
    assert p1["meta"]["returned"] == 2
    assert p1["meta"]["truncated"] is True
    assert _decode_b64_cursor(p1["meta"]["next_cursor"]) == {"max_id": 40}

    items1 = p1["data"]["items"]
    assert [(it["tile"], it["msg_id"], it["sender"], it["topic_id"]) for it in items1] == [
        ("#50 12-10", 50, "Alice", 1),
        ("#40 12-08", 40, "Bob", 1),
    ]
    assert items1[0]["caption"] == "Receipt Dec 10"

    # Verify iter_messages was called with InputMessagesFilterPhotos and WITHOUT reply_to=1!
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_messages"]
    assert len(iter_calls) == 1
    assert iter_calls[0]["filter"] is types.InputMessagesFilterPhotos
    assert iter_calls[0]["reply_to"] is None

    # Page 2 using cursor -> returns #20 (12-05) and stops at #10 (before from_date) -> truncated=False!
    r2 = await tg_media_impl(
        ctx,
        chat=cid,
        action="sheet",
        from_date="2026-12-05",
        to_date="2026-12-10",
        topic_id=1,
        limit=2,
        cursor=p1["meta"]["next_cursor"],
    )
    p2, _ = _assert_sheet_result(r2)
    assert p2["meta"]["returned"] == 1
    assert p2["meta"]["truncated"] is False
    assert "next_cursor" not in p2["meta"]
    assert [(it["tile"], it["msg_id"], it["topic_id"]) for it in p2["data"]["items"]] == [
        ("#20 12-05", 20, 1),
    ]

    # Disallowed topic_id=20 fails policy check BEFORE consuming a FloodGate slot
    snap_before = ctx.floodgate.snapshot("main", "media").remaining
    with pytest.raises(GramgrepError) as exc_denied:
        await tg_media_impl(ctx, chat=cid, action="sheet", from_date="2026-12-05", topic_id=20)
    assert exc_denied.value.code == "TOPIC_ACCESS_DENIED"
    assert ctx.floodgate.snapshot("main", "media").remaining == snap_before

    # Guardrail preserved: action="sheet" without target/date/feed still raises INVALID_ARGUMENT
    with pytest.raises(GramgrepError) as exc_guard:
        await tg_media_impl(ctx, chat=cid, action="sheet")
    assert exc_guard.value.code == "INVALID_ARGUMENT"
    assert "msg_ids" in exc_guard.value.message
    assert ctx.floodgate.snapshot("main", "media").remaining == snap_before

    # Invalid date fails fast before FloodGate
    with pytest.raises(GramgrepError) as exc_date:
        await tg_media_impl(ctx, chat=cid, action="sheet", from_date="not-a-date", topic_id=1)
    assert exc_date.value.code == "INVALID_DATE"
    assert ctx.floodgate.snapshot("main", "media").remaining == snap_before

    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 4. Multi-peer targets batching: sheet, transcribe, and info
# ---------------------------------------------------------------------------


async def test_targets_sheet_multi_peer_stories_avatars_policy_and_flood_wait(tmp_path: Path) -> None:
    _, ctx, _ = make_env(tmp_path)
    cli_p = FakeTelegramClient()
    cli_a = FakeTelegramClient()

    alice = types.User(id=101, first_name="Alice", username="alice")
    bob = types.User(id=202, first_name="Bob", username="bob")
    carol = types.User(id=303, first_name="Carol", username="carol")
    cli_p.entities[101] = alice
    cli_p.entities[202] = bob
    cli_a.entities[303] = carol

    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    photo_msg = SimpleNamespace(
        id=10,
        chat_id=101,
        date=t0,
        raw_text="Invoice photo",
        media=types.MessageMediaPhoto(),
    )
    cli_p.messages_by_chat[101] = [photo_msg]
    cli_p.media_bytes[10] = make_png_bytes(1400, 1000, (15, 160, 90))

    vid_thumb = types.PhotoSize(type="x", w=320, h=568, size=12_000)
    vid_story = _make_video_story(501, dt=t0, caption="Bob demo", thumbs=[vid_thumb])
    no_thumb_story = _make_video_story(502, dt=t0, caption="No thumb", thumbs=[])
    cli_p.stories_by_id[(202, 501)] = vid_story
    cli_p.stories_by_id[(202, 502)] = no_thumb_story
    cli_p.thumb_bytes[id(vid_story.media)] = make_png_bytes(320, 568, (200, 100, 40))

    static_av = types.PhotoSize(type="c", w=640, h=640, size=24_000)
    video_avatar = types.Photo(
        id=9001,
        access_hash=0,
        file_reference=b"",
        date=t0,
        sizes=[static_av],
        dc_id=2,
        video_sizes=[types.VideoSize(type="u", w=640, h=640, size=200_000)],
    )
    cli_a.profile_photos[303] = [video_avatar]
    cli_a.thumb_bytes[9001] = make_png_bytes(640, 640, (90, 90, 210))

    ctx.pool = _MultiAccountPool({"personal": cli_p, "agency": cli_a}, default_label="personal")

    res = await tg_media_impl(
        ctx,
        action="sheet",
        targets=[
            {"chat": 101, "msg_id": 10, "account": "personal"},
            {"chat": 202, "story_id": 501, "account": "personal"},
            {"chat": 303, "profile_photo_index": 0, "account": "agency"},
            {"chat": 202, "story_id": 502, "account": "personal"},
        ],
    )
    payload, _ = _assert_sheet_result(res)
    assert payload["ok"] is True
    assert payload["meta"]["account"] == "multi"
    assert payload["meta"]["returned"] == 4
    assert payload["meta"]["scanned"] == 4
    assert payload["meta"]["truncated"] is False
    items = payload["data"]["items"]
    assert [it["tile"] for it in items] == [
        "#1 @alice m:10",
        "#2 @bob s:501 [VID]",
        "#3 @carol av:0",
        "#4 @bob s:502 [VID]",
    ]
    assert items[2]["account"] == "agency"
    assert items[3]["placeholder"] is True

    # Verify video avatar used static thumb and video story used vid_thumb, never file=bytes
    all_dl = [c[1] for c in cli_p.calls if c[0] == "download_media"] + [
        c[1] for c in cli_a.calls if c[0] == "download_media"
    ]
    assert len(all_dl) == 3  # no_thumb_story never called download_media!
    assert all_dl[1]["thumb"] is vid_thumb
    assert all_dl[2]["thumb"] is static_av
    for dl in all_dl:
        assert dl["file"] is not bytes and isinstance(dl["file"], str)

    # FloodWait mid-batch stops immediately and records in FloodGate!
    dl_attempts = 0

    async def flood_on_second(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        nonlocal dl_attempts
        dl_attempts += 1
        if dl_attempts == 2:
            err = tl_errors.FloodWaitError(request=None, capture=35)
            err.seconds = 35
            raise err
        p = Path(str(file))
        p.write_bytes(make_png_bytes(400, 400))
        return str(p)

    cli_p.download_media = flood_on_second  # type: ignore[method-assign]
    with pytest.raises(GramgrepError) as exc_fw:
        await tg_media_impl(
            ctx,
            action="sheet",
            targets=[
                {"chat": 101, "msg_id": 10, "account": "personal"},
                {"chat": 202, "story_id": 501, "account": "personal"},
                {"chat": 303, "profile_photo_index": 0, "account": "agency"},
            ],
        )
    assert exc_fw.value.code == "FLOOD_WAIT"
    assert dl_attempts == 2
    assert ctx.floodgate.snapshot("personal", "media").flood_wait_until is not None

    # 16-item cap on targets sheet (18 targets -> 16 returned, truncated=True)
    ctx.floodgate = FloodGate()
    cli_cap = FakeTelegramClient()
    cli_cap.entities[101] = alice
    cli_cap.messages_by_chat[101] = [
        SimpleNamespace(id=i, chat_id=101, date=t0, raw_text="", media=types.MessageMediaPhoto())
        for i in range(1, 19)
    ]
    for i in range(1, 19):
        cli_cap.media_bytes[i] = make_png_bytes(320, 320, (i * 10, 80, 140))
    ctx.pool = _MultiAccountPool({"personal": cli_cap}, default_label="personal")
    r_cap = await tg_media_impl(
        ctx,
        action="sheet",
        targets=[{"chat": 101, "msg_id": i, "account": "personal"} for i in range(1, 19)],
    )
    p_cap, _ = _assert_sheet_result(r_cap)
    assert p_cap["meta"]["returned"] == 16
    assert p_cap["meta"]["scanned"] == 18
    assert p_cap["meta"]["truncated"] is True
    assert p_cap["data"]["grid"]["cols"] == 4 and p_cap["data"]["grid"]["rows"] == 4
    ctx.mirror.close()


async def test_targets_transcribe_cache_hit_and_floodgate_partial_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    for uid, name in ((101, "Alice"), (102, "Bob"), (103, "Carol"), (104, "Dave")):
        client.entities[uid] = types.User(id=uid, first_name=name)

    v1 = _make_doc_msg(
        1,
        101,
        mime_type="audio/ogg",
        size=512,
        extra_attrs=[types.DocumentAttributeAudio(duration=4.0, voice=True)],
    )
    v2 = _make_doc_msg(
        2,
        102,
        mime_type="video/mp4",
        size=1024,
        extra_attrs=[types.DocumentAttributeVideo(duration=6, w=320, h=320, round_message=True)],
    )
    v3 = _make_doc_msg(
        3,
        103,
        mime_type="audio/ogg",
        size=512,
        extra_attrs=[types.DocumentAttributeAudio(duration=5.0, voice=True)],
    )
    v4 = _make_doc_msg(
        4,
        104,
        mime_type="audio/ogg",
        size=512,
        extra_attrs=[types.DocumentAttributeAudio(duration=5.0, voice=True)],
    )
    client.messages_by_chat[101] = [v1]
    client.messages_by_chat[102] = [v2]
    client.messages_by_chat[103] = [v3]
    client.messages_by_chat[104] = [v4]
    client.media_bytes[2] = b"mp4-round-video-note"
    _fake_track(monkeypatch)
    client.media_bytes[3] = b"ogg-voice-3"
    client.media_bytes[4] = b"ogg-voice-4"

    # Pre-cache target 0 in SQLite!
    ctx.mirror.save_transcript("main", 101, 1, "whisper-1", "Cached note from Alice")

    # Configure tight FloodGate: only 1 live "media" slot allowed!
    ctx.floodgate = FloodGate({"media": RateLimitSpec(max_calls=1, window_sec=60.0)})

    stt_calls = 0

    class FakeSTT:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeSTT:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal stt_calls
            stt_calls += 1
            file_handle = kwargs["files"]["file"][1]
            assert hasattr(file_handle, "read") and not isinstance(file_handle, (bytes, bytearray))
            return httpx.Response(200, json={"text": f"Live transcript #{stt_calls}"})

    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", FakeSTT)

    raw = await tg_media_impl(
        ctx,
        action="transcribe",
        targets=[
            {"chat": 101, "msg_id": 1},  # cached -> 0 FloodGate slots!
            {"chat": 102, "msg_id": 2},  # live -> uses the 1 FloodGate slot!
            {"chat": 103, "msg_id": 3},  # hits RATE_LIMITED -> stops cleanly!
            {"chat": 104, "msg_id": 4},  # skipped after rate limit
        ],
    )
    assert isinstance(raw, str)
    res = json.loads(raw)
    assert res["ok"] is True
    assert res["meta"]["returned"] == 2
    assert res["meta"]["scanned"] == 4
    assert res["meta"]["truncated"] is True
    assert res["data"]["action"] == "transcribe"
    assert res["data"]["source"] == "targets"
    assert res["data"]["rate_limited_remaining"] == 2
    assert res["data"]["rate_limit_error"]["code"] == "RATE_LIMITED"
    assert stt_calls == 1

    items = res["data"]["items"]
    assert len(items) == 2
    assert items[0]["chat_id"] == 101 and items[0]["msg_id"] == 1
    assert items[0]["cached"] is True and items[0]["transcript"] == "Cached note from Alice"
    assert items[1]["chat_id"] == 102 and items[1]["msg_id"] == 2
    assert items[1]["cached"] is False and items[1]["transcript"] == "Live transcript #1"
    assert items[1]["duration"] == 6.0

    # Verify zero file=bytes on download_media and only msg 2 was downloaded
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 1
    assert dl_calls[0]["target"].id == 2
    assert dl_calls[0]["file"] is not bytes and isinstance(dl_calls[0]["file"], str)

    # Also verify Telegram FloodWaitError mid-batch records FloodWait and returns partial transcripts!
    ctx.floodgate = FloodGate()

    async def flood_on_v3(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        err = tl_errors.FloodWaitError(request=None, capture=45)
        err.seconds = 45
        raise err

    client.download_media = flood_on_v3  # type: ignore[method-assign]
    raw_fw = await tg_media_impl(
        ctx,
        action="transcribe",
        targets=[
            {"chat": 101, "msg_id": 1},  # cached
            {"chat": 102, "msg_id": 2},  # now cached from previous run!
            {"chat": 103, "msg_id": 3},  # triggers FloodWaitError
            {"chat": 104, "msg_id": 4},
        ],
    )
    assert isinstance(raw_fw, str)
    res_fw = json.loads(raw_fw)
    assert res_fw["ok"] is True
    assert len(res_fw["data"]["items"]) == 2
    assert all(it["cached"] is True for it in res_fw["data"]["items"])
    assert res_fw["data"]["rate_limited_remaining"] == 2
    assert res_fw["data"]["rate_limit_error"]["code"] == "FLOOD_WAIT"
    assert res_fw["meta"]["truncated"] is True
    assert ctx.floodgate.snapshot("main", "media").flood_wait_until is not None

    # Verify 10-target cap on transcribe
    for i in range(1, 13):
        ctx.mirror.save_transcript("main", 101, 100 + i, "whisper-1", f"Cached #{i}")
    raw_cap = await tg_media_impl(
        ctx,
        action="transcribe",
        targets=[{"chat": 101, "msg_id": 100 + i} for i in range(1, 13)],
    )
    res_cap = json.loads(raw_cap if isinstance(raw_cap, str) else "")
    assert res_cap["meta"]["returned"] == 10
    assert res_cap["meta"]["scanned"] == 12
    assert res_cap["meta"]["truncated"] is True
    assert res_cap["data"]["rate_limited_remaining"] == 0

    ctx.mirror.close()


async def test_targets_info_batch_multi_peer_cap_policy_and_floodgate(tmp_path: Path) -> None:
    _, ctx, client = make_env(tmp_path)
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

    # Create 35 distinct chats with 1 photo each -> verifies 30-item cap works under default FloodGate!
    targets_35: list[dict[str, Any]] = []
    for i in range(35):
        cid = 1000 + i
        client.entities[cid] = types.User(id=cid, first_name=f"User{i}", username=f"user_{i}")
        client.messages_by_chat[cid] = [
            SimpleNamespace(
                id=1,
                chat_id=cid,
                date=t0,
                raw_text=f"cap {i}",
                media=types.MessageMediaPhoto(),
            )
        ]
        targets_35.append({"chat": cid, "msg_id": 1})

    raw = await tg_media_impl(ctx, action="info", targets=targets_35)
    assert isinstance(raw, str)
    res = json.loads(raw)
    assert res["ok"] is True
    assert res["data"]["action"] == "info"
    assert res["data"]["source"] == "targets"
    assert res["data"]["count"] == 30
    assert res["meta"]["returned"] == 30
    assert res["meta"]["scanned"] == 35
    assert res["meta"]["truncated"] is True
    assert [c for c in client.calls if c[0] == "download_media"] == []

    # Mixed messages, stories, avatars, and missing target error in one batch
    ctx.floodgate = FloodGate()
    client.stories_by_id[(1000, 77)] = _make_photo_story(77, dt=t0, caption="Story info")
    client.profile_photos[1001] = [
        types.Photo(
            id=8001,
            access_hash=0,
            file_reference=b"",
            date=t0,
            sizes=[types.PhotoSize(type="c", w=640, h=640, size=10_000)],
            dc_id=2,
        )
    ]
    raw_mix = await tg_media_impl(
        ctx,
        action="info",
        targets=[
            {"chat": 1000, "msg_id": 1},
            {"chat": 1000, "story_id": 77},
            {"chat": 1001, "profile_photo_index": 0},
            {"chat": 1002, "msg_id": 999},  # missing -> goes into errors
        ],
    )
    res_mix = json.loads(raw_mix if isinstance(raw_mix, str) else "")
    assert res_mix["ok"] is True
    assert [it["target_type"] for it in res_mix["data"]["items"]] == [
        "message",
        "story",
        "profile_photo",
    ]
    assert len(res_mix["data"]["errors"]) == 1
    assert res_mix["data"]["errors"][0]["code"] == "MESSAGE_NOT_FOUND"

    # FloodWait on "media" blocks info batch cleanly
    ctx.floodgate.record_flood_wait("main", "media", 60.0)
    with pytest.raises(GramgrepError) as exc_rl:
        await tg_media_impl(ctx, action="info", targets=[{"chat": 1000, "msg_id": 1}])
    assert exc_rl.value.code == "RATE_LIMITED"
    ctx.mirror.close()

    # Policy check blocks disallowed chat across sheet, info, and even cached transcribe!
    _, ctx_pol, cli_pol = make_env(tmp_path / "pol", allowed_chats=("101",))
    cli_pol.entities[101] = types.User(id=101, first_name="Allowed")
    cli_pol.entities[999] = types.User(id=999, first_name="Denied")
    cli_pol.messages_by_chat[101] = [
        SimpleNamespace(id=1, chat_id=101, date=t0, raw_text="", media=types.MessageMediaPhoto())
    ]
    cli_pol.messages_by_chat[999] = [
        SimpleNamespace(id=1, chat_id=999, date=t0, raw_text="", media=types.MessageMediaPhoto())
    ]
    cli_pol.media_bytes[1] = make_png_bytes(400, 400)
    ctx_pol.mirror.save_transcript("main", 999, 1, "whisper-1", "Secret transcript")

    for act in ("info", "sheet", "transcribe"):
        with pytest.raises(GramgrepError) as exc_pol:
            await tg_media_impl(
                ctx_pol,
                action=act,
                targets=[{"chat": 101, "msg_id": 1}, {"chat": 999, "msg_id": 1}],
            )
        assert exc_pol.value.code == "CHAT_ACCESS_DENIED"
    ctx_pol.mirror.close()


# ---------------------------------------------------------------------------
# 5. RAM-safe one-by-one tile lifecycle & zero file=bytes across all batch modes
# ---------------------------------------------------------------------------


async def test_batching_zero_file_eq_bytes_and_ram_safe_tile_resizing_and_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice", username="alice")
    bob = types.User(id=102, first_name="Bob", username="bob")
    client.entities[101] = alice
    client.entities[102] = bob
    client.contacts = [alice, bob]

    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    large_png_1 = make_png_bytes(1800, 1200, (10, 50, 190))
    large_png_2 = make_png_bytes(1600, 1400, (190, 50, 10))

    # Setup stories feed, chat photos, and targets
    st1 = _make_photo_story(1, dt=t0 + timedelta(minutes=2))
    st2 = _make_photo_story(2, dt=t0 + timedelta(minutes=1))
    client.stories_feed = [
        SimpleNamespace(peer=types.PeerUser(user_id=101), stories=[st1]),
        SimpleNamespace(peer=types.PeerUser(user_id=102), stories=[st2]),
    ]
    client.media_bytes[id(st1.media)] = large_png_1
    client.media_bytes[id(st2.media)] = large_png_2

    client.messages_by_chat[101] = [
        SimpleNamespace(id=11, chat_id=101, date=t0, raw_text="", media=types.MessageMediaPhoto()),
        SimpleNamespace(
            id=12, chat_id=101, date=t0 + timedelta(minutes=5), raw_text="", media=types.MessageMediaPhoto()
        ),
    ]
    client.messages_by_chat[102] = [
        SimpleNamespace(id=21, chat_id=102, date=t0, raw_text="", media=types.MessageMediaPhoto()),
    ]
    client.media_bytes[11] = large_png_1
    client.media_bytes[12] = large_png_2
    client.media_bytes[21] = large_png_1

    prev_paths: list[Path] = []
    orig_download = client.download_media

    async def strict_download(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        # Must NEVER pass file=bytes!
        assert file is not bytes
        assert isinstance(file, str)
        # Previous temp file MUST already be cleaned up before downloading next item!
        for prev in prev_paths:
            assert not prev.exists(), f"Temp file {prev} leaked across sheet items!"
        res = await orig_download(target, file=file, thumb=thumb, **kwargs)
        if isinstance(res, str):
            prev_paths.append(Path(res))
        return res

    client.download_media = strict_download  # type: ignore[method-assign]

    all_captured_tiles: list[PILImage.Image] = []
    orig_build = media_tools._build_contact_sheet

    def spy_build(tiles: list[tuple[str, Any]], **kwargs: Any) -> tuple[bytes, int, int]:
        for _, img in tiles:
            assert isinstance(img, PILImage.Image)
            assert img.mode == "RGB"
            assert img.width <= 320 and img.height <= 320
            all_captured_tiles.append(img)
        return orig_build(tiles, **kwargs)

    monkeypatch.setattr(media_tools, "_build_contact_sheet", spy_build)

    # 1) Stories feed sheet
    r_feed = await tg_media_impl(ctx, chat="feed", action="sheet")
    _assert_sheet_result(r_feed)

    # 2) Chat photos-by-date sheet
    r_photos = await tg_media_impl(
        ctx, chat=101, from_date="2026-12-14", to_date="2026-12-14", action="sheet"
    )
    _assert_sheet_result(r_photos)

    # 3) Multi-peer targets sheet
    r_targets = await tg_media_impl(
        ctx,
        action="sheet",
        targets=[{"chat": 101, "msg_id": 11}, {"chat": 102, "msg_id": 21}],
    )
    _assert_sheet_result(r_targets)

    # All 6 downscaled tiles were <= 320x320 RGB and closed immediately after each call!
    assert len(all_captured_tiles) == 6
    for tile in all_captured_tiles:
        with pytest.raises(ValueError):
            tile.getpixel((0, 0))
    for p in prev_paths:
        assert not p.exists()
    ctx.mirror.close()


async def test_targets_topic_allowlist_enforced_across_sheet_info_and_cached_transcribe(
    tmp_path: Path,
) -> None:
    chan = types.Channel(
        id=920,
        title="Scoped Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    _, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = chan
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

    ok_msg = SimpleNamespace(
        id=1,
        chat_id=cid,
        date=t0,
        raw_text="topic 10",
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=10),
        media=types.MessageMediaPhoto(),
    )
    bad_msg = SimpleNamespace(
        id=2,
        chat_id=cid,
        date=t0,
        raw_text="topic 20",
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
        media=types.MessageMediaPhoto(),
    )
    client.messages_by_chat[cid] = [ok_msg, bad_msg]
    client.media_bytes[1] = make_png_bytes(320, 320)
    client.media_bytes[2] = make_png_bytes(320, 320)
    ctx.mirror.save_transcript("main", cid, 1, "whisper-1", "Allowed transcript")
    ctx.mirror.save_transcript("main", cid, 2, "whisper-1", "Secret topic 20 transcript")

    for act in ("info", "sheet", "transcribe"):
        with pytest.raises(GramgrepError) as exc_topic:
            await tg_media_impl(
                ctx,
                action=act,
                targets=[{"chat": cid, "msg_id": 1}, {"chat": cid, "msg_id": 2}],
            )
        assert exc_topic.value.code == "TOPIC_ACCESS_DENIED"
    ctx.mirror.close()


async def test_chat_photos_by_date_non_general_topic_search_and_fallback(tmp_path: Path) -> None:
    chan = types.Channel(
        id=921,
        title="Ops Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    _, ctx, client = make_env(tmp_path)
    client.entities[cid] = chan
    alice = types.User(id=101, first_name="Alice")

    m_topic20 = SimpleNamespace(
        id=201,
        chat_id=cid,
        date=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
        sender=alice,
        raw_text="Deploy screenshot",
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
        media=types.MessageMediaPhoto(),
    )
    m_topic1 = SimpleNamespace(
        id=202,
        chat_id=cid,
        date=datetime(2026, 12, 9, 11, 0, tzinfo=UTC),
        sender=alice,
        raw_text="General photo",
        reply_to=None,
        media=types.MessageMediaPhoto(),
    )
    client.messages_by_chat[cid] = [m_topic20, m_topic1]
    client.media_bytes[201] = make_png_bytes(400, 400, (10, 180, 120))
    client.media_bytes[202] = make_png_bytes(400, 400, (180, 10, 120))

    # 1) FakeTelegramClient (no SearchRequest handler) falls back to iter_messages(reply_to=20)
    r_fb = await tg_media_impl(
        ctx,
        chat=cid,
        action="sheet",
        from_date="2026-12-08",
        to_date="2026-12-10",
        topic_id=20,
    )
    p_fb, _ = _assert_sheet_result(r_fb)
    assert [(it["msg_id"], it["topic_id"], it["tile"]) for it in p_fb["data"]["items"]] == [
        (201, 20, "#201 12-09")
    ]

    # 2) Client implementing messages.SearchRequest uses top_msg_id=20 directly
    class SearchCapableClient(FakeTelegramClient):
        def __init__(self) -> None:
            super().__init__()
            self.search_reqs: list[Any] = []

        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.messages.SearchRequest):
                self.search_reqs.append(req)
                return types.messages.Messages(
                    messages=[m_topic20],
                    topics=[],
                    chats=[chan],
                    users=[alice],
                )
            return await super().__call__(req)

    s_cli = SearchCapableClient()
    s_cli.entities[cid] = chan
    s_cli.media_bytes[201] = make_png_bytes(400, 400, (40, 160, 220))
    ctx.pool.client = s_cli

    r_tl = await tg_media_impl(
        ctx,
        chat=cid,
        action="sheet",
        from_date="2026-12-08",
        to_date="2026-12-10",
        topic_id=20,
    )
    p_tl, _ = _assert_sheet_result(r_tl)
    assert len(s_cli.search_reqs) == 1
    assert s_cli.search_reqs[0].top_msg_id == 20
    assert isinstance(s_cli.search_reqs[0].filter, types.InputMessagesFilterPhotos)
    assert [(it["msg_id"], it["topic_id"]) for it in p_tl["data"]["items"]] == [(201, 20)]
    ctx.mirror.close()
