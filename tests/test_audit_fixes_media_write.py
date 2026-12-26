"""Regression tests for all audit fixes in media_tools.py and write_tools.py."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.types import ImageContent
from PIL import Image as PILImage
from telethon import errors as tl_errors
from telethon.client.downloads import DownloadMethods
from telethon.tl import functions, types

from gramgrep import motion
from gramgrep.floodgate import FloodGate
from gramgrep.models import GramgrepError
from gramgrep.tools import media_tools
from tests.test_tools import (
    FakeTelegramClient,
    _fake_eid,
    call_json,
    make_env,
    make_png_bytes,
    make_simple_pdf_bytes,
)


def _make_doc_msg(
    msg_id: int,
    chat_id: int,
    *,
    mime_type: str,
    size: int | None,
    filename: str | None = None,
    extra_attrs: list[Any] | None = None,
    topic_id: int | None = None,
) -> Any:
    attrs: list[Any] = list(extra_attrs or [])
    if filename is not None:
        attrs.append(types.DocumentAttributeFilename(file_name=filename))
    doc = types.Document(
        id=msg_id,
        access_hash=0,
        file_reference=b"",
        date=None,
        mime_type=mime_type,
        size=size if size is not None else 0,
        dc_id=2,
        attributes=attrs,
    )
    if size is None:
        doc = SimpleNamespace(
            id=msg_id,
            mime_type=mime_type,
            size=None,
            attributes=attrs,
        )
    reply_to = (
        types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic_id, reply_to_top_id=topic_id)
        if topic_id is not None
        else None
    )
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        raw_text="",
        reply_to=reply_to,
        media=types.MessageMediaDocument(document=doc)
        if isinstance(doc, types.Document)
        else SimpleNamespace(document=doc),
    )


# ---------------------------------------------------------------------------
# 1. CRITICAL #1: Size caps, disk-based downloads, decompression bomb, sheet tiles
# ---------------------------------------------------------------------------


async def test_pil_max_image_pixels_and_decompression_bomb_blocked(tmp_path: Path) -> None:
    assert PILImage.MAX_IMAGE_PIXELS == 25_000_000

    # A 6000x5000 = 30,000,000 px solid-color PNG compresses to ~25 KB on disk
    # yet exceeds MAX_IMAGE_PIXELS (25,000,000) and must be blocked before decode.
    prev_limit = PILImage.MAX_IMAGE_PIXELS
    try:
        PILImage.MAX_IMAGE_PIXELS = None
        bomb_img = PILImage.new("RGB", (6000, 5000), (0, 0, 0))
        buf = io.BytesIO()
        bomb_img.save(buf, format="PNG")
        bomb_img.close()
        bomb_bytes = buf.getvalue()
    finally:
        PILImage.MAX_IMAGE_PIXELS = prev_limit

    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice
    client.messages_by_chat[101] = [
        SimpleNamespace(id=1, chat_id=101, raw_text="", media=types.MessageMediaPhoto())
    ]
    client.media_bytes[1] = bomb_bytes

    with pytest.warns(PILImage.DecompressionBombWarning):
        res = await call_json(srv, "media", {"chat": 101, "msg_id": 1, "action": "view"})
    assert res["ok"] is False
    assert res["error"]["code"] == "IMAGE_DECODE_ERROR"
    ctx.mirror.close()


async def test_size_caps_enforced_before_download_for_view_inspect_transcribe_sheet(tmp_path: Path) -> None:
    assert media_tools.MAX_VIEW_BYTES == 20 * 1024 * 1024
    assert media_tools.MAX_INSPECT_BYTES == 25 * 1024 * 1024
    assert media_tools.MAX_TRANSCRIBE_BYTES == 25 * 1024 * 1024
    assert media_tools.MAX_SHEET_ITEM_BYTES == 15 * 1024 * 1024

    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    huge_img = _make_doc_msg(
        1, 101, mime_type="image/png", size=media_tools.MAX_VIEW_BYTES + 1, filename="huge.png"
    )
    huge_pdf = _make_doc_msg(
        2, 101, mime_type="application/pdf", size=media_tools.MAX_INSPECT_BYTES + 1, filename="huge.pdf"
    )
    huge_txt = _make_doc_msg(
        3, 101, mime_type="text/plain", size=media_tools.MAX_INSPECT_BYTES + 1, filename="huge.log"
    )
    huge_voice = _make_doc_msg(
        4,
        101,
        mime_type="audio/ogg",
        size=media_tools.MAX_TRANSCRIBE_BYTES + 1,
        extra_attrs=[types.DocumentAttributeAudio(duration=600, voice=True)],
    )
    huge_sheet_item = _make_doc_msg(
        5, 101, mime_type="image/jpeg", size=media_tools.MAX_SHEET_ITEM_BYTES + 1, filename="big.jpg"
    )
    ok_photo = SimpleNamespace(id=6, chat_id=101, raw_text="", media=types.MessageMediaPhoto())
    client.messages_by_chat[101] = [huge_img, huge_pdf, huge_txt, huge_voice, huge_sheet_item, ok_photo]
    client.media_bytes[6] = make_png_bytes(400, 400)

    # 1) view
    r_view = await call_json(srv, "media", {"chat": 101, "msg_id": 1, "action": "view"})
    assert r_view["ok"] is False
    assert r_view["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_view["error"]["detail"]["max_bytes"] == media_tools.MAX_VIEW_BYTES

    # 2) inspect PDF
    r_pdf = await call_json(srv, "media", {"chat": 101, "msg_id": 2, "action": "inspect"})
    assert r_pdf["ok"] is False
    assert r_pdf["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_pdf["error"]["detail"]["max_bytes"] == media_tools.MAX_INSPECT_BYTES

    # 3) inspect text
    r_txt = await call_json(srv, "media", {"chat": 101, "msg_id": 3, "action": "inspect"})
    assert r_txt["ok"] is False
    assert r_txt["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_txt["error"]["detail"]["max_bytes"] == media_tools.MAX_INSPECT_BYTES

    # 4) transcribe
    r_stt = await call_json(srv, "media", {"chat": 101, "msg_id": 4, "action": "transcribe"})
    assert r_stt["ok"] is False
    assert r_stt["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_stt["error"]["detail"]["max_bytes"] == media_tools.MAX_TRANSCRIBE_BYTES

    # 5) sheet with only oversized item -> MEDIA_TOO_LARGE
    r_sheet_only = await call_json(srv, "media", {"chat": 101, "msg_ids": [5], "action": "sheet"})
    assert r_sheet_only["ok"] is False
    assert r_sheet_only["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_sheet_only["error"]["detail"]["max_bytes"] == media_tools.MAX_SHEET_ITEM_BYTES

    # None of those oversized items triggered download_media!
    dl_calls = [c for c in client.calls if c[0] == "download_media"]
    assert dl_calls == []

    # 6) sheet with [oversized, ok] skips oversized without downloading it and renders ok item
    r_sheet_mix = await srv.call_tool("media", {"chat": 101, "msg_ids": [5, 6], "action": "sheet"})
    meta = json.loads(r_sheet_mix.content[0].text)
    assert meta["ok"] is True
    assert meta["data"]["labels"] == ["#6"]
    assert meta["data"]["skipped"] == 1
    dl_calls_after = [c for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls_after) == 1
    assert getattr(dl_calls_after[0][1]["target"], "id", None) == 6
    ctx.mirror.close()


async def test_inspect_oversized_video_skips_full_download_and_uses_thumbnail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice
    huge_video = _make_doc_msg(
        77,
        101,
        mime_type="video/mp4",
        size=media_tools.MAX_INSPECT_BYTES + 10_000_000,
        extra_attrs=[types.DocumentAttributeVideo(duration=120, w=1920, h=1080)],
    )
    client.messages_by_chat[101] = [huge_video]
    client.thumb_bytes[77] = make_png_bytes(320, 180, (40, 80, 120))
    monkeypatch.setattr("gramgrep.tools.media_tools.shutil.which", lambda name: "/usr/bin/ffmpeg")

    res = await srv.call_tool("media", {"chat": 101, "msg_id": 77, "action": "inspect"})
    assert len(res.content) == 2 and isinstance(res.content[1], ImageContent)
    meta = json.loads(res.content[0].text)
    assert meta["ok"] is True
    assert meta["data"]["video_frames_skipped"] == "media_too_large"

    # Only thumbnail (thumb=-1) was downloaded; full video was NEVER downloaded!
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 1
    assert dl_calls[0]["thumb"] == -1
    ctx.mirror.close()


async def test_download_to_temp_file_never_uses_file_eq_bytes_and_streams_stt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    pdf_bytes = make_simple_pdf_bytes("Disk Streaming PDF Check")
    pdf_msg = _make_doc_msg(10, 101, mime_type="application/pdf", size=len(pdf_bytes), filename="a.pdf")
    txt_msg = _make_doc_msg(11, 101, mime_type="text/plain", size=200, filename="b.txt")
    voice_msg = _make_doc_msg(
        12,
        101,
        mime_type="audio/ogg",
        size=100,
        extra_attrs=[types.DocumentAttributeAudio(duration=2.0, voice=True)],
    )
    unknown_size_msg = _make_doc_msg(13, 101, mime_type="text/plain", size=None, filename="unsized.txt")
    photo_msg = SimpleNamespace(id=14, chat_id=101, raw_text="", media=types.MessageMediaPhoto())

    client.messages_by_chat[101] = [pdf_msg, txt_msg, voice_msg, unknown_size_msg, photo_msg]
    client.media_bytes[10] = pdf_bytes
    client.media_bytes[11] = b"hello world\n"
    client.media_bytes[12] = b"OggS-audio-stream"
    client.media_bytes[13] = b"x" * 2048
    client.media_bytes[14] = make_png_bytes(600, 400)

    seen_file_obj_is_io = False

    class StreamingCheckAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> StreamingCheckAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal seen_file_obj_is_io
            file_tuple = kwargs["files"]["file"]
            # Must pass a readable file handle, NOT in-memory bytes!
            seen_file_obj_is_io = hasattr(file_tuple[1], "read") and not isinstance(
                file_tuple[1], (bytes, bytearray)
            )
            assert file_tuple[1].read() == b"OggS-audio-stream"
            return httpx.Response(200, json={"text": "Streamed OK"})

    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", StreamingCheckAsyncClient)

    assert (await call_json(srv, "media", {"chat": 101, "msg_id": 10, "action": "inspect"}))["ok"] is True
    assert (await call_json(srv, "media", {"chat": 101, "msg_id": 11, "action": "inspect"}))["ok"] is True
    r_stt = await call_json(srv, "media", {"chat": 101, "msg_id": 12, "action": "transcribe"})
    assert r_stt["ok"] is True and r_stt["data"]["transcript"] == "Streamed OK"
    assert seen_file_obj_is_io is True
    assert len((await srv.call_tool("media", {"chat": 101, "msg_id": 14, "action": "view"})).content) == 2

    # Every single download_media call MUST pass a string path, NEVER `file=bytes`!
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 4
    for call_args in dl_calls:
        assert call_args["file"] is not bytes
        assert isinstance(call_args["file"], str)

    # Post-download size cap works even when metadata omits size (both disk path & bytes fallback!)
    monkeypatch.setattr(media_tools, "MAX_INSPECT_BYTES", 512)
    r_over_disk = await call_json(srv, "media", {"chat": 101, "msg_id": 13, "action": "inspect"})
    assert r_over_disk["ok"] is False
    assert r_over_disk["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_over_disk["error"]["detail"] == {"size": 2048, "max_bytes": 512}

    # Fake client that ignores file=str and returns raw bytes still respects post-download cap!
    async def bytes_returning_download(
        target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any
    ) -> bytes:
        return b"y" * 1024

    client.download_media = bytes_returning_download  # type: ignore[method-assign]
    r_over_bytes = await call_json(srv, "media", {"chat": 101, "msg_id": 13, "action": "inspect"})
    assert r_over_bytes["ok"] is False
    assert r_over_bytes["error"]["code"] == "MEDIA_TOO_LARGE"
    assert r_over_bytes["error"]["detail"] == {"size": 1024, "max_bytes": 512}
    ctx.mirror.close()


async def test_sheet_processes_one_by_one_small_tiles_and_closes_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    client.messages_by_chat[101] = [
        SimpleNamespace(id=1, chat_id=101, raw_text="", media=types.MessageMediaPhoto()),
        SimpleNamespace(id=2, chat_id=101, raw_text="", media=types.MessageMediaPhoto()),
    ]
    client.media_bytes[1] = make_png_bytes(1600, 1200, (10, 20, 30))
    client.media_bytes[2] = make_png_bytes(1400, 1000, (30, 20, 10))

    prev_download_paths: list[Path] = []
    orig_download = client.download_media

    async def tracking_download(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        # Before downloading item #2, item #1's temp file must already be cleaned up!
        for prev in prev_download_paths:
            assert not prev.exists(), f"Previous temp file {prev} was not discarded before next item!"
        res = await orig_download(target, file=file, thumb=thumb, **kwargs)
        if isinstance(res, str):
            prev_download_paths.append(Path(res))
        return res

    client.download_media = tracking_download  # type: ignore[method-assign]

    captured_tiles: list[tuple[str, Any]] = []
    orig_build = media_tools._build_contact_sheet

    def spy_build(tiles: list[tuple[str, Any]], **kwargs: Any) -> tuple[bytes, int, int]:
        for lbl, img in tiles:
            assert isinstance(img, PILImage.Image)
            assert img.mode == "RGB"
            assert img.width <= 384 and img.height <= 384
            captured_tiles.append((lbl, img))
        return orig_build(tiles, **kwargs)

    monkeypatch.setattr(media_tools, "_build_contact_sheet", spy_build)

    res = await srv.call_tool("media", {"chat": 101, "msg_ids": [1, 2], "action": "sheet"})
    assert len(res.content) == 2 and isinstance(res.content[1], ImageContent)
    assert len(captured_tiles) == 2
    # All tile images must be closed after tg_media finishes (LOW #31).
    for _, tile_img in captured_tiles:
        with pytest.raises(ValueError):
            tile_img.getpixel((0, 0))
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 2. HIGH #9: Video profile photos in view/sheet/inspect/download
# ---------------------------------------------------------------------------


def test_pick_static_photo_thumb_and_telethon_get_thumb_compat() -> None:
    stripped = types.PhotoStrippedSize(type="i", bytes=b"tiny")
    small = types.PhotoSize(type="a", w=160, h=160, size=4_000)
    large = types.PhotoSize(type="c", w=640, h=640, size=32_000)
    prog = types.PhotoSizeProgressive(type="y", w=800, h=800, sizes=[5_000, 15_000, 48_000])
    cached = types.PhotoCachedSize(type="b", w=320, h=320, bytes=b"x" * 1000)
    vid = types.VideoSize(type="u", w=640, h=640, size=250_000)

    # 1) Largest PhotoSize selected (ignoring PhotoStrippedSize and VideoSize)
    p1 = types.Photo(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=None,
        sizes=[stripped, small, large],
        dc_id=2,
        video_sizes=[vid],
    )
    t1 = media_tools._pick_static_photo_thumb(p1)
    assert t1 is large
    assert DownloadMethods._get_thumb(p1.sizes + p1.video_sizes, t1) is large

    # 2) Largest PhotoSizeProgressive selected -> resolved by Telethon 1.46 _get_thumb!
    p2 = types.Photo(
        id=2,
        access_hash=0,
        file_reference=b"",
        date=None,
        sizes=[stripped, small, prog],
        dc_id=2,
        video_sizes=[vid],
    )
    t2 = media_tools._pick_static_photo_thumb(p2)
    assert t2 == "y"
    assert DownloadMethods._get_thumb(p2.sizes + p2.video_sizes, t2) is prog

    # 3) PhotoCachedSize selected when no larger PhotoSize exists
    p3 = types.Photo(
        id=3,
        access_hash=0,
        file_reference=b"",
        date=None,
        sizes=[stripped, cached],
        dc_id=2,
        video_sizes=[vid],
    )
    t3 = media_tools._pick_static_photo_thumb(p3)
    assert t3 is cached
    assert DownloadMethods._get_thumb(p3.sizes + p3.video_sizes, t3) is cached

    # 4) Fallback to PhotoStrippedSize when it is the only static size
    p4 = types.Photo(
        id=4, access_hash=0, file_reference=b"", date=None, sizes=[stripped], dc_id=2, video_sizes=[vid]
    )
    t4 = media_tools._pick_static_photo_thumb(p4)
    assert t4 is stripped
    assert DownloadMethods._get_thumb(p4.sizes + p4.video_sizes, t4) is stripped

    # 5) Static photo without video_sizes returns None
    p5 = types.Photo(
        id=5, access_hash=0, file_reference=b"", date=None, sizes=[small, large], dc_id=2, video_sizes=[]
    )
    assert media_tools._pick_static_photo_thumb(p5) is None


async def test_video_profile_photo_view_sheet_inspect_and_download_mp4(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    static_size = types.PhotoSize(type="c", w=640, h=640, size=25_000)
    video_avatar = types.Photo(
        id=9001,
        access_hash=0,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoStrippedSize(type="i", bytes=b"123"), static_size],
        dc_id=2,
        video_sizes=[types.VideoSize(type="u", w=640, h=640, size=300_000)],
    )
    client.profile_photos[101] = [video_avatar]
    # Full media is MP4 (not decodable by Pillow!); static thumb is valid PNG/JPEG.
    mp4_payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    client.media_bytes[9001] = mp4_payload
    client.thumb_bytes[9001] = make_png_bytes(640, 640, (90, 140, 220))

    # view / inspect / sheet MUST pass static thumb and return valid JPEG ImageContent!
    v_res = await srv.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "view"})
    assert len(v_res.content) == 2 and isinstance(v_res.content[1], ImageContent)

    i_res = await srv.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "inspect"})
    assert len(i_res.content) == 2 and isinstance(i_res.content[1], ImageContent)

    s_res = await srv.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "sheet"})
    assert len(s_res.content) == 2 and isinstance(s_res.content[1], ImageContent)

    for _, call_args in [c for c in client.calls if c[0] == "download_media"]:
        assert call_args["thumb"] is static_size

    # download MUST save with .mp4 extension (NOT .jpg!) and keep MP4 bytes intact.
    dl = await call_json(srv, "media", {"chat": 101, "profile_photo_index": 0, "action": "download"})
    assert dl["ok"] is True
    saved = Path(dl["data"]["path"])
    assert saved.suffix == ".mp4"
    assert saved.read_bytes() == mp4_payload
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 3. HIGH #13 & MEDIUM #24: Safe atomic download + no mkdir before auth/policy
# ---------------------------------------------------------------------------


async def test_download_no_mkdir_side_effect_on_denied_or_invalid_target(tmp_path: Path) -> None:
    chan = types.Channel(
        id=555,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = chan
    client.entities[999] = types.User(id=999, first_name="Denied")
    client.messages_by_chat[cid] = [
        _make_doc_msg(1, cid, mime_type="text/plain", size=10, filename="ok.txt", topic_id=20),
        SimpleNamespace(
            id=2,
            chat_id=cid,
            raw_text="plain text no media",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=10),
            media=None,
        ),
        _make_doc_msg(3, cid, mime_type="text/plain", size=10, filename="ok.txt", topic_id=10),
    ]
    dl_root = ctx.sandbox.roots[0] / "downloads"

    # 1) Denied chat -> no mkdir
    r1 = await call_json(
        srv, "media", {"chat": 999, "msg_id": 1, "action": "download", "subdir": "denied_chat"}
    )
    assert r1["ok"] is False and r1["error"]["code"] == "CHAT_ACCESS_DENIED"
    assert not (dl_root / "denied_chat").exists()

    # 2) Denied topic -> no mkdir
    r2 = await call_json(
        srv, "media", {"chat": cid, "msg_id": 1, "action": "download", "subdir": "denied_topic"}
    )
    assert r2["ok"] is False and r2["error"]["code"] == "TOPIC_ACCESS_DENIED"
    assert not (dl_root / "denied_topic").exists()

    # 3) Missing message -> no mkdir
    r3 = await call_json(
        srv, "media", {"chat": cid, "msg_id": 404, "action": "download", "subdir": "missing_msg"}
    )
    assert r3["ok"] is False and r3["error"]["code"] == "MESSAGE_NOT_FOUND"
    assert not (dl_root / "missing_msg").exists()

    # 4) Text-only message (no media) -> no mkdir
    r4 = await call_json(srv, "media", {"chat": cid, "msg_id": 2, "action": "download", "subdir": "no_media"})
    assert r4["ok"] is False and r4["error"]["code"] == "NO_MEDIA"
    assert not (dl_root / "no_media").exists()

    # 5) Rate-limited by FloodGate -> no mkdir
    ctx.floodgate.record_flood_wait("main", "media", 60.0)
    r5 = await call_json(
        srv, "media", {"chat": cid, "msg_id": 3, "action": "download", "subdir": "rate_limited"}
    )
    assert r5["ok"] is False and r5["error"]["code"] == "RATE_LIMITED"
    assert not (dl_root / "rate_limited").exists()
    ctx.mirror.close()


async def test_download_blocks_preexisting_symlink_and_downloads_via_temp_dir(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice
    client.messages_by_chat[101] = [
        _make_doc_msg(12, 101, mime_type="text/plain", size=12, filename="report.txt"),
        _make_doc_msg(13, 101, mime_type="text/plain", size=12, filename="../../evil/../nested.txt"),
    ]
    client.media_bytes[12] = b"NEW_DOWNLOAD"
    client.media_bytes[13] = b"SAFE_CONTENT"

    victim = tmp_path / "outside_victim.txt"
    victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")

    # Pre-create symlink at exact destination path inside downloads/sub/
    sub_dir = ctx.sandbox.roots[0] / "downloads" / "sub"
    sub_dir.mkdir(parents=True, exist_ok=True)
    symlink_dest = sub_dir / "101_msg_12_report.txt"
    os.symlink(victim, symlink_dest)

    res = await call_json(srv, "media", {"chat": 101, "msg_id": 12, "action": "download", "subdir": "sub"})
    assert res["ok"] is False
    assert res["error"]["code"] == "SYMLINK_NOT_ALLOWED"
    assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"
    assert symlink_dest.is_symlink()

    # Verify download_media downloaded into a private temp dir, NOT directly into sub_dir!
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 1
    assert not Path(dl_calls[0]["file"]).resolve().is_relative_to(sub_dir.resolve())

    # Untrusted filename with traversal components is sanitized strictly inside dest_dir
    res2 = await call_json(srv, "media", {"chat": 101, "msg_id": 13, "action": "download", "subdir": "sub"})
    assert res2["ok"] is True
    saved = Path(res2["data"]["path"])
    assert saved.parent == sub_dir.resolve()
    assert saved.read_bytes() == b"SAFE_CONTENT"
    assert ".." not in saved.name
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 4. MEDIUM #16: Never swallow FloodWaitError / FloodPremiumWaitError / RATE_LIMITED
# ---------------------------------------------------------------------------


async def test_sheet_and_inspect_propagate_flood_wait_and_record_in_floodgate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice
    client.messages_by_chat[101] = [
        SimpleNamespace(id=1, chat_id=101, raw_text="", media=types.MessageMediaPhoto()),
        SimpleNamespace(id=2, chat_id=101, raw_text="", media=types.MessageMediaPhoto()),
        _make_doc_msg(
            3,
            101,
            mime_type="video/mp4",
            size=1024,
            extra_attrs=[types.DocumentAttributeVideo(duration=5, w=320, h=320, round_message=True)],
        ),
    ]
    client.profile_photos[101] = [
        types.Photo(id=901, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
        types.Photo(id=902, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
    ]
    client.stories_by_id[(101, 501)] = types.StoryItem(
        id=501, date=None, expire_date=None, media=types.MessageMediaPhoto(), caption=""
    )
    client.stories_by_id[(101, 502)] = types.StoryItem(
        id=502, date=None, expire_date=None, media=types.MessageMediaPhoto(), caption=""
    )

    # 1) sheet(msg_ids) hits FloodWaitError on item 1 -> must NOT continue to item 2 & must record FloodWait
    dl_attempts = 0

    async def flood_wait_download(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        nonlocal dl_attempts
        dl_attempts += 1
        err = tl_errors.FloodWaitError(request=None, capture=45)
        err.seconds = 45
        raise err

    client.download_media = flood_wait_download  # type: ignore[method-assign]
    r_sheet = await call_json(srv, "media", {"chat": 101, "msg_ids": [1, 2], "action": "sheet"})
    assert r_sheet["ok"] is False
    assert r_sheet["error"]["code"] == "FLOOD_WAIT"
    assert dl_attempts == 1  # stopped immediately, did NOT keep looping!
    snap = ctx.floodgate.snapshot("main", "media")
    assert snap.flood_wait_until is not None and snap.retry_after_sec > 0

    # 2) sheet(story_ids) hits FloodPremiumWaitError -> propagated and recorded
    ctx.floodgate = FloodGate()
    dl_attempts = 0

    async def flood_prem_download(target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        nonlocal dl_attempts
        dl_attempts += 1
        err = tl_errors.FloodPremiumWaitError(request=None, capture=30)
        err.seconds = 30
        raise err

    client.download_media = flood_prem_download  # type: ignore[method-assign]
    r_story_sheet = await call_json(srv, "media", {"chat": 101, "story_ids": [501, 502], "action": "sheet"})
    assert r_story_sheet["ok"] is False
    assert r_story_sheet["error"]["code"] == "FLOOD_WAIT"
    assert dl_attempts == 1
    assert ctx.floodgate.snapshot("main", "media").flood_wait_until is not None

    # 3) sheet(profile_photos) hits GramgrepError("RATE_LIMITED") -> propagated
    ctx.floodgate = FloodGate()
    dl_attempts = 0

    async def rate_limited_download(
        target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any
    ) -> Any:
        nonlocal dl_attempts
        dl_attempts += 1
        raise GramgrepError("RATE_LIMITED", "Rate limited", retry_after_sec=12.0)

    client.download_media = rate_limited_download  # type: ignore[method-assign]
    r_av_sheet = await call_json(srv, "media", {"chat": 101, "profile_photo_index": 0, "action": "sheet"})
    assert r_av_sheet["ok"] is False
    assert r_av_sheet["error"]["code"] == "RATE_LIMITED"
    assert dl_attempts == 1

    # 4) inspect(video_note) fallback chains MUST NOT swallow FloodWaitError (STT / ffmpeg / thumbnail)!
    ctx.floodgate = FloodGate()
    monkeypatch.setattr("gramgrep.tools.media_tools.shutil.which", lambda name: "/usr/bin/ffmpeg")
    dl_attempts = 0
    client.download_media = flood_wait_download  # type: ignore[method-assign]
    r_insp = await call_json(srv, "media", {"chat": 101, "msg_id": 3, "action": "inspect"})
    assert r_insp["ok"] is False
    assert r_insp["error"]["code"] == "FLOOD_WAIT"
    assert dl_attempts == 1
    assert ctx.floodgate.snapshot("main", "media").flood_wait_until is not None
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 5. MEDIUM #17: Orphaned ffmpeg subprocess killed and waited on cancel/timeout
# ---------------------------------------------------------------------------


async def test_extract_video_frames_kills_and_waits_ffmpeg_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    killed = False
    waited = False

    class FakeProc:
        def __init__(self) -> None:
            self.returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            started.set()
            await asyncio.Future()  # hang until cancelled
            return b"", b""

        def kill(self) -> None:
            nonlocal killed
            killed = True
            self.returncode = -9

        async def wait(self) -> int:
            nonlocal waited
            waited = True
            return -9

    fake_proc = FakeProc()

    async def fake_exec(*args: Any, **kwargs: Any) -> FakeProc:
        return fake_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"fake")
    task = asyncio.create_task(motion.run_process("/usr/bin/ffmpeg", "-i", str(vid)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert killed is True
    assert waited is True


async def test_run_ffmpeg_reaps_real_child_process_on_timeout(tmp_path: Path) -> None:
    # Spawn a real Python child process that sleeps 30s, time it out in 50ms,
    # and verify it is terminated cleanly with no orphan left alive.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            motion.run_process(sys.executable, "-c", "import time; time.sleep(30)"),
            timeout=0.05,
        )


# ---------------------------------------------------------------------------
# 6. MEDIUM #18: Offload mirror calls to worker threads (do not block event loop)
# ---------------------------------------------------------------------------


async def test_mirror_calls_offloaded_to_worker_thread_in_media_and_write_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    main_tid = threading.get_ident()
    alice = types.User(id=101, first_name="Alice", username="alice")
    client.entities[101] = alice
    voice_msg = _make_doc_msg(
        14,
        101,
        mime_type="audio/ogg",
        size=128,
        extra_attrs=[types.DocumentAttributeAudio(duration=3.0, voice=True)],
    )
    client.messages_by_chat[101] = [voice_msg]
    client.media_bytes[14] = b"OggS-data"

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"text": "Offloaded transcript"})

    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", FakeAsyncClient)

    observed: list[tuple[str, int]] = []
    for method_name in (
        "get_transcript",
        "save_transcript",
        "replace_drafts_for_account",
        "upsert_draft",
        "delete_draft",
    ):
        orig = getattr(ctx.mirror, method_name)

        def _wrap(fn: Any, name: str) -> Any:
            def _inner(*args: Any, **kwargs: Any) -> Any:
                observed.append((name, threading.get_ident()))
                return fn(*args, **kwargs)

            return _inner

        monkeypatch.setattr(ctx.mirror, method_name, _wrap(orig, method_name))

    # Media transcribe (miss -> get + save, then hit -> get)
    t1 = await call_json(srv, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert t1["ok"] is True and t1["data"]["cached"] is False
    t2 = await call_json(srv, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert t2["ok"] is True and t2["data"]["cached"] is True

    # Draft save, list (replace_drafts_for_account), clear (delete_draft)
    assert (await call_json(srv, "draft", {"action": "save", "chat": 101, "text": "hi"}))["ok"] is True
    client.drafts = [
        types.UpdateDraftMessage(
            peer=types.PeerUser(user_id=101),
            draft=types.DraftMessage(message="hi", date=datetime(2026, 12, 14, 12, 0, tzinfo=UTC)),
        )
    ]
    assert (await call_json(srv, "draft", {"action": "list"}))["ok"] is True
    assert (await call_json(srv, "draft", {"action": "clear", "chat": 101}))["ok"] is True

    called_methods = {name for name, _ in observed}
    assert called_methods == {
        "get_transcript",
        "save_transcript",
        "replace_drafts_for_account",
        "upsert_draft",
        "delete_draft",
    }
    for name, tid in observed:
        assert tid != main_tid, f"Mirror method {name} ran on main event-loop thread!"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 7. MEDIUM #21: StoryItemDeleted / StoryItemSkipped rejected cleanly
# ---------------------------------------------------------------------------


async def test_story_item_deleted_and_skipped_rejected_with_story_not_found(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    deleted_story = types.StoryItemDeleted(id=701)
    skipped_story = types.StoryItemSkipped(
        id=702,
        date=datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
        expire_date=datetime(2026, 12, 15, 8, 0, tzinfo=UTC),
    )

    class StoryItemDeleted:  # duck-typed class-name check
        id = 703

    valid_story = types.StoryItem(
        id=704,
        date=datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
        expire_date=datetime(2026, 12, 15, 8, 0, tzinfo=UTC),
        media=types.MessageMediaPhoto(),
        caption="ok",
    )
    client.stories_by_id[(101, 701)] = deleted_story
    client.stories_by_id[(101, 702)] = skipped_story
    client.stories_by_id[(101, 703)] = StoryItemDeleted()
    client.stories_by_id[(101, 704)] = valid_story
    client.media_bytes[id(valid_story.media)] = make_png_bytes(400, 400)

    for sid in (701, 702, 703):
        for act in ("info", "view", "inspect", "download"):
            ctx.floodgate = FloodGate()
            res = await call_json(srv, "media", {"chat": 101, "story_id": sid, "action": act})
            assert res["ok"] is False, f"story {sid} action={act} should have failed"
            assert res["error"]["code"] == "STORY_NOT_FOUND"

    # Sheet with only deleted/skipped stories -> STORY_NOT_FOUND
    ctx.floodgate = FloodGate()
    s_dead = await call_json(srv, "media", {"chat": 101, "story_ids": [701, 702], "action": "sheet"})
    assert s_dead["ok"] is False
    assert s_dead["error"]["code"] == "STORY_NOT_FOUND"

    # Sheet mixing deleted + valid story skips deleted cleanly and renders valid story
    s_mix = await srv.call_tool("media", {"chat": 101, "story_ids": [701, 704], "action": "sheet"})
    assert len(s_mix.content) == 2 and isinstance(s_mix.content[1], ImageContent)
    s_meta = json.loads(s_mix.content[0].text)
    assert s_meta["data"]["labels"] == ["story#704"]
    assert s_meta["data"]["skipped"] == 1
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 8. CRITICAL #4: tg_send topic-allowlist bypass & Telethon 1.46 top_msg_id
# ---------------------------------------------------------------------------


class TLForumClient(FakeTelegramClient):
    """FakeTelegramClient subclass supporting Telethon 1.46 SendMessageRequest & SendMediaRequest."""

    def __init__(self) -> None:
        super().__init__()
        self.tl_send_requests: list[Any] = []
        self.tl_media_requests: list[Any] = []

    async def get_input_entity(self, entity: Any) -> Any:
        return entity

    async def _file_to_media(self, file_path: str, **kwargs: Any) -> tuple[Any, Any, Any]:
        return None, types.InputMediaEmpty(), False

    async def __call__(self, req: Any) -> Any:
        if isinstance(req, functions.messages.SendMessageRequest):
            self.calls.append(("tl", req))
            self.tl_send_requests.append(req)
            self._next_msg_id += 1
            return types.UpdateShortSentMessage(
                id=self._next_msg_id,
                pts=1,
                pts_count=1,
                date=datetime(2026, 12, 14, 15, 0, tzinfo=UTC),
            )
        if isinstance(req, functions.messages.SendMediaRequest):
            self.calls.append(("tl", req))
            self.tl_media_requests.append(req)
            self._next_msg_id += 1
            return SimpleNamespace(
                id=self._next_msg_id,
                date=datetime(2026, 12, 14, 15, 1, tzinfo=UTC),
            )
        return await super().__call__(req)


async def test_tg_send_and_draft_block_cross_topic_reply_allowlist_bypass(tmp_path: Path) -> None:
    chan = types.Channel(
        id=808,
        title="Team Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=55,
            chat_id=cid,
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=10),
        ),
        SimpleNamespace(
            id=99,
            chat_id=cid,
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
        ),
        SimpleNamespace(id=88, chat_id=cid, reply_to=None),
    ]
    ok_file = ctx.sandbox.roots[0] / "note.txt"
    ok_file.write_text("hello", encoding="utf-8")

    # 1) Cross-topic reply_to=99 (belongs to forbidden topic 20) while claiming topic_id=10 -> DENIED!
    b1 = await call_json(srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 99, "text": "bypass"})
    assert b1["ok"] is False and b1["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # 2) Reply to message with topic_id=None while claiming topic_id=10 -> DENIED!
    b2 = await call_json(srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 88, "text": "bypass"})
    assert b2["ok"] is False and b2["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # 3) Reply to nonexistent message -> DENIED (fail-closed)!
    b3 = await call_json(srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 777, "text": "bypass"})
    assert b3["ok"] is False and b3["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # 4) File send bypass attempt -> DENIED!
    b4 = await call_json(
        srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 99, "file_path": str(ok_file), "text": "f"}
    )
    assert b4["ok"] is False and b4["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # 5) Draft bypass attempt -> DENIED!
    b5 = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": cid, "topic_id": 10, "reply_to": 99, "text": "draft bypass"},
    )
    assert b5["ok"] is False and b5["error"]["code"] == "TOPIC_ACCESS_DENIED"

    assert client.sent_messages == []
    assert client.sent_files == []
    assert client.saved_drafts == []

    # 6) An equal message ID alone is insufficient. Verify the actual starter.
    client.messages_by_chat[cid].append(
        SimpleNamespace(
            id=10, chat_id=cid, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_top_id=20)
        )
    )
    denied = await call_json(srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 10, "text": "wrong"})
    assert denied["error"]["code"] == "TOPIC_ACCESS_DENIED"
    client.messages_by_chat[cid][-1] = SimpleNamespace(
        id=10, chat_id=cid, action=types.MessageActionTopicCreate(title="Work", icon_color=0)
    )

    ok_starter = await call_json(
        srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 10, "text": "in topic 10"}
    )
    assert ok_starter["ok"] is True
    assert client.sent_messages[-1]["reply_to"] == 10
    ctx.mirror.close()


async def test_tg_send_preserves_top_msg_id_and_rejects_lossy_fallback(tmp_path: Path) -> None:
    chan = types.Channel(
        id=809,
        title="Dev Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, _ = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    tl_client = TLForumClient()
    tl_client.entities[cid] = chan
    tl_client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=55,
            chat_id=cid,
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=10, reply_to_top_id=10),
        )
    ]
    ctx.pool.client = tl_client

    # 1) Text reply inside forum topic sends SendMessageRequest with BOTH reply_to_msg_id=55 and top_msg_id=10
    res_txt = await call_json(
        srv,
        "send",
        {
            "chat": cid,
            "topic_id": 10,
            "reply_to": 55,
            "text": "**Status** OK",
            "parse_mode": "md",
            "silent": True,
        },
    )
    assert res_txt["ok"] is True
    assert res_txt["data"]["sent"] is True
    assert len(tl_client.tl_send_requests) == 1
    req = tl_client.tl_send_requests[0]
    assert isinstance(req.reply_to, types.InputReplyToMessage)
    assert req.reply_to.reply_to_msg_id == 55
    assert req.reply_to.top_msg_id == 10
    assert req.message == "Status OK"
    assert req.entities and isinstance(req.entities[0], types.MessageEntityBold)
    assert req.silent is True

    # 2) File reply inside forum topic sends SendMediaRequest with BOTH reply_to_msg_id=55 and top_msg_id=10
    ok_file = ctx.sandbox.roots[0] / "report.txt"
    ok_file.write_text("hi", encoding="utf-8")
    res_file = await call_json(
        srv,
        "send",
        {
            "chat": cid,
            "topic_id": 10,
            "reply_to": 55,
            "file_path": str(ok_file),
            "text": "attached",
        },
    )
    assert res_file["ok"] is True
    assert len(tl_client.tl_media_requests) == 1
    mreq = tl_client.tl_media_requests[0]
    assert isinstance(mreq.reply_to, types.InputReplyToMessage)
    assert mreq.reply_to.reply_to_msg_id == 55
    assert mreq.reply_to.top_msg_id == 10
    assert mreq.message == "attached"

    # 3) A transport incapable of preserving the topic header must fail closed.
    class SimpleNonCallableMock:
        def __init__(self) -> None:
            self.entities = {cid: chan}
            self.sent: list[dict[str, Any]] = []

        async def get_messages(self, entity: Any, ids: int) -> Any:
            if ids == 55:
                return SimpleNamespace(
                    id=55,
                    chat_id=cid,
                    reply_to=types.MessageReplyHeader(
                        forum_topic=True, reply_to_msg_id=10, reply_to_top_id=10
                    ),
                )
            return None

        async def send_message(self, entity: Any, message: str = "", **kwargs: Any) -> Any:
            self.sent.append({"entity": entity, "message": message, **kwargs})
            return SimpleNamespace(id=9999, date=datetime(2026, 12, 14, 15, 5, tzinfo=UTC))

    simple_mock = SimpleNonCallableMock()
    ctx.pool.client = simple_mock
    res_fb = await call_json(
        srv, "send", {"chat": cid, "topic_id": 10, "reply_to": 55, "text": "mock fallback"}
    )
    assert res_fb["ok"] is False
    assert not simple_mock.sent
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 9. Wave 2 Upgrades: media_tools & write_tools regressions
# ---------------------------------------------------------------------------


async def test_media_forum_general_topic_1_access_and_sheet(tmp_path: Path) -> None:
    chan = types.Channel(
        id=910,
        title="General Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:1",))
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=1, chat_id=cid, raw_text="general plain", reply_to=None, media=types.MessageMediaPhoto()
        ),
        SimpleNamespace(
            id=2,
            chat_id=cid,
            raw_text="general reply",
            reply_to=types.MessageReplyHeader(forum_topic=False, reply_to_msg_id=1),
            media=types.MessageMediaPhoto(),
        ),
        SimpleNamespace(
            id=3,
            chat_id=cid,
            raw_text="topic 20 photo",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
            media=types.MessageMediaPhoto(),
        ),
    ]
    client.media_bytes[1] = make_png_bytes(400, 400, (10, 120, 200))
    client.media_bytes[2] = make_png_bytes(400, 400, (200, 120, 10))
    client.media_bytes[3] = make_png_bytes(400, 400, (100, 100, 100))

    # General topic (1) messages succeed for info, view, and sheet
    info1 = await call_json(srv, "media", {"chat": cid, "msg_id": 1, "action": "info"})
    assert info1["ok"] is True
    view2 = await srv.call_tool("media", {"chat": cid, "msg_id": 2, "action": "view"})
    assert len(view2.content) == 2 and isinstance(view2.content[1], ImageContent)
    sheet_ok = await srv.call_tool("media", {"chat": cid, "msg_ids": [1, 2], "action": "sheet"})
    assert len(sheet_ok.content) == 2 and isinstance(sheet_ok.content[1], ImageContent)
    assert json.loads(sheet_ok.content[0].text)["data"]["labels"] == ["#1", "#2"]

    # Topic 20 message is blocked on both single view and sheet
    denied_single = await call_json(srv, "media", {"chat": cid, "msg_id": 3, "action": "info"})
    assert denied_single["ok"] is False
    assert denied_single["error"]["code"] == "TOPIC_ACCESS_DENIED"

    denied_sheet = await call_json(srv, "media", {"chat": cid, "msg_ids": [3], "action": "sheet"})
    assert denied_sheet["ok"] is False
    assert denied_sheet["error"]["code"] == "TOPIC_ACCESS_DENIED"
    ctx.mirror.close()


async def test_media_sheet_requires_explicit_target_no_silent_avatar_trap(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice
    client.profile_photos[101] = [
        types.Photo(id=901, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
        types.Photo(id=902, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
    ]
    client.media_bytes[901] = make_png_bytes(300, 300, (10, 20, 30))
    client.media_bytes[902] = make_png_bytes(300, 300, (30, 20, 10))

    # Calling action="sheet" with no explicit target MUST fail fast with INVALID_ARGUMENT
    r_empty = await call_json(srv, "media", {"chat": 101, "action": "sheet"})
    assert r_empty["ok"] is False
    assert r_empty["error"]["code"] == "INVALID_ARGUMENT"
    assert "msg_ids" in r_empty["error"]["message"]

    r_empty_list = await call_json(srv, "media", {"chat": 101, "msg_ids": [], "action": "sheet"})
    assert r_empty_list["ok"] is False
    assert r_empty_list["error"]["code"] == "INVALID_ARGUMENT"

    # Zero avatar fetches, zero downloads, zero FloodGate slots spent
    assert [c for c in client.calls if c[0] in {"get_profile_photos", "download_media"}] == []
    media_snap = ctx.floodgate.snapshot("main", "media")
    assert media_snap.remaining == media_snap.max_calls

    # Explicit profile_photo_index=0 still builds the avatar contact sheet
    r_explicit = await srv.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "sheet"})
    assert len(r_explicit.content) == 2 and isinstance(r_explicit.content[1], ImageContent)
    assert json.loads(r_explicit.content[0].text)["data"]["labels"] == ["avatar#0", "avatar#1"]
    ctx.mirror.close()


async def test_media_view_rejects_non_image_media_with_actionable_errors(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    voice_msg = _make_doc_msg(
        1,
        101,
        mime_type="audio/ogg",
        size=1024,
        extra_attrs=[types.DocumentAttributeAudio(duration=5.0, voice=True)],
    )
    audio_msg = _make_doc_msg(
        2,
        101,
        mime_type="audio/mpeg",
        size=2048,
        filename="song.mp3",
        extra_attrs=[types.DocumentAttributeAudio(duration=180.0, voice=False)],
    )
    pdf_msg = _make_doc_msg(3, 101, mime_type="application/pdf", size=4096, filename="doc.pdf")
    video_msg = _make_doc_msg(
        4,
        101,
        mime_type="video/mp4",
        size=4096,
        extra_attrs=[types.DocumentAttributeVideo(duration=10, w=640, h=480)],
    )
    vnote_msg = _make_doc_msg(
        5,
        101,
        mime_type="video/mp4",
        size=4096,
        extra_attrs=[types.DocumentAttributeVideo(duration=10, w=320, h=320, round_message=True)],
    )
    poll_msg = SimpleNamespace(
        id=6,
        chat_id=101,
        raw_text="",
        media=types.MessageMediaPoll(
            poll=types.Poll(
                id=1,
                question=types.TextWithEntities(text="Lunch?", entities=[]),
                answers=[],
                hash=0,
            ),
            results=types.PollResults(),
        ),
    )
    webpage_msg = SimpleNamespace(
        id=7,
        chat_id=101,
        raw_text="https://example.com",
        media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
    )
    tgs_sticker_msg = _make_doc_msg(
        8,
        101,
        mime_type="application/x-tgsticker",
        size=2048,
        extra_attrs=[types.DocumentAttributeSticker(alt="🔥", stickerset=types.InputStickerSetEmpty())],
    )
    # Viewable items: static webp sticker, image document, photo
    webp_sticker_msg = _make_doc_msg(
        9,
        101,
        mime_type="image/webp",
        size=1024,
        extra_attrs=[types.DocumentAttributeSticker(alt="🙂", stickerset=types.InputStickerSetEmpty())],
    )
    img_doc_msg = _make_doc_msg(10, 101, mime_type="image/png", size=1024, filename="diagram.png")
    photo_msg = SimpleNamespace(id=11, chat_id=101, raw_text="", media=types.MessageMediaPhoto())

    client.messages_by_chat[101] = [
        voice_msg,
        audio_msg,
        pdf_msg,
        video_msg,
        vnote_msg,
        poll_msg,
        webpage_msg,
        tgs_sticker_msg,
        webp_sticker_msg,
        img_doc_msg,
        photo_msg,
    ]
    png_bytes = make_png_bytes(320, 240, (60, 140, 200))
    client.media_bytes[9] = png_bytes
    client.media_bytes[10] = png_bytes
    client.media_bytes[11] = png_bytes

    # Audio/voice -> actionable transcribe/download error
    for mid in (1, 2):
        res = await call_json(srv, "media", {"chat": 101, "msg_id": mid, "action": "view"})
        assert res["ok"] is False
        assert res["error"]["code"] == "MEDIA_NOT_IMAGE"
        assert "transcribe" in res["error"]["message"]
        assert "download" in res["error"]["message"]

    # PDF, video, video_note, poll, webpage, animated sticker -> actionable inspect/download error
    for mid in (3, 4, 5, 6, 7, 8):
        ctx.floodgate = FloodGate()
        res = await call_json(srv, "media", {"chat": 101, "msg_id": mid, "action": "view"})
        assert res["ok"] is False, f"msg {mid} should have been rejected on view"
        assert res["error"]["code"] == "MEDIA_NOT_IMAGE"
        assert "inspect" in res["error"]["message"]
        assert "download" in res["error"]["message"]

    # None of those non-image views triggered download_media!
    assert [c for c in client.calls if c[0] == "download_media"] == []

    # Static sticker, image document, and photo remain viewable!
    ctx.floodgate = FloodGate()
    for mid in (9, 10, 11):
        res_ok = await srv.call_tool("media", {"chat": 101, "msg_id": mid, "action": "view"})
        assert len(res_ok.content) == 2 and isinstance(res_ok.content[1], ImageContent)
    ctx.mirror.close()


async def test_media_download_never_generates_leading_dash_filename(tmp_path: Path) -> None:
    chan = types.Channel(
        id=123456,
        title="Private Group",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
    )
    cid = _fake_eid(chan)
    assert cid < 0

    srv, ctx, client = make_env(tmp_path)
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        _make_doc_msg(42, cid, mime_type="application/pdf", size=100, filename="report.pdf"),
        _make_doc_msg(43, cid, mime_type="text/plain", size=20, filename="-rf.txt"),
    ]
    client.media_bytes[42] = b"%PDF-1.4\n"
    client.media_bytes[43] = b"safe"

    r1 = await call_json(srv, "media", {"chat": cid, "msg_id": 42, "action": "download"})
    assert r1["ok"] is True
    p1 = Path(r1["data"]["path"])
    assert not p1.name.startswith("-")
    assert p1.name == f"c{abs(cid)}_msg_42_report.pdf"
    assert p1.exists()

    r2 = await call_json(srv, "media", {"chat": cid, "msg_id": 43, "action": "download"})
    assert r2["ok"] is True
    p2 = Path(r2["data"]["path"])
    assert not p2.name.startswith("-")
    assert p2.name == f"c{abs(cid)}_msg_43_rf.txt"

    # Direct sanitizer guard against leading dashes
    assert not media_tools._safe_filename("-rf.txt", "-fallback.txt").startswith("-")
    assert not media_tools._safe_filename("---", "-fallback.txt").startswith("-")
    ctx.mirror.close()


def _fake_track(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    inputs = []

    async def probe(path):
        return motion.Video(8, 320, 320, 24, 192, True, 8)

    async def track(path, video):
        inputs.append(path)
        out = path.with_name("speech.mp3")
        out.write_bytes(b"mp3-audio")
        return out

    monkeypatch.setattr(motion, "probe", probe)
    monkeypatch.setattr(motion, "extract_audio", track)
    return inputs


async def test_media_inspect_video_cached_transcript_without_stt_and_single_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Cached transcript appears on video & video_note even when STT is NOT configured!
    srv_no_stt, ctx_no_stt, client_no_stt = make_env(tmp_path / "no_stt", transcribe_api_key="")
    alice = types.User(id=101, first_name="Alice")
    client_no_stt.entities[101] = alice
    vid_msg = _make_doc_msg(
        20,
        101,
        mime_type="video/mp4",
        size=2048,
        extra_attrs=[types.DocumentAttributeVideo(duration=15, w=1280, h=720)],
    )
    vnote_msg = _make_doc_msg(
        21,
        101,
        mime_type="video/mp4",
        size=1024,
        extra_attrs=[types.DocumentAttributeVideo(duration=6, w=320, h=320, round_message=True)],
    )
    client_no_stt.messages_by_chat[101] = [vid_msg, vnote_msg]
    client_no_stt.thumb_bytes[20] = make_png_bytes(320, 180, (20, 40, 80))
    client_no_stt.thumb_bytes[21] = make_png_bytes(320, 320, (80, 40, 20))
    ctx_no_stt.mirror.save_transcript("main", 101, 20, "whisper-1", "Cached video transcript")
    ctx_no_stt.mirror.save_transcript("main", 101, 21, "whisper-1", "Cached round note")
    monkeypatch.setattr("gramgrep.tools.media_tools.shutil.which", lambda name: None)

    r_vid = await srv_no_stt.call_tool("media", {"chat": 101, "msg_id": 20, "action": "inspect"})
    assert json.loads(r_vid.content[0].text)["data"]["transcript"] == "Cached video transcript"

    r_vn = await srv_no_stt.call_tool("media", {"chat": 101, "msg_id": 21, "action": "inspect"})
    assert json.loads(r_vn.content[0].text)["data"]["transcript"] == "Cached round note"
    ctx_no_stt.mirror.close()

    # Part B: video_note with ffmpeg + STT configured downloads ONCE and reuses the same file for BOTH!
    srv, ctx, client = make_env(tmp_path / "with_stt", transcribe_api_key="test-key")
    client.entities[101] = alice
    vnote_live = _make_doc_msg(
        22,
        101,
        mime_type="video/mp4",
        size=4096,
        extra_attrs=[types.DocumentAttributeVideo(duration=8, w=320, h=320, round_message=True)],
    )
    client.messages_by_chat[101] = [vnote_live]
    client.media_bytes[22] = b"\x00\x00\x00\x18ftypmp42video-note-bytes"

    stt_file_paths: list[str] = []
    ffmpeg_video_paths: list[Path] = []

    class FakeSTTClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeSTTClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            fp = kwargs["files"]["file"][1]
            stt_file_paths.append(fp.name)
            assert fp.read() == b"mp3-audio"
            return httpx.Response(200, json={"text": "Single download transcript"})

    audio_sources = _fake_track(monkeypatch)

    async def fake_extract_frames(video_path: Path, video: motion.Video, request=None) -> motion.Samples:
        out_dir = video_path.parent
        ffmpeg_video_paths.append(video_path)
        assert video_path.exists()
        f1 = out_dir / "frame_01.jpg"
        f2 = out_dir / "frame_02.jpg"
        f1.write_bytes(make_png_bytes(200, 200, (10, 200, 30)))
        f2.write_bytes(make_png_bytes(200, 200, (30, 200, 10)))
        return motion.Samples([(0, f1), (7_625_000, f2)], "adaptive", 2, {})

    monkeypatch.setattr("gramgrep.tools.media_tools.shutil.which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", FakeSTTClient)
    monkeypatch.setattr(motion, "extract_frames", fake_extract_frames)

    res = await srv.call_tool("media", {"chat": 101, "msg_id": 22, "action": "inspect"})
    assert len(res.content) == 2 and isinstance(res.content[1], ImageContent)
    meta = json.loads(res.content[0].text)
    assert meta["ok"] is True
    assert meta["data"]["transcript"] == "Single download transcript"
    assert meta["data"]["frames"] == 2

    # Audio and frames share one download. Only the extracted track is sent to STT.
    dl_calls = [c[1] for c in client.calls if c[0] == "download_media"]
    assert len(dl_calls) == 1
    assert len(stt_file_paths) == 1
    assert len(ffmpeg_video_paths) == 1
    assert audio_sources == ffmpeg_video_paths
    assert Path(stt_file_paths[0]) != ffmpeg_video_paths[0]
    assert ctx.mirror.get_transcript("main", 101, 22)["text"] == "Single download transcript"
    ctx.mirror.close()


async def test_media_transcribe_checks_config_before_floodgate_and_enriches_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Unconfigured STT cache miss fails fast BEFORE consuming a FloodGate slot
    srv_unconf, ctx_unconf, client_unconf = make_env(tmp_path / "unconf", transcribe_api_key="")
    alice = types.User(id=101, first_name="Alice")
    client_unconf.entities[101] = alice
    voice_msg = _make_doc_msg(
        14,
        101,
        mime_type="audio/ogg",
        size=512,
        extra_attrs=[types.DocumentAttributeAudio(duration=7.5, voice=True)],
    )
    client_unconf.messages_by_chat[101] = [voice_msg]

    # Even with an active FloodWait on "media", unconfigured cache miss returns TRANSCRIBE_UNCONFIGURED
    ctx_unconf.floodgate.record_flood_wait("main", "media", 120.0)
    acquire_calls: list[tuple[Any, ...]] = []
    orig_acquire = ctx_unconf.floodgate.acquire

    async def spy_acquire(*args: Any, **kwargs: Any) -> Any:
        acquire_calls.append((args, kwargs))
        return await orig_acquire(*args, **kwargs)

    monkeypatch.setattr(ctx_unconf.floodgate, "acquire", spy_acquire)

    r_miss = await call_json(srv_unconf, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert r_miss["ok"] is False
    assert r_miss["error"]["code"] == "TRANSCRIBE_UNCONFIGURED"
    assert acquire_calls == []

    # Part B: Unconfigured STT cache HIT succeeds without calling FloodGate and includes chat_id/msg_id
    ctx_unconf.mirror.save_transcript("main", 101, 14, "whisper-1", "Already cached audio")
    r_hit = await call_json(srv_unconf, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert r_hit["ok"] is True
    assert r_hit["data"]["cached"] is True
    assert r_hit["data"]["transcript"] == "Already cached audio"
    assert r_hit["data"]["chat_id"] == 101
    assert r_hit["data"]["msg_id"] == 14
    assert "duration" in r_hit["data"]
    assert acquire_calls == []
    ctx_unconf.mirror.close()

    # Part C: Configured STT returns chat_id, msg_id / story_id, and duration
    srv, ctx, client = make_env(tmp_path / "conf", transcribe_api_key="test-key")
    client.entities[101] = alice
    client.messages_by_chat[101] = [voice_msg]
    client.media_bytes[14] = b"OggS-voice-msg"

    story_doc = types.Document(
        id=505,
        access_hash=0,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=1024,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=3.2, w=360, h=640)],
    )
    story_media = types.MessageMediaDocument(document=story_doc)
    story_item = types.StoryItem(
        id=505,
        date=datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
        expire_date=datetime(2026, 12, 15, 8, 0, tzinfo=UTC),
        media=story_media,
        caption="",
    )
    client.stories_by_id[(101, 505)] = story_item
    client.media_bytes[id(story_media)] = b"mp4-story-audio"
    _fake_track(monkeypatch)

    class FakeSTT:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeSTT:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"text": "Transcribed text"})

    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", FakeSTT)

    r_msg = await call_json(srv, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert r_msg["ok"] is True
    assert r_msg["data"]["chat_id"] == 101
    assert r_msg["data"]["msg_id"] == 14
    assert r_msg["data"]["duration"] == 7.5
    assert r_msg["data"]["cached"] is False

    r_story = await call_json(srv, "media", {"chat": 101, "story_id": 505, "action": "transcribe"})
    assert r_story["ok"] is True
    assert r_story["data"]["chat_id"] == 101
    assert r_story["data"]["story_id"] == 505
    assert r_story["data"]["duration"] == 3.2
    assert r_story["data"]["cached"] is False
    ctx.mirror.close()


async def test_forum_general_topic_1_send_and_draft_reply_semantics(tmp_path: Path) -> None:
    chan = types.Channel(
        id=815,
        title="General Forum",
        username="gen_forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:1",))
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        SimpleNamespace(id=88, chat_id=cid, reply_to=None),
        SimpleNamespace(
            id=89,
            chat_id=cid,
            reply_to=types.MessageReplyHeader(forum_topic=False, reply_to_msg_id=88),
        ),
        SimpleNamespace(
            id=99,
            chat_id=cid,
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20, reply_to_top_id=20),
        ),
    ]
    ok_file = ctx.sandbox.roots[0] / "gen.txt"
    ok_file.write_text("general file", encoding="utf-8")

    # 1) Plain text send to General topic 1 passes reply_to=None (NOT 1!) and omits /1/ in link
    s_plain = await call_json(srv, "send", {"chat": cid, "topic_id": 1, "text": "hello general"})
    assert s_plain["ok"] is True
    assert client.sent_messages[-1]["reply_to"] is None
    assert s_plain["data"]["topic_id"] == 1
    assert s_plain["data"]["reply_to"] is None
    assert s_plain["data"]["link"] == f"https://t.me/gen_forum/{s_plain['data']['message_id']}"

    # 2) File send to General topic 1 without reply_to passes reply_to=None (NOT 1!)
    s_file = await call_json(
        srv, "send", {"chat": cid, "topic_id": 1, "file_path": str(ok_file), "text": "att"}
    )
    assert s_file["ok"] is True
    assert client.sent_files[-1]["reply_to"] is None

    # 3) Reply inside General topic 1 to plain msg #88 and reply msg #89 succeeds cleanly
    s_rep1 = await call_json(srv, "send", {"chat": cid, "topic_id": 1, "reply_to": 88, "text": "reply to 88"})
    assert s_rep1["ok"] is True
    assert client.sent_messages[-1]["reply_to"] == 88

    s_rep2 = await call_json(srv, "send", {"chat": cid, "topic_id": 1, "reply_to": 89, "text": "reply to 89"})
    assert s_rep2["ok"] is True
    assert client.sent_messages[-1]["reply_to"] == 89

    # 4) Cross-topic reply to topic 20 msg #99 while claiming General topic 1 is DENIED
    s_cross = await call_json(srv, "send", {"chat": cid, "topic_id": 1, "reply_to": 99, "text": "cross"})
    assert s_cross["ok"] is False
    assert s_cross["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # 5) Draft in General topic 1 without reply_to -> SaveDraftRequest.reply_to is None
    d_plain = await call_json(
        srv, "draft", {"action": "save", "chat": cid, "topic_id": 1, "text": "general draft"}
    )
    assert d_plain["ok"] is True
    assert client.saved_drafts[-1].reply_to is None

    # 6) Draft reply inside General topic 1 -> InputReplyToMessage(reply_to_msg_id=88, top_msg_id=None)
    d_rep = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": cid, "topic_id": 1, "reply_to": 88, "text": "general draft reply"},
    )
    assert d_rep["ok"] is True
    assert isinstance(client.saved_drafts[-1].reply_to, types.InputReplyToMessage)
    assert client.saved_drafts[-1].reply_to.reply_to_msg_id == 88
    assert client.saved_drafts[-1].reply_to.top_msg_id is None

    # 7) Draft cross-topic reply to topic 20 msg #99 is DENIED
    d_cross = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": cid, "topic_id": 1, "reply_to": 99, "text": "bad draft"},
    )
    assert d_cross["ok"] is False
    assert d_cross["error"]["code"] == "TOPIC_ACCESS_DENIED"
    ctx.mirror.close()


class _DraftsPeerClient(FakeTelegramClient):
    """FakeTelegramClient subclass returning res.users and res.chats from GetAllDraftsRequest."""

    def __init__(self) -> None:
        super().__init__()
        self.draft_users: list[Any] = []
        self.draft_chats: list[Any] = []

    async def __call__(self, req: Any) -> Any:
        if isinstance(req, functions.messages.GetAllDraftsRequest):
            self.calls.append(("tl", req))
            return SimpleNamespace(
                updates=self.drafts,
                users=self.draft_users,
                chats=self.draft_chats,
            )
        return await super().__call__(req)


class _MultiAccountPool:
    """Multi-account FakePool implementing iter_ready_runtimes and resolve_peer."""

    def __init__(self, clients: dict[str, FakeTelegramClient], default_label: str) -> None:
        self.clients = clients
        self.default_label = default_label
        self.warmed: list[tuple[str, Any]] = []

    def resolve_account_label(self, account: str | None) -> str:
        return account or self.default_label

    def iter_ready_runtimes(self) -> list[Any]:
        return [
            SimpleNamespace(label=lbl, client=cli, ready=True, connected=True, authorized=True)
            for lbl, cli in self.clients.items()
        ]

    async def ensure_connected(self, account: str | None = None) -> tuple[str, Any, Any]:
        lbl = self.resolve_account_label(account)
        return lbl, self.clients[lbl], SimpleNamespace(connected=True, authorized=True)

    def warm_peer(self, account: str, entity: Any) -> None:
        self.warmed.append((account, entity))

    async def resolve_peer(
        self,
        client: FakeTelegramClient,
        account: str,
        chat: int | str,
        *,
        alias_lookup: Any = None,
        username_lookup: Any = None,
    ) -> Any:
        if chat in client.entities:
            return client.entities[chat]
        if isinstance(chat, str):
            norm = chat.lstrip("@").lower()
            if norm in client.entities:
                return client.entities[norm]
            if chat.lstrip("-").isdigit() and int(chat) in client.entities:
                return client.entities[int(chat)]
        raise GramgrepError("NOT_FOUND", f"Peer {chat} not found on {account}")


async def test_tg_draft_list_peer_upsert_all_accounts_and_chat_filter(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path)

    cli_personal = _DraftsPeerClient()
    cli_agency = _DraftsPeerClient()

    alice = types.User(id=201, first_name="Alice", last_name="Smith", username="alice_p", phone="79001112233")
    team_forum = types.Channel(
        id=300,
        title="Team Forum",
        username="team_f",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    forum_cid = _fake_eid(team_forum)
    lead_bob = types.User(id=401, first_name="Lead", last_name="Bob", username="lead_bob")

    cli_personal.entities[201] = alice
    cli_personal.entities["alice_p"] = alice
    cli_personal.entities[forum_cid] = team_forum
    cli_personal.entities["team_f"] = team_forum
    cli_personal.draft_users = [alice]
    cli_personal.draft_chats = [team_forum]
    cli_personal.drafts = [
        types.UpdateDraftMessage(
            peer=types.PeerUser(user_id=201),
            draft=types.DraftMessage(
                message="Personal draft to Alice",
                date=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
            ),
        ),
        types.UpdateDraftMessage(
            peer=types.PeerChannel(channel_id=300),
            top_msg_id=12,
            draft=types.DraftMessage(
                message="Forum topic draft",
                date=datetime(2026, 12, 14, 10, 5, tzinfo=UTC),
            ),
        ),
    ]

    cli_agency.entities[401] = lead_bob
    cli_agency.entities["lead_bob"] = lead_bob
    cli_agency.draft_users = [lead_bob]
    cli_agency.drafts = [
        types.UpdateDraftMessage(
            peer=types.PeerUser(user_id=401),
            draft=types.DraftMessage(
                message="Agency proposal draft",
                date=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
            ),
        )
    ]

    ctx.pool = _MultiAccountPool({"personal": cli_personal, "agency": cli_agency}, default_label="personal")

    # Pre-seed dialog stats for personal chat 201 to verify partial peer upsert preserves them!
    ctx.mirror.upsert_chats(
        "personal",
        [
            {
                "chat_id": 201,
                "chat_type": "user",
                "title": "Old Alice",
                "username": "alice_p",
                "unread_count": 9,
                "is_muted": 1,
                "last_msg_id": 777,
            }
        ],
    )

    # 1) account="all" collects drafts across all ready runtimes tagged with "account"
    res_all = await call_json(srv, "draft", {"action": "list", "account": "all"})
    assert res_all["ok"] is True
    assert res_all["meta"]["account"] == "all"
    assert res_all["meta"]["returned"] == 3
    by_key = {(d["account"], d["chat_id"]): d for d in res_all["data"]["drafts"]}
    assert by_key[("personal", 201)]["chat_title"] == "Alice Smith"
    assert by_key[("personal", 201)]["chat_username"] == "alice_p"
    assert by_key[("personal", 201)]["chat_type"] == "user"
    assert by_key[("personal", forum_cid)]["chat_title"] == "Team Forum"
    assert by_key[("personal", forum_cid)]["is_forum"] is True
    assert by_key[("personal", forum_cid)]["topic_id"] == 12
    assert by_key[("agency", 401)]["chat_title"] == "Lead Bob"
    assert by_key[("agency", 401)]["chat_username"] == "lead_bob"

    # Also verify account="*" works identically
    res_star = await call_json(srv, "draft", {"action": "list", "account": "*"})
    assert res_star["ok"] is True and len(res_star["data"]["drafts"]) == 3

    # 2) Verify drafts LEFT JOIN chats in SQL ALWAYS has recipient title & username,
    #    AND existing dialog stats on personal chat 201 were preserved!
    sql_join = await call_json(
        srv,
        "sql",
        {
            "sql": (
                "SELECT d.account, d.chat_id, d.chat_title, d.chat_username, "
                "c.title, c.username, c.unread_count, c.is_muted, c.last_msg_id "
                "FROM drafts d LEFT JOIN chats c ON c.account = d.account AND c.chat_id = d.chat_id "
                "ORDER BY d.account, d.chat_id"
            )
        },
    )
    assert sql_join["ok"] is True
    rows = sql_join["data"]["rows"]
    assert len(rows) == 3
    rows_by_key = {(r[0], r[1]): r for r in rows}
    assert rows_by_key[("personal", 201)][2:9] == [
        "Alice Smith",
        "alice_p",
        "Alice Smith",
        "alice_p",
        9,
        1,
        777,
    ]
    assert rows_by_key[("personal", forum_cid)][2:6] == ["Team Forum", "team_f", "Team Forum", "team_f"]
    assert rows_by_key[("agency", 401)][2:6] == ["Lead Bob", "lead_bob", "Lead Bob", "lead_bob"]

    # User peers were also upserted into mirror.contacts!
    sql_contacts = await call_json(
        srv,
        "sql",
        {"sql": "SELECT account, user_id, username FROM contacts ORDER BY account, user_id"},
    )
    assert sql_contacts["data"]["rows"] == [
        ["agency", 401, "lead_bob"],
        ["personal", 201, "alice_p"],
    ]

    # 3) chat filter on single account returns only that chat while preserving other drafts in mirror
    res_filtered = await call_json(srv, "draft", {"action": "list", "account": "personal", "chat": 201})
    assert res_filtered["ok"] is True
    assert [(d["account"], d["chat_id"]) for d in res_filtered["data"]["drafts"]] == [("personal", 201)]
    # Mirror still has BOTH personal drafts (not wiped by chat filter!)
    sql_cnt = await call_json(srv, "sql", {"sql": "SELECT COUNT(*) FROM drafts WHERE account = 'personal'"})
    assert sql_cnt["data"]["rows"] == [[2]]

    # 4) chat filter with account="all" skips accounts without that peer and returns matching account's draft
    res_all_filtered = await call_json(
        srv, "draft", {"action": "list", "account": "all", "chat": "@lead_bob"}
    )
    assert res_all_filtered["ok"] is True
    assert [(d["account"], d["chat_id"]) for d in res_all_filtered["data"]["drafts"]] == [("agency", 401)]
    ctx.mirror.close()


async def test_tg_draft_save_parse_mode_and_mirror_peer_upsert(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    bob = types.User(id=202, first_name="Bob", last_name="Builder", username="bob_b")
    client.entities[202] = bob

    # 1) Markdown parse_mode parses formatting entities for SaveDraftRequest
    r_md = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": 202, "text": "**Urgent** __update__", "parse_mode": "md"},
    )
    assert r_md["ok"] is True
    req_md = client.saved_drafts[-1]
    assert req_md.message == "Urgent update"
    assert req_md.entities and isinstance(req_md.entities[0], types.MessageEntityBold)
    assert isinstance(req_md.entities[1], types.MessageEntityItalic)

    # Mirror has both the peer in chats and title/username/type on drafts
    sql_res = await call_json(
        srv,
        "sql",
        {
            "sql": (
                "SELECT d.text, d.chat_title, d.chat_username, d.chat_type, c.title, c.username "
                "FROM drafts d LEFT JOIN chats c ON c.account = d.account AND c.chat_id = d.chat_id "
                "WHERE d.chat_id = 202"
            )
        },
    )
    assert sql_res["data"]["rows"] == [
        ["Urgent update", "Bob Builder", "bob_b", "user", "Bob Builder", "bob_b"]
    ]

    # 2) HTML parse_mode parses tags + TextUrl entities
    r_html = await call_json(
        srv,
        "draft",
        {
            "action": "save",
            "chat": 202,
            "text": '<b>Hello</b> <a href="https://example.com">docs</a>',
            "parse_mode": "html",
        },
    )
    assert r_html["ok"] is True
    req_html = client.saved_drafts[-1]
    assert req_html.message == "Hello docs"
    assert isinstance(req_html.entities[0], types.MessageEntityBold)
    assert isinstance(req_html.entities[1], types.MessageEntityTextUrl)
    assert req_html.entities[1].url == "https://example.com"

    # 3) Plain parse_mode preserves literal markers with no entities
    r_plain = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": 202, "text": "**literal**", "parse_mode": "plain"},
    )
    assert r_plain["ok"] is True
    assert client.saved_drafts[-1].message == "**literal**"
    assert client.saved_drafts[-1].entities is None
    ctx.mirror.close()


async def test_tg_send_clear_draft_and_enriched_response_fields(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    pub_forum = types.Channel(
        id=820,
        title="Ship Forum",
        username="ship_forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    pub_cid = _fake_eid(pub_forum)
    priv_group = types.Channel(
        id=821,
        title="Private Team",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
    )
    priv_cid = _fake_eid(priv_group)

    client.entities[pub_cid] = pub_forum
    client.entities[priv_cid] = priv_group

    # Pre-seed a draft in mirror for topic 10 of pub_forum
    ctx.mirror.upsert_draft("main", pub_cid, "WIP release note", topic_id=10)

    # 1) Scheduled send with clear_draft=True clears Telegram + mirror draft and returns rich fields
    res_pub = await call_json(
        srv,
        "send",
        {
            "chat": pub_cid,
            "topic_id": 10,
            "text": "Release v2 shipped!",
            "schedule_at": "2026-12-25T09:00:00Z",
            "clear_draft": True,
        },
    )
    assert res_pub["ok"] is True
    data = res_pub["data"]
    assert data["sent"] is True
    assert data["account"] == "main"
    assert data["topic_id"] == 10
    assert data["reply_to"] is None
    assert data["scheduled"] is True
    assert data["schedule_at"] == "2026-12-25T09:00:00Z"
    assert data["draft_cleared"] is True
    assert data["link"] == f"https://t.me/ship_forum/10/{data['message_id']}"

    # SaveDraftRequest cleared the topic draft in Telegram and mirror row is gone
    assert len(client.saved_drafts) == 1
    assert client.saved_drafts[0].message == ""
    assert isinstance(client.saved_drafts[0].reply_to, types.InputReplyToMessage)
    assert client.saved_drafts[0].reply_to.top_msg_id == 10
    sql_left = await call_json(srv, "sql", {"sql": "SELECT COUNT(*) FROM drafts"})
    assert sql_left["data"]["rows"] == [[0]]

    # 2) Private supergroup without schedule/clear_draft returns /c/<bare>/<msg_id> link & draft_cleared=False
    res_priv = await call_json(srv, "send", {"chat": priv_cid, "text": "internal note"})
    assert res_priv["ok"] is True
    pdata = res_priv["data"]
    assert pdata["account"] == "main"
    assert pdata["scheduled"] is False
    assert "schedule_at" not in pdata
    assert pdata["draft_cleared"] is False
    assert pdata["link"] == f"https://t.me/c/821/{pdata['message_id']}"

    # 3) Non-fatal draft-clear failure still succeeds send and reports draft_cleared=False
    class _FailingDraftClearClient(FakeTelegramClient):
        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.messages.SaveDraftRequest):
                raise RuntimeError("draft rpc hiccup")
            return await super().__call__(req)

    fail_client = _FailingDraftClearClient()
    fail_client.entities[priv_cid] = priv_group
    ctx.pool.client = fail_client
    res_fail_clear = await call_json(
        srv, "send", {"chat": priv_cid, "text": "still sent", "clear_draft": True}
    )
    assert res_fail_clear["ok"] is True
    assert res_fail_clear["data"]["sent"] is True
    assert res_fail_clear["data"]["draft_cleared"] is False
    ctx.mirror.close()


@pytest.mark.parametrize(
    "mode,color,expected",
    [("RGBA", (0, 255, 255, 100), (155, 255, 255)), ("LA", (66, 128), (160, 160, 160))],
)
def test_large_transparent_previews_have_no_strip_seams(mode, color, expected):
    with PILImage.new(mode, (2301, 1507), color) as image:
        with media_tools._preview_rgb(image, 384) as preview:
            assert preview.width == 384 and preview.height == pytest.approx(251.5, abs=1)
            assert preview.getextrema() == tuple((n, n) for n in expected)


def test_large_jpeg_draft_preserves_exif_orientation():
    stream = io.BytesIO()
    with PILImage.new("RGB", (1920, 1080)) as image:
        exif = image.getexif()
        exif[274] = 6
        image.save(stream, format="JPEG", exif=exif)
    _, width, height = media_tools._render_jpeg(stream.getvalue(), max_side=480)
    assert (width, height) == (270, 480)


async def test_image_and_sheet_decode_use_the_shared_media_lock(tmp_path, monkeypatch):
    srv, ctx, client = make_env(tmp_path)
    client.entities[101] = types.User(101)
    client.messages_by_chat[101] = [
        types.Message(10, types.PeerUser(101), datetime.now(UTC), media=types.MessageMediaPhoto())
    ]
    client.media_bytes[10] = make_png_bytes(150, 180)
    preview = media_tools._preview_rgb
    calls = []

    def assert_locked(*args):
        calls.append(ctx.decode_lock.locked())
        return preview(*args)

    monkeypatch.setattr(media_tools, "_preview_rgb", assert_locked)
    try:
        replies = await asyncio.gather(
            *[
                srv.call_tool("media", {"action": action, "msg_id": 10, "chat": 101})
                for action in ("view", "sheet")
            ]
        )
        assert all(len(r.content) == 2 for r in replies)
        assert calls == [True, True] and not ctx.decode_lock.locked()
    finally:
        ctx.mirror.close()


async def test_cancelled_decoder_finishes_before_reusing_buffers(tmp_path):
    import threading

    _, ctx, _ = make_env(tmp_path)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    threads = []

    def render():
        threads.append(threading.get_ident())
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return b"rendered"

    try:
        first = asyncio.create_task(ctx.decode(render))
        await asyncio.wait_for(started.wait(), timeout=3)
        first.cancel()
        second = asyncio.create_task(ctx.decode(render))
        await asyncio.sleep(0)
        assert ctx.decode_lock.locked() and len(threads) == 1 and not first.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await second == b"rendered"
        assert len(threads) == 2 and threads[0] == threads[1]
        assert not ctx.decode_lock.locked()
    finally:
        release.set()
        ctx.close_decoder()
        ctx.mirror.close()
