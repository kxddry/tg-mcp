"""Media tool implementation: media (info, view, sheet, download, transcribe, inspect)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import secrets
import shutil
import stat
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import httpx
from mcp.server.mcpserver import Image
from mcp.types import TextContent
from PIL import Image as PILImage
from PIL import ImageDraw, ImageOps
from pypdf import PdfReader
from telethon import errors as tl_errors
from telethon.tl import functions, types

from gramgrep import motion
from gramgrep.documents import TEXT_LIMIT, document_kind, inspect_archive, read_text
from gramgrep.models import CallTimer, GramgrepError, RateLimitSnapshot, ok_response, positive_id
from gramgrep.motion_cache import Preview
from gramgrep.motion_selection import Inspection
from gramgrep.security import PathSandbox, require_tool_enabled, sanitize_name, sanitize_text
from gramgrep.speech import normalize_segments
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import (
    acquire_client,
    entity_id,
    entity_title,
    entity_username,
    extract_media_info,
    extract_topic_id,
    media_kind,
    media_source_id,
    message_peer_id,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_story,
    unwrap_error,
    utc_iso,
)

if os.name == "nt":
    from gramgrep import windows_files

# Block Pillow decompression bombs under tight RAM limits.
if PILImage is not None:
    PILImage.MAX_IMAGE_PIXELS = 25_000_000

# Strict pre-download and post-download byte caps to prevent OOM.
_MOTION_TYPES = {"video", "video_note", "animation"}
MAX_VIEW_BYTES = 20 * 1024 * 1024
MAX_INSPECT_BYTES = 25 * 1024 * 1024
MAX_TRANSCRIBE_BYTES = 25 * 1024 * 1024
MAX_SHEET_ITEM_BYTES = 15 * 1024 * 1024
MAX_SHEET_ITEMS = 16

_MAX_INSPECT_TEXT_BYTES = TEXT_LIMIT
_MAX_VIEW_DIM = 1280
_MAX_SHEET_ITEMS = MAX_SHEET_ITEMS
_MAX_FEED_INFO_ITEMS = 50
_MAX_TARGETS_SHEET = 16
_MAX_TARGETS_TRANSCRIBE = 10
_MAX_TARGETS_INFO = 30
_SHEET_TILE_SIZE = 320  # <= 384x384 per tile
_COPY_CHUNK_BYTES = 64 * 1024
_ALL_ACCOUNTS_SENTINELS: frozenset[str] = frozenset({"all", "*"})
_STORIES_FEED_SENTINELS: frozenset[str] = frozenset({"feed", "stories_feed"})
_INPUT_PEER_TYPES = (
    types.InputPeerChannel,
    types.InputPeerChat,
    types.InputPeerUser,
    types.InputPeerSelf,
)

_RATE_LIMIT_CLASS_NAMES = {
    "FloodWaitError",
    "FloodPremiumWaitError",
    "SlowModeWaitError",
}
_UNAVAILABLE_STORY_TYPES = tuple(
    t
    for t in (getattr(types, "StoryItemDeleted", None), getattr(types, "StoryItemSkipped", None))
    if t is not None
)
_UNAVAILABLE_STORY_NAMES = {"StoryItemDeleted", "StoryItemSkipped"}
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,12}$")

_TEXT_MIMES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
    "application/x-sh",
    "application/sql",
}
_TEXT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".mdx",
    ".rst",
    ".jsonl",
    ".json",
    ".csv",
    ".tsv",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".html",
    ".css",
    ".sql",
    ".sh",
    ".log",
    ".ini",
    ".cfg",
    ".env",
    ".rs",
    ".go",
    ".java",
    ".c",
    ".cpp",
    ".h",
}


def _is_rate_limit_exc(exc: BaseException) -> bool:
    """Return True if exc is a Telegram FloodWait or FloodGate rate-limit error."""
    if isinstance(exc, GramgrepError):
        return exc.code in {"RATE_LIMITED", "FLOOD_WAIT"}
    if isinstance(
        exc,
        (tl_errors.FloodWaitError, tl_errors.FloodPremiumWaitError, tl_errors.SlowModeWaitError),
    ):
        return True
    return type(exc).__name__ in _RATE_LIMIT_CLASS_NAMES


def _is_unavailable_story(story: Any) -> bool:
    """Return True for missing, deleted, or skipped Telegram story objects."""
    if story is None:
        return True
    if _UNAVAILABLE_STORY_TYPES and isinstance(story, _UNAVAILABLE_STORY_TYPES):
        return True
    return type(story).__name__ in _UNAVAILABLE_STORY_NAMES


def _check_media_size(info: dict[str, Any] | None, max_bytes: int) -> None:
    """Enforce strict byte cap before downloading when metadata reports size."""
    if not info:
        return
    size = info.get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size > max_bytes:
        raise GramgrepError(
            "MEDIA_TOO_LARGE",
            f"Media size ({size} bytes) exceeds allowed limit of {max_bytes} bytes.",
            detail={"size": size, "max_bytes": max_bytes},
        )


def _extract_photo_obj(obj: Any) -> Any | None:
    if obj is None:
        return None
    if isinstance(obj, types.Photo):
        return obj
    media = getattr(obj, "media", None)
    if media is not None:
        if isinstance(media, types.Photo):
            return media
        inner = getattr(media, "photo", None)
        if inner is not None:
            return inner
    inner = getattr(obj, "photo", None)
    if inner is not None:
        return inner
    if hasattr(obj, "video_sizes") and hasattr(obj, "sizes"):
        return obj
    return None


def _has_video_sizes(obj: Any) -> bool:
    photo = _extract_photo_obj(obj)
    return bool(getattr(photo, "video_sizes", None)) if photo is not None else False


def _static_size_sort_key(size: Any) -> tuple[int, int]:
    if isinstance(size, types.PhotoSize):
        return (
            int(getattr(size, "size", 0) or 0),
            int(getattr(size, "w", 0) or 0) * int(getattr(size, "h", 0) or 0),
        )
    if isinstance(size, types.PhotoSizeProgressive):
        szs = getattr(size, "sizes", None) or []
        max_sz = max((int(x) for x in szs), default=0)
        return (
            max_sz,
            int(getattr(size, "w", 0) or 0) * int(getattr(size, "h", 0) or 0),
        )
    if isinstance(size, types.PhotoCachedSize):
        raw = getattr(size, "bytes", b"") or b""
        return (
            len(raw),
            int(getattr(size, "w", 0) or 0) * int(getattr(size, "h", 0) or 0),
        )
    if isinstance(size, types.PhotoStrippedSize):
        raw = getattr(size, "bytes", b"") or b""
        return (len(raw), 0)
    return (0, 0)


def _pick_static_photo_thumb(obj: Any) -> Any:
    """When a Photo has video_sizes, pick the largest static photo thumb so Telethon downloads JPEG, not MP4."""
    photo = _extract_photo_obj(obj)
    if photo is None or not getattr(photo, "video_sizes", None):
        return None

    sizes = list(getattr(photo, "sizes", None) or [])
    preferred = [
        s
        for s in sizes
        if isinstance(s, (types.PhotoSize, types.PhotoSizeProgressive, types.PhotoCachedSize))
    ]
    if preferred:
        best = max(preferred, key=_static_size_sort_key)
    else:
        stripped = [s for s in sizes if isinstance(s, types.PhotoStrippedSize)]
        if not stripped:
            return None
        best = max(stripped, key=_static_size_sort_key)

    # Telethon 1.46's DownloadMethods._get_thumb does not include PhotoSizeProgressive
    # in its isinstance(thumb, (...)) check and returns None for an instance; passing
    # its `type` string (or sorted index on collision with PhotoSizeEmpty) resolves it cleanly.
    if isinstance(best, types.PhotoSizeProgressive):
        best_type = getattr(best, "type", None)
        has_empty_collision = any(
            isinstance(s, types.PhotoSizeEmpty) and getattr(s, "type", None) == best_type for s in sizes
        )
        if isinstance(best_type, str) and best_type and not has_empty_collision:
            return best_type
        all_thumbs = [
            s
            for s in (sizes + list(getattr(photo, "video_sizes", None) or []))
            if not isinstance(s, types.PhotoPathSize)
        ]

        def _tl_sort_key(t: Any) -> tuple[int, int]:
            if isinstance(t, (types.PhotoStrippedSize, types.PhotoCachedSize)):
                return 1, len(getattr(t, "bytes", b"") or b"")
            if isinstance(t, types.PhotoSize):
                return 1, int(getattr(t, "size", 0) or 0)
            if isinstance(t, types.PhotoSizeProgressive):
                return 1, max(getattr(t, "sizes", None) or [0])
            if isinstance(t, types.VideoSize):
                return 2, int(getattr(t, "size", 0) or 0)
            return 0, 0

        all_thumbs.sort(key=_tl_sort_key)
        for idx, item in enumerate(all_thumbs):
            if item is best:
                return idx
        return best_type or best

    return best


def _extract_document_obj(obj: Any) -> Any | None:
    if obj is None:
        return None
    if isinstance(obj, types.Document):
        return obj
    media = getattr(obj, "media", None)
    if media is not None:
        if isinstance(media, types.Document):
            return media
        inner = getattr(media, "document", None)
        if inner is not None:
            return inner
    inner = getattr(obj, "document", None)
    if inner is not None:
        return inner
    if hasattr(obj, "thumbs") and hasattr(obj, "mime_type"):
        return obj
    return None


def _pick_static_document_thumb(obj: Any) -> Any:
    """Pick the largest static PhotoSize-family thumbnail on a Document (never a VideoSize)."""
    doc = _extract_document_obj(obj)
    if doc is None:
        return None
    thumbs = list(getattr(doc, "thumbs", None) or [])
    if not thumbs:
        return None

    preferred = [
        t
        for t in thumbs
        if isinstance(t, (types.PhotoSize, types.PhotoSizeProgressive, types.PhotoCachedSize))
    ]
    if preferred:
        best = max(preferred, key=_static_size_sort_key)
    else:
        stripped = [t for t in thumbs if isinstance(t, types.PhotoStrippedSize)]
        if not stripped:
            return None
        best = max(stripped, key=_static_size_sort_key)

    if isinstance(best, types.PhotoSizeProgressive):
        best_type = getattr(best, "type", None)
        has_empty_collision = any(
            isinstance(t, types.PhotoSizeEmpty) and getattr(t, "type", None) == best_type for t in thumbs
        )
        if isinstance(best_type, str) and best_type and not has_empty_collision:
            return best_type
        all_thumbs = [t for t in thumbs if not isinstance(t, types.PhotoPathSize)]

        def _tl_sort_key(t: Any) -> tuple[int, int]:
            if isinstance(t, (types.PhotoStrippedSize, types.PhotoCachedSize)):
                return 1, len(getattr(t, "bytes", b"") or b"")
            if isinstance(t, types.PhotoSize):
                return 1, int(getattr(t, "size", 0) or 0)
            if isinstance(t, types.PhotoSizeProgressive):
                return 1, max(getattr(t, "sizes", None) or [0])
            if isinstance(t, types.VideoSize):
                return 2, int(getattr(t, "size", 0) or 0)
            return 0, 0

        all_thumbs.sort(key=_tl_sort_key)
        for idx, item in enumerate(all_thumbs):
            if item is best:
                return idx
        return best_type or best

    return best


def _is_all_accounts(account: str | None) -> bool:
    return isinstance(account, str) and account.strip().lower() in _ALL_ACCOUNTS_SENTINELS


def _is_stories_feed_chat(chat: int | str | None) -> bool:
    return isinstance(chat, str) and chat.strip().lower() in _STORIES_FEED_SENTINELS


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Cursor payload must be a JSON object")
        return payload
    except Exception as exc:
        raise GramgrepError("INVALID_CURSOR", "Malformed pagination cursor.") from exc


def _parse_date_bound(raw: str, *, end_of_day: bool = False) -> datetime:
    text = raw.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as exc:
            raise GramgrepError("INVALID_DATE", f"Invalid date '{raw}'. Use YYYY-MM-DD or ISO-8601.") from exc
        if end_of_day:
            return dt + timedelta(days=1) - timedelta(microseconds=1)
        return dt
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GramgrepError("INVALID_DATE", f"Invalid date '{raw}'. Use YYYY-MM-DD or ISO-8601.") from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _dt_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            return None
    return None


def _dt_sort_ts(value: Any) -> float:
    dt = _dt_utc(value)
    return float(dt.timestamp()) if dt is not None else 0.0


def _msg_in_topics(msg: Any, allowed_topics: set[int], *, is_forum: bool = False) -> bool:
    return extract_topic_id(msg, is_forum=is_forum) in allowed_topics


async def _get_ready_runtimes(ctx: AppContext) -> list[tuple[str, Any, Any]]:
    iter_ready = getattr(ctx.pool, "iter_ready_runtimes", None)
    if callable(iter_ready):
        runtimes = [rt for rt in iter_ready() if getattr(rt, "client", None) is not None]
        if not runtimes:
            raise GramgrepError("ACCOUNT_UNAVAILABLE", "No ready Telegram accounts are connected.")
        return [(rt.label, rt.client, rt) for rt in runtimes]
    label, client, rt = await acquire_client(ctx, None)
    return [(label, client, rt)]


async def _resolve_input_peer(client: Any, entity: Any) -> Any:
    if isinstance(entity, _INPUT_PEER_TYPES):
        return entity
    get_input = getattr(client, "get_input_entity", None)
    if callable(get_input):
        try:
            return await get_input(entity)
        except Exception:
            return entity
    return entity


def _sheet_grid_dims(n: int) -> tuple[int, int]:
    cols = min(4, max(1, math.ceil(math.sqrt(n))))
    rows = math.ceil(n / cols)
    return cols, rows


def _make_placeholder_tile(text: str, *, tile_size: int = _SHEET_TILE_SIZE) -> PILImage.Image:
    """Create a small bounded RGB placeholder tile for media without a static thumbnail."""
    side = min(int(tile_size), 384) - 4
    tile = PILImage.new("RGB", (side, side), (38, 40, 48))
    draw = ImageDraw.Draw(tile)
    draw.rectangle([2, 2, side - 3, side - 3], outline=(90, 96, 115), width=2)
    draw.text((12, side // 2 - 6), text[:32], fill=(220, 224, 235))
    return tile


def _pick_audio_ext(info: dict[str, Any] | None) -> str:
    ext = ".ogg"
    mime = (info or {}).get("mime", "")
    fname = (info or {}).get("filename")
    if fname and "." in fname:
        ext = _safe_ext(Path(fname).suffix) or ext
    elif "mp4" in mime:
        ext = ".mp4"
    elif "mpeg" in mime or "mp3" in mime:
        ext = ".mp3"
    elif "wav" in mime:
        ext = ".wav"
    return ext


_NON_IMAGE_VIEW_TYPES = {
    "document",
    "video",
    "video_note",
    "animation",
    "poll",
    "contact",
    "location",
    "venue",
    "webpage",
    "dice",
}


def _validate_viewable_media(target_type: str, info: dict[str, Any]) -> None:
    """Reject non-image media on action='view' with an actionable error before downloading."""
    if target_type == "profile_photo":
        return
    mtype = (info.get("type") or "").lower()
    mime = (info.get("mime") or "").lower()
    if mtype == "photo" or mime.startswith("image/"):
        return
    if mtype in {"voice", "audio"}:
        raise GramgrepError(
            "MEDIA_NOT_IMAGE",
            "Media is audio/voice; use action='transcribe' or action='download'.",
        )
    if mtype == "sticker":
        if mime and not mime.startswith("image/"):
            raise GramgrepError(
                "MEDIA_NOT_IMAGE",
                f"Media type '{mtype}' is not a static image; use action='inspect' or action='download'.",
            )
        return
    if mtype in _NON_IMAGE_VIEW_TYPES:
        raise GramgrepError(
            "MEDIA_NOT_IMAGE",
            f"Media type '{mtype}' is not an image; use action='inspect' or action='download'.",
        )


def _format_chat_file_prefix(cid: int | None) -> str:
    """Format a chat_id safely for filenames without ever producing a leading dash."""
    if cid is None:
        return "chat"
    cid_int = int(cid)
    if cid_int < 0:
        return f"c{abs(cid_int)}"
    return str(cid_int)


def _safe_filename(name: str | None, fallback: str) -> str:
    raw = (name or "").replace("\x00", "").replace("\\", "/")
    base = Path(raw).name if raw else ""
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._").lstrip("-")
    while ".." in base:
        base = base.replace("..", "_")
    base = base.strip("._").lstrip("-")
    if not base or base in {".", ".."}:
        fb = re.sub(r"[^A-Za-z0-9._-]+", "_", fallback).strip("._").lstrip("-")
        while ".." in fb:
            fb = fb.replace("..", "_")
        fb = fb.strip("._").lstrip("-")
        return fb[:120] or "media"
    return base[:120]


def _safe_ext(ext: str | None) -> str:
    if not ext:
        return ""
    cleaned = ext.strip().lower()
    return cleaned if _SAFE_EXT_RE.match(cleaned) else ""


def _to_rgb(img: PILImage.Image) -> PILImage.Image:
    """Convert any PIL image to an owned RGB copy, closing all intermediate images."""
    transposed = ImageOps.exif_transpose(img)
    owns_transposed = transposed is not img
    try:
        if transposed.mode in ("RGBA", "LA") or (
            transposed.mode == "P" and "transparency" in transposed.info
        ):
            rgba = transposed.convert("RGBA")
            try:
                bg = PILImage.new("RGB", rgba.size, (255, 255, 255))
                alpha = rgba.getchannel("A")
                try:
                    bg.paste(rgba, mask=alpha)
                finally:
                    alpha.close()
                return bg
            finally:
                rgba.close()
        if transposed.mode != "RGB":
            return transposed.convert("RGB")
        if not owns_transposed:
            return transposed.copy()
        owns_transposed = False
        return transposed
    finally:
        if owns_transposed:
            transposed.close()


def _check_image_pixels(opened: PILImage.Image) -> None:
    """Reject images exceeding PILImage.MAX_IMAGE_PIXELS before decoding pixel buffers."""
    limit = PILImage.MAX_IMAGE_PIXELS
    if limit is not None:
        pixels = max(1, int(opened.width)) * max(1, int(opened.height))
        if pixels > limit:
            raise PILImage.DecompressionBombError(
                f"Image size ({pixels} pixels) exceeds limit of {limit} pixels."
            )


def _preview_rgb(opened: PILImage.Image, side: int) -> PILImage.Image:
    """Reduce before copying, orienting and compositing large sources."""
    _check_image_pixels(opened)
    if opened.format == "JPEG":
        opened.draft("RGB", (side, side))
    ratio = max(opened.size) / side
    factor = max(1, min(int(ratio), math.ceil(ratio / 1.5)))
    if factor > 1 and opened.mode in {"RGBA", "LA"}:
        # A regular RGBA resize premultiplies the entire input into another
        # full-size buffer. Reduce aligned strips so only one such strip is live.
        width, height = opened.size
        size = math.ceil(width / factor), math.ceil(height / factor)
        strip = factor * max(1, 1_048_576 // (width * factor))
        with PILImage.new("RGB", size, "white") as reduced:
            for y in range(0, height, strip):
                with opened.crop((0, y, width, min(y + strip, height))) as region:
                    with region.reduce(factor) as band:
                        reduced.paste(band, (0, y // factor), mask=band)
            reduced.info.update(opened.info)
            reduced.thumbnail((side, side), PILImage.Resampling.LANCZOS)
            return _to_rgb(reduced)
    opened.thumbnail((side, side), PILImage.Resampling.LANCZOS)
    return _to_rgb(opened)


def _render_jpeg(
    source: Path | bytes,
    *,
    max_side: int = _MAX_VIEW_DIM,
    quality: int = 82,
) -> tuple[bytes, int, int]:
    try:
        opened_src: Any = source if isinstance(source, Path) else io.BytesIO(source)
        with PILImage.open(opened_src) as opened:
            img = _preview_rgb(opened, max_side)
            try:
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                return buf.getvalue(), img.width, img.height
            finally:
                img.close()
    except Exception as exc:
        raise GramgrepError("IMAGE_DECODE_ERROR", f"Failed to decode image: {exc}") from exc


def _load_sheet_tile(source: Path | bytes, *, tile_size: int = _SHEET_TILE_SIZE) -> PILImage.Image:
    """Decode and immediately downscale a single sheet item into a small owned RGB tile (<= 384x384)."""
    bounded = min(int(tile_size), 384)
    opened_src: Any = source if isinstance(source, Path) else io.BytesIO(source)
    with PILImage.open(opened_src) as opened:
        rgb = _preview_rgb(opened, bounded - 4)
        try:
            fitted = ImageOps.contain(
                rgb,
                (bounded - 4, bounded - 4),
                PILImage.Resampling.LANCZOS,
            )
            if fitted is rgb:
                fitted = rgb.copy()
            return fitted
        finally:
            rgb.close()


def _build_contact_sheet(
    tiles: Sequence[tuple[str, PILImage.Image | Path | bytes]],
    *,
    tile_size: int = _SHEET_TILE_SIZE,
    label_height: int = 24,
    quality: int = 82,
) -> tuple[bytes, int, int]:
    n = len(tiles)
    cols, rows = _sheet_grid_dims(n)
    cell_w = tile_size
    cell_h = tile_size + label_height
    sheet = PILImage.new("RGB", (cols * cell_w, rows * cell_h), (24, 24, 28))
    try:
        draw = ImageDraw.Draw(sheet)

        for idx, (label, item) in enumerate(tiles):
            r, c = divmod(idx, cols)
            x0 = c * cell_w
            y0 = r * cell_h
            fitted: PILImage.Image | None = None
            owns_fitted = False
            try:
                if isinstance(item, PILImage.Image):
                    if item.width <= tile_size - 4 and item.height <= tile_size - 4 and item.mode == "RGB":
                        fitted = item
                    else:
                        rgb = _to_rgb(item)
                        try:
                            fitted = ImageOps.contain(
                                rgb,
                                (tile_size - 4, tile_size - 4),
                                PILImage.Resampling.LANCZOS,
                            )
                            if fitted is rgb:
                                fitted = rgb.copy()
                            owns_fitted = True
                        finally:
                            rgb.close()
                else:
                    fitted = _load_sheet_tile(item, tile_size=tile_size)
                    owns_fitted = True

                px = x0 + (tile_size - fitted.width) // 2
                py = y0 + (tile_size - fitted.height) // 2
                sheet.paste(fitted, (px, py))
            except Exception:
                draw.rectangle(
                    [x0 + 4, y0 + 4, x0 + tile_size - 4, y0 + tile_size - 4], outline=(120, 60, 60)
                )
            finally:
                if owns_fitted and fitted is not None:
                    fitted.close()
            draw.rectangle([x0, y0 + tile_size, x0 + cell_w, y0 + cell_h], fill=(16, 16, 20))
            draw.text((x0 + 6, y0 + tile_size + 5), label[:48], fill=(235, 235, 240))

        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), sheet.width, sheet.height
    finally:
        sheet.close()


def _extract_pdf_text(source: Path | bytes) -> tuple[str, int, bool]:
    reader = PdfReader(str(source) if isinstance(source, Path) else io.BytesIO(source))
    num_pages = len(reader.pages)
    chunks: list[str] = []
    byte_count = 0
    truncated = False
    for idx, page in enumerate(reader.pages, start=1):
        txt = sanitize_text(page.extract_text() or "").strip()
        if not txt:
            continue
        piece = f"--- Page {idx} ---\n{txt}\n"
        piece_bytes = len(piece.encode("utf-8"))
        if byte_count + piece_bytes > _MAX_INSPECT_TEXT_BYTES:
            remaining = max(0, _MAX_INSPECT_TEXT_BYTES - byte_count)
            if remaining > 0:
                chunks.append(piece.encode("utf-8")[:remaining].decode("utf-8", errors="ignore"))
            truncated = True
            break
        chunks.append(piece)
        byte_count += piece_bytes
    return "".join(chunks).strip(), num_pages, truncated


def _is_download_link(path: Path) -> bool:
    if os.name != "nt":
        return path.is_symlink()
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


async def _download_to_temp_file(
    client: Any,
    downloadable: Any,
    tmp_dir: Path,
    filename: str,
    *,
    thumb: Any = None,
    max_bytes: int | None = None,
    allow_thumb_fallback: bool = True,
) -> Path:
    """Download Telegram media straight to disk inside tmp_dir and enforce max_bytes."""
    if Path(filename).name != filename or filename in {"", ".", ".."}:
        raise GramgrepError("INVALID_PATH", "Invalid temporary media filename.")
    dest_path = tmp_dir / filename
    kwargs: dict[str, Any] = {"file": str(dest_path)}
    if thumb is not None:
        kwargs["thumb"] = thumb
    try:
        res = await client.download_media(downloadable, **kwargs)
    except TypeError:
        if thumb is not None and allow_thumb_fallback:
            res = await client.download_media(downloadable, file=str(dest_path))
        else:
            raise

    if isinstance(res, (bytes, bytearray)):
        if max_bytes is not None and len(res) > max_bytes:
            raise GramgrepError(
                "MEDIA_TOO_LARGE",
                f"Downloaded media size ({len(res)} bytes) exceeds limit of {max_bytes} bytes.",
                detail={"size": len(res), "max_bytes": max_bytes},
            )
        await asyncio.to_thread(dest_path.write_bytes, bytes(res))
        return dest_path

    if not res:
        raise GramgrepError("DOWNLOAD_FAILED", "Media could not be downloaded.")

    actual_path = Path(str(res))

    def _verify_on_disk() -> int:
        if _is_download_link(actual_path) or not actual_path.resolve().is_relative_to(tmp_dir.resolve()):
            raise GramgrepError("DOWNLOAD_FAILED", "Media download left the temporary directory.")
        if not actual_path.is_file():
            raise GramgrepError("DOWNLOAD_FAILED", "Downloaded media file not found.")
        return actual_path.stat().st_size

    actual_size = await asyncio.to_thread(_verify_on_disk)
    if max_bytes is not None and actual_size > max_bytes:
        try:
            if actual_path.resolve().is_relative_to(tmp_dir.resolve()):
                await asyncio.to_thread(actual_path.unlink, True)
        except Exception:
            pass
        raise GramgrepError(
            "MEDIA_TOO_LARGE",
            f"Downloaded media size ({actual_size} bytes) exceeds limit of {max_bytes} bytes.",
            detail={"size": actual_size, "max_bytes": max_bytes},
        )
    return actual_path


def _commit_download_safely(
    src_path: Path,
    dest_dir: Path,
    final_name: str,
    sandbox: PathSandbox,
) -> tuple[Path, int]:
    """Atomically copy downloaded file into dest_dir without ever following or overwriting a symlink."""
    if "/" in final_name or "\\" in final_name or "\x00" in final_name or final_name in {"", ".", ".."}:
        raise GramgrepError("INVALID_FILENAME", f"Unsafe download filename '{final_name}'.")
    if Path(final_name).name != final_name:
        raise GramgrepError("INVALID_FILENAME", f"Unsafe download filename '{final_name}'.")

    allowed_roots = sandbox.roots
    resolved_dir = dest_dir.resolve()
    if not any(resolved_dir == r or resolved_dir.is_relative_to(r) for r in allowed_roots):
        raise GramgrepError("PATH_OUTSIDE_ROOTS", "Download directory escapes TELEGRAM_ALLOWED_ROOTS.")

    if os.name == "nt":
        if not windows_files.valid_path(Path(final_name)):
            raise GramgrepError("INVALID_FILENAME", "Reserved Windows filename.")
        with windows_files.pinned_directory(resolved_dir):
            return _stage_download(src_path, resolved_dir, final_name, sandbox)
    return _stage_download(src_path, resolved_dir, final_name, sandbox)


def _stage_download(
    src_path: Path, resolved_dir: Path, final_name: str, sandbox: PathSandbox
) -> tuple[Path, int]:
    allowed_roots = sandbox.roots
    dest = resolved_dir / final_name
    if _is_download_link(dest):
        raise GramgrepError(
            "SYMLINK_NOT_ALLOWED",
            f"Refusing to overwrite symlink at download destination '{final_name}'.",
        )
    if dest.exists() and dest.is_dir():
        raise GramgrepError("INVALID_DESTINATION", f"Download destination '{final_name}' is a directory.")

    resolved_dest = dest.resolve()
    if resolved_dest.parent != resolved_dir or not any(
        resolved_dest == r or resolved_dest.is_relative_to(r) for r in allowed_roots
    ):
        raise GramgrepError("PATH_OUTSIDE_ROOTS", "Resolved download path escapes TELEGRAM_ALLOWED_ROOTS.")

    sandbox.check_transfer(resolved_dest)
    # Stage privately next to the destination and atomically replace it after the copy.
    stage_path = resolved_dir / f".gramgrep_stage_{secrets.token_hex(8)}.tmp"
    fd: int | None = None
    if os.name == "nt":
        fd = windows_files.open_fd(stage_path, "xb")
    else:
        fd = os.open(stage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as dst_fh:
            fd = None
            with src_path.open("rb") as src_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=_COPY_CHUNK_BYTES)
            dst_fh.flush()

        if _is_download_link(dest):
            raise GramgrepError(
                "SYMLINK_NOT_ALLOWED",
                f"Refusing to overwrite symlink at download destination '{final_name}'.",
            )
        os.replace(stage_path, dest)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    if _is_download_link(dest):
        raise GramgrepError("SYMLINK_NOT_ALLOWED", "Destination became a symlink after commit.")
    final_resolved = dest.resolve()
    if not any(final_resolved == r or final_resolved.is_relative_to(r) for r in allowed_roots):
        raise GramgrepError("PATH_OUTSIDE_ROOTS", "Saved file escapes TELEGRAM_ALLOWED_ROOTS.")
    return final_resolved, final_resolved.stat().st_size


def _message_target(
    ctx: AppContext,
    msg: Any,
    msg_id: int,
    entity: Any,
    cid: int | None,
    uname: str | None,
    topic_id: int | None,
) -> tuple[str, Any, Any, str, str, int]:
    # MTProto getMessages for private peers is account-wide. Confirm the result's peer.
    actual = message_peer_id(msg)
    if (
        msg is None
        or isinstance(msg, types.MessageEmpty)
        or getattr(msg, "id", None) != msg_id
        or actual != cid
    ):
        raise GramgrepError("MESSAGE_NOT_FOUND", f"Message {msg_id} not found in this chat.")
    forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))
    actual_topic = extract_topic_id(msg, is_forum=forum)
    ctx.policy.check_access(chat_id=cid, username=uname, topic_id=actual_topic)
    if topic_id is not None and (not forum or actual_topic != topic_id):
        raise GramgrepError("TOPIC_ACCESS_DENIED", "The message does not belong to the requested topic.")
    caption = sanitize_text(getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "")
    return "message", msg, msg, f"msg_{msg_id}", caption, msg_id


async def _fetch_single_target(
    ctx: AppContext,
    client: Any,
    entity: Any,
    cid: int | None,
    uname: str | None,
    *,
    msg_id: int | None,
    story_id: int | None,
    profile_photo_index: int | None,
    topic_id: int | None = None,
) -> tuple[str, Any, Any, str, str, int]:
    """Return (target_type, downloadable_obj, meta_source, tag, caption, cache_id)."""
    chosen = sum(x is not None for x in (msg_id, story_id, profile_photo_index))
    if chosen != 1:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "Specify exactly one of msg_id, story_id, or profile_photo_index.",
        )

    if msg_id is not None:
        msg = await client.get_messages(entity, ids=int(msg_id))
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        return _message_target(ctx, msg, msg_id, entity, cid, uname, topic_id)

    ctx.policy.check_access(chat_id=cid, username=uname)
    if story_id is not None:
        res = await client(functions.stories.GetStoriesByIDRequest(peer=entity, id=[int(story_id)]))
        stories = getattr(res, "stories", res) or []
        story = next((item for item in stories if getattr(item, "id", None) == story_id), None)
        if _is_unavailable_story(story):
            reason = type(story).__name__ if story is not None else "missing"
            raise GramgrepError("STORY_NOT_FOUND", f"Story {story_id} not found or unavailable ({reason}).")
        caption = sanitize_text(getattr(story, "caption", None) or "")
        downloadable = getattr(story, "media", story)
        return "story", downloadable, story, f"story_{story_id}", caption, -int(story_id)

    if profile_photo_index is None:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "Specify exactly one of msg_id, story_id, or profile_photo_index.",
        )
    idx = int(profile_photo_index)
    if idx < 0:
        raise GramgrepError("INVALID_ARGUMENT", "profile_photo_index must be >= 0.")
    photos = await client.get_profile_photos(entity, limit=idx + 1)
    if not photos or idx >= len(photos):
        raise GramgrepError("PHOTO_NOT_FOUND", f"Profile photo index {idx} not found.")
    photo = photos[idx]
    return "profile_photo", photo, photo, f"avatar_{idx}", "", -(1_000_000 + idx)


class _Transcript(NamedTuple):
    text: str
    model: str
    segments: list[dict[str, Any]]
    source_id: str | None

    def matches(self, source: str | None) -> bool:
        # Legacy cache rows predate Telegram document IDs.
        return self.source_id is None or self.source_id == source

    def fields(self, *, cached: bool, timestamps: bool) -> dict[str, Any]:
        data: dict[str, Any] = {"transcript": self.text, "cached": cached, "model": self.model}
        if timestamps:
            data["segments"] = self.segments
        return data


async def _get_cached_transcript(
    ctx: AppContext,
    label: str,
    cid: int | None,
    cache_id: int,
    *,
    timestamps: bool = False,
) -> _Transcript | None:
    if cid is None or ctx.mirror is None:
        return None
    cached = await asyncio.to_thread(
        safe_mirror_call,
        ctx.mirror,
        "get_transcript",
        label,
        cid,
        cache_id,
        prefer_telegram=not timestamps and ctx.config.transcribe.priority == "telegram",
    )
    if cached is None:
        return None
    row = cached if isinstance(cached, dict) else {"text": cached}
    text = sanitize_text(str(row.get("text") or ""))
    segments = row.get("segments") or []
    if not text.strip() or (timestamps and not segments):
        return None
    return _Transcript(text, row.get("model") or ctx.config.transcribe.model, segments, row.get("source_id"))


def _build_transcript_payload(
    *,
    transcript: _Transcript,
    cached: bool,
    cid: int | None,
    msg_id: int | None,
    story_id: int | None,
    info: dict[str, Any] | None,
    timestamps: bool = False,
) -> dict[str, Any]:
    data = transcript.fields(cached=cached, timestamps=timestamps)
    data.update(chat_id=cid, duration=(info or {}).get("duration"))
    if msg_id is not None:
        data["msg_id"] = int(msg_id)
    elif story_id is not None:
        data["story_id"] = int(story_id)
    return data


def _speech_params(ctx: AppContext, timestamps: bool) -> dict[str, str]:
    cfg = ctx.config.transcribe
    if not timestamps:
        return {"model": cfg.model}
    model = cfg.timestamp_model
    if not model:
        raise GramgrepError(
            "TIMESTAMPS_UNAVAILABLE", "Configure TELEGRAM_TRANSCRIBE_TIMED_MODEL for timed speech."
        )
    if model == "gpt-4o-transcribe-diarize":
        return {"model": model, "response_format": "diarized_json", "chunking_strategy": "auto"}
    return {"model": model, "response_format": "verbose_json", "timestamp_granularities[]": "segment"}


async def _transcribe_local_file(
    ctx: AppContext,
    label: str,
    cid: int | None,
    cache_id: int,
    audio_path: Path,
    *,
    source_id: str | None,
    audio_offset: float = 0.0,
    mime: str = "",
    automatic: bool = False,
    timestamps: bool = False,
) -> _Transcript:
    """One audited provider request. Never retry a missing timestamp with a second upload."""
    url = f"{ctx.config.transcribe.api_url.rstrip('/')}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {ctx.config.transcribe.api_key}"}
    data = _speech_params(ctx, timestamps)
    timeout_sec = max(10.0, min(ctx.config.tool_timeout_sec - 3.0, 120.0))
    require_tool_enabled(ctx.config.security, "media")
    async with ctx.audit.operation(
        tool="media",
        action="auto_transcribe" if automatic else "transcribe",
        account=label,
        chat_id=cid,
        detail={"msg_id": cache_id, "timestamps": timestamps},
    ):
        async with httpx.AsyncClient(timeout=timeout_sec) as http:
            with audio_path.open("rb") as audio_fp:
                files = {"file": (audio_path.name, audio_fp, mime or "application/octet-stream")}
                try:
                    resp = await http.post(url, headers=headers, files=files, data=data)
                except httpx.HTTPError as exc:
                    raise GramgrepError(
                        "TRANSCRIBE_HTTP_ERROR", "Could not contact transcription service."
                    ) from exc
            if not 200 <= resp.status_code < 300:
                raise GramgrepError(
                    "TRANSCRIBE_HTTP_ERROR",
                    f"Transcription endpoint returned HTTP {resp.status_code}.",
                )
            segments = []
            ctype = resp.headers.get("content-type", "")
            if "json" in ctype:
                try:
                    payload = resp.json()
                except (ValueError, RecursionError) as exc:
                    raise GramgrepError(
                        "TRANSCRIBE_INVALID_RESPONSE", "Invalid JSON from STT endpoint."
                    ) from exc
                value = payload.get("text") if isinstance(payload, dict) else None
                transcript = sanitize_text(value) if isinstance(value, str) else ""
                if isinstance(payload, dict):
                    segments = normalize_segments(payload.get("segments"), offset=audio_offset)
            elif not ctype or ctype.startswith("text/plain"):
                transcript = sanitize_text(resp.text)
            else:
                raise GramgrepError(
                    "TRANSCRIBE_INVALID_RESPONSE", "Expected JSON or plain text from STT endpoint."
                )
            transcript = transcript.strip()
            if not transcript:
                raise GramgrepError(
                    "EMPTY_TRANSCRIPT", "STT returned no speech. The previous cache entry was preserved."
                )
            if timestamps and not segments:
                raise GramgrepError(
                    "TIMESTAMPS_UNAVAILABLE", "STT did not supply valid timed speech segments."
                )
    if cid is not None and ctx.mirror is not None:
        await asyncio.to_thread(
            safe_mirror_call,
            ctx.mirror,
            "save_transcript",
            label,
            cid,
            cache_id,
            data["model"],
            transcript,
            segments=segments,
            source_id=source_id,
        )
    return _Transcript(transcript, data["model"], segments, source_id)


async def transcribe_media(
    ctx: AppContext,
    client: Any,
    label: str,
    cid: int | None,
    cache_id: int,
    downloadable: Any,
    info: dict[str, Any],
    *,
    automatic: bool = False,
    timestamps: bool = False,
) -> _Transcript:
    """Only voice/audio media or a locally extracted track may cross the STT boundary."""
    kind = info.get("type")
    if kind not in {"voice", "audio", *_MOTION_TYPES}:
        raise GramgrepError("NO_AUDIO", "Transcription requires a voice, audio or video message.")
    if not ctx.config.transcribe.configured:
        raise GramgrepError(
            "TRANSCRIBE_UNCONFIGURED", "Audio transcription requires TELEGRAM_TRANSCRIBE_OPENAI_API_KEY."
        )
    _speech_params(ctx, timestamps)
    _check_media_size(info, MAX_TRANSCRIBE_BYTES)
    with tempfile.TemporaryDirectory(prefix="gramgrep_stt_") as tmpdir:
        path = await _download_to_temp_file(
            client,
            downloadable,
            Path(tmpdir),
            f"audio{_pick_audio_ext(info)}",
            max_bytes=MAX_TRANSCRIBE_BYTES,
        )
        mime = info.get("mime", "")
        audio_offset = 0.0
        if kind in _MOTION_TYPES:
            async with ctx.decode_lock:
                video = await motion.probe(path)
                path = await motion.extract_audio(path, video)
                audio_offset = video.audio_offset
                mime = "audio/mpeg"
        return await _transcribe_local_file(
            ctx,
            label,
            cid,
            cache_id,
            path,
            source_id=media_source_id(downloadable),
            audio_offset=audio_offset,
            mime=mime,
            automatic=automatic,
            timestamps=timestamps,
        )


async def _do_transcribe(
    ctx: AppContext,
    client: Any,
    label: str,
    cid: int | None,
    cache_id: int,
    downloadable: Any,
    info: dict[str, Any],
    *,
    timer: CallTimer,
    rl: RateLimitSnapshot | None,
    msg_id: int | None,
    story_id: int | None,
    cached: _Transcript | None,
    timestamps: bool,
) -> str:
    if cached and not cached.matches(media_source_id(downloadable)):
        cached = None
    transcript = cached or await transcribe_media(
        ctx, client, label, cid, cache_id, downloadable, info, timestamps=timestamps
    )
    return ok_response(
        _build_transcript_payload(
            transcript=transcript,
            cached=cached is not None,
            cid=cid,
            msg_id=msg_id,
            story_id=story_id,
            info=info,
            timestamps=timestamps,
        ),
        timer=timer,
        account=label,
        rate_limit=rl,
    )


async def _do_view(
    ctx: AppContext,
    client: Any,
    label: str,
    target_type: str,
    tag: str,
    downloadable: Any,
    info: dict[str, Any] | None,
    caption: str,
    *,
    timer: CallTimer,
    rl: RateLimitSnapshot,
    extra: dict[str, Any] | None = None,
) -> list[TextContent | Image]:
    kind = (info or {}).get("type", "")
    is_video_thumb = kind in {"video", "video_note", "animation"}
    if is_video_thumb:
        use_thumb: Any = -1
    else:
        _check_media_size(info, MAX_VIEW_BYTES)
        use_thumb = _pick_static_photo_thumb(downloadable)

    with tempfile.TemporaryDirectory(prefix="gramgrep_view_") as tmpdir:
        tmp_path = await _download_to_temp_file(
            client,
            downloadable,
            Path(tmpdir),
            "view.img",
            thumb=use_thumb,
            allow_thumb_fallback=not is_video_thumb,
            max_bytes=MAX_VIEW_BYTES,
        )
        jpeg_bytes, w, h = await ctx.decode(_render_jpeg, tmp_path)

    payload: dict[str, Any] = {
        "target_type": target_type,
        "target": tag,
        "width": w,
        "height": h,
        "bytes": len(jpeg_bytes),
        "media": info,
    }
    if caption:
        payload["caption"] = caption
    if extra:
        payload.update(extra)
    return [
        TextContent(type="text", text=ok_response(payload, timer=timer, account=label, rate_limit=rl)),
        Image(data=jpeg_bytes, format="jpeg"),
    ]


async def _inspect_video(
    ctx: AppContext,
    client: Any,
    label: str,
    cid: int | None,
    cache_id: int,
    target_type: str,
    tag: str,
    downloadable: Any,
    info: dict[str, Any],
    caption: str,
    *,
    timer: CallTimer,
    rl: RateLimitSnapshot,
    force: bool,
    request: Inspection,
    timestamps: bool,
) -> str | list[TextContent | Image]:
    # The caller already fetched this exact message/story and verified its peer and topic.
    # Cache only the derived image, never the download, caption or authorization decision.
    source = media_source_id(downloadable)
    key = (label, cid, cache_id, source) if cid is not None and source else None
    ready = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    extra: dict[str, Any] = {"kind": info["type"], "ffmpeg_available": ready, "media": info}
    if caption:
        extra["caption"] = caption

    async with ctx.video_cache.lock(key):
        cached = (
            None if force else await _get_cached_transcript(ctx, label, cid, cache_id, timestamps=timestamps)
        )
        if cached and not cached.matches(source):
            cached = None
        if cached and not request.targeted:
            extra.update(cached.fields(cached=True, timestamps=timestamps))
        try:
            if not ready:
                raise GramgrepError("FFMPEG_UNAVAILABLE", "Video inspection requires ffmpeg and ffprobe.")
            _check_media_size(info, MAX_INSPECT_BYTES)
            preview = None if force else ctx.video_cache.get(key, request)
            extra["video_cached"] = preview is not None
            speech = not request.targeted and not cached and ctx.config.transcribe.configured
            if preview is None or (speech and preview.video.has_audio):
                with tempfile.TemporaryDirectory(prefix="gramgrep_vid_") as tmpdir:
                    path = await _download_to_temp_file(
                        client, downloadable, Path(tmpdir), "video.bin", max_bytes=MAX_INSPECT_BYTES
                    )
                    if preview is None:
                        async with ctx.decode_lock:
                            video = await motion.probe(path)
                            samples = await motion.extract_frames(path, video, request)
                        jpeg, manifest = await ctx.decode(motion.contact_sheet, samples)
                        preview = Preview(video, jpeg, manifest)
                        ctx.video_cache.put(key, request, preview)
                    if speech and preview.video.has_audio:
                        try:
                            async with ctx.decode_lock:
                                track = await motion.extract_audio(path, preview.video)
                            transcript = await _transcribe_local_file(
                                ctx,
                                label,
                                cid,
                                cache_id,
                                track,
                                mime="audio/mpeg",
                                source_id=source,
                                audio_offset=preview.video.audio_offset,
                                timestamps=timestamps,
                            )
                            extra.update(transcript.fields(cached=False, timestamps=timestamps))
                        except (GramgrepError, httpx.HTTPError, TimeoutError) as exc:
                            if _is_rate_limit_exc(exc):
                                raise
                            extra["transcribe_error"] = (
                                exc.code if isinstance(exc, GramgrepError) else "TRANSCRIBE_FAILED"
                            )
            video = preview.video
            extra.update(duration=video.duration, has_audio=video.has_audio, **preview.manifest)
            if request.at_sec is not None:
                extra["requested_at_sec"] = request.at_sec
            else:
                extra.update(start_sec=request.start_sec or 0, end_sec=request.end_sec or video.duration)
            if request.targeted:
                extra["transcribe_skipped"] = "visual_only"
                if cached and cached.segments:
                    if request.at_sec is not None:
                        extra["segments"] = [
                            s for s in cached.segments if s["start"] <= request.at_sec < s["end"]
                        ]
                    else:
                        extra["segments"] = [
                            s
                            for s in cached.segments
                            if s["start"] < extra["end_sec"] and s["end"] > extra["start_sec"]
                        ]
                    extra.update(cached=True, model=cached.model)
            elif not video.has_audio:
                extra["transcribe_skipped"] = "no_audio"
            elif not cached and not ctx.config.transcribe.configured:
                extra["transcribe_skipped"] = "unconfigured"
            return [
                TextContent(
                    type="text",
                    text=ok_response(
                        extra, timer=timer, account=label, returned=preview.manifest["frames"], rate_limit=rl
                    ),
                ),
                Image(data=preview.jpeg, format="jpeg"),
            ]
        except (GramgrepError, OSError, TimeoutError, ValueError) as exc:
            if _is_rate_limit_exc(exc):
                raise
            if request.targeted:
                if isinstance(exc, GramgrepError):
                    raise
                raise GramgrepError(
                    "VIDEO_DECODE_FAILED", "Could not decode the requested video frames."
                ) from exc
            extra["video_frames_skipped"] = (
                exc.code.lower() if isinstance(exc, GramgrepError) else "video_decode_failed"
            )
    try:
        return await _do_view(
            ctx, client, label, target_type, tag, downloadable, info, caption, timer=timer, rl=rl, extra=extra
        )
    except Exception as exc:
        if _is_rate_limit_exc(exc):
            raise
        return ok_response(extra, timer=timer, account=label, rate_limit=rl)


async def _download_sheet_tile(
    ctx: AppContext,
    client: Any,
    downloadable: Any,
    *,
    thumb: Any,
    info: dict[str, Any] | None,
    is_video_thumb: bool = False,
) -> PILImage.Image:
    """Download one sheet item to a private temp dir, resize to small RGB tile immediately, discard raw file."""
    if not is_video_thumb and thumb != -1:
        _check_media_size(info, MAX_SHEET_ITEM_BYTES)
    with tempfile.TemporaryDirectory(prefix="gramgrep_tile_") as tmpdir:
        tmp_path = await _download_to_temp_file(
            client,
            downloadable,
            Path(tmpdir),
            "tile.img",
            thumb=thumb,
            max_bytes=MAX_SHEET_ITEM_BYTES,
            allow_thumb_fallback=not is_video_thumb,
        )
        return await ctx.decode(_load_sheet_tile, tmp_path, tile_size=_SHEET_TILE_SIZE)


async def _render_video_sheet_tile(
    ctx: AppContext,
    client: Any,
    downloadable: Any,
    minfo: dict[str, Any],
) -> tuple[PILImage.Image, bool]:
    """Download largest static thumbnail for a video (never full video), or draw placeholder tile."""
    thumb = _pick_static_document_thumb(downloadable)
    if thumb is None:
        return _make_placeholder_tile("[VID no thumb]"), True
    try:
        tile_img = await _download_sheet_tile(
            ctx,
            client,
            downloadable,
            thumb=thumb,
            info=minfo,
            is_video_thumb=True,
        )
        return tile_img, False
    except Exception as exc:
        if _is_rate_limit_exc(exc):
            raise
        return _make_placeholder_tile("[VID no thumb]"), True


def _open_photos_iter(
    client: Any,
    entity: Any,
    *,
    limit: int,
    kwargs: dict[str, Any],
) -> Any:
    """Open client.iter_messages for photos with graceful TypeError fallback for simple mocks."""
    call_kwargs = dict(kwargs)
    try:
        return client.iter_messages(entity, limit=limit, **call_kwargs)
    except TypeError:
        for drop_key in ("offset_date", "max_id", "reply_to", "filter"):
            if drop_key in call_kwargs:
                call_kwargs.pop(drop_key, None)
                try:
                    return client.iter_messages(entity, limit=limit, **call_kwargs)
                except TypeError:
                    continue
        return client.iter_messages(entity, limit=limit)


async def _handle_stories_feed(
    ctx: AppContext,
    *,
    timer: CallTimer,
    action: str,
    account: str | None,
    limit: int,
    cursor: str | None,
) -> str | list[TextContent | Image]:
    """Fetch active stories feed across one or all ready accounts as metadata or a contact sheet."""
    if action not in {"sheet", "info"}:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"chat='feed' only supports action='sheet' or action='info', not '{action}'.",
        )

    offset = 0
    if cursor:
        cur_payload = _decode_cursor(cursor)
        raw_offset = cur_payload.get("offset")
        if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
            raise GramgrepError(
                "INVALID_CURSOR",
                "Stories feed cursor must contain a non-negative integer 'offset'.",
            )
        offset = raw_offset

    max_items = MAX_SHEET_ITEMS if action == "sheet" else _MAX_FEED_INFO_ITEMS
    eff_limit = max(1, min(int(limit), max_items))

    if _is_all_accounts(account):
        runtimes = await _get_ready_runtimes(ctx)
        acc_clients = [(lbl, cli) for lbl, cli, _ in runtimes]
        meta_account = "all"
    else:
        lbl, cli, _ = await acquire_client(ctx, account)
        acc_clients = [(lbl, cli)]
        meta_account = lbl

    all_entries: list[tuple[float, int, str, Any, int | None, Any, Any]] = []
    any_has_more = False
    last_rl: RateLimitSnapshot | None = None

    for acc_label, cli in acc_clients:
        last_rl = await ctx.floodgate.acquire(acc_label, "media")
        try:
            res = await cli(functions.stories.GetAllStoriesRequest())
        except Exception as exc:
            raise unwrap_error(exc, account=acc_label, category="media", floodgate=ctx.floodgate) from exc

        if getattr(res, "has_more", False):
            any_has_more = True

        peer_map: dict[int, Any] = {}
        for obj in list(getattr(res, "users", None) or []) + list(getattr(res, "chats", None) or []):
            oid = entity_id(obj)
            if oid is not None:
                peer_map[oid] = obj

        for ps in getattr(res, "peer_stories", None) or []:
            raw_peer = getattr(ps, "peer", None)
            pid = entity_id(raw_peer)
            pobj = peer_map.get(pid) if pid is not None else None
            if pobj is None and raw_peer is not None:
                pobj = raw_peer
            puname = entity_username(pobj)
            if not ctx.policy.is_chat_allowed(chat_id=pid, username=puname):
                continue
            for st in getattr(ps, "stories", None) or []:
                if _is_unavailable_story(st):
                    continue
                sid = int(getattr(st, "id", 0) or 0)
                ts = _dt_sort_ts(getattr(st, "date", None))
                all_entries.append((ts, sid, acc_label, cli, pid, pobj, st))

    all_entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    total_scanned = len(all_entries)
    page = all_entries[offset : offset + eff_limit]
    has_next_page = (offset + len(page)) < total_scanned
    next_cursor = _encode_cursor({"offset": offset + len(page)}) if has_next_page else None
    truncated = bool(has_next_page or any_has_more)

    if action == "info":
        info_items: list[dict[str, Any]] = []
        for _, sid, acc_label, _, pid, pobj, st in page:
            ser = serialize_story(st, peer=pobj, peer_id=pid)
            info_items.append(
                {
                    "account": acc_label,
                    "peer_id": ser["peer_id"],
                    "peer_title": ser["peer_title"],
                    "peer_username": ser["peer_username"],
                    "story_id": sid,
                    "date": ser["date"],
                    "expire_date": ser["expire_date"],
                    "caption": ser["caption"],
                    "media_type": ser["media_type"],
                    "views": ser["views"],
                }
            )
        return ok_response(
            {
                "action": "info",
                "source": "stories_feed",
                "count": len(info_items),
                "items": info_items,
            },
            timer=timer,
            account=meta_account,
            returned=len(info_items),
            scanned=total_scanned,
            truncated=truncated,
            next_cursor=next_cursor,
            rate_limit=last_rl,
        )

    # action == "sheet"
    tiles: list[tuple[str, PILImage.Image]] = []
    sheet_items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    too_large_error: GramgrepError | None = None

    try:
        for idx, (_, sid, acc_label, cli, pid, pobj, st) in enumerate(page):
            ser = serialize_story(st, peer=pobj, peer_id=pid)
            peer_title = ser["peer_title"]
            peer_username = ser["peer_username"]
            peer_tag = (
                peer_username.lstrip("@")
                if peer_username
                else (peer_title[:14] if peer_title else str(pid or "peer"))
            )
            dl_obj = getattr(st, "media", st)
            minfo = extract_media_info(st) or {}
            mtype = (minfo.get("type") or ser.get("media_type") or "").lower()
            is_video = mtype in {"video", "video_note", "animation"}
            tile_label = f"#{idx + 1} @{peer_tag} s:{sid}" + (" [VID]" if is_video else "")

            try:
                if is_video:
                    tile_img, is_placeholder = await _render_video_sheet_tile(ctx, cli, dl_obj, minfo)
                else:
                    thumb = _pick_static_photo_thumb(dl_obj)
                    tile_img = await _download_sheet_tile(ctx, cli, dl_obj, thumb=thumb, info=minfo)
                    is_placeholder = False

                tiles.append((tile_label, tile_img))
                item_meta: dict[str, Any] = {
                    "tile": tile_label,
                    "account": acc_label,
                    "peer_id": ser["peer_id"],
                    "peer_title": peer_title,
                    "peer_username": peer_username,
                    "story_id": sid,
                    "date": ser["date"],
                    "expire_date": ser["expire_date"],
                    "caption": ser["caption"],
                    "media_type": mtype or None,
                    "views": ser["views"],
                }
                if is_placeholder:
                    item_meta["placeholder"] = True
                sheet_items.append(item_meta)
            except Exception as exc:
                if _is_rate_limit_exc(exc):
                    raise unwrap_error(
                        exc, account=acc_label, category="media", floodgate=ctx.floodgate
                    ) from exc
                if isinstance(exc, GramgrepError) and exc.code == "MEDIA_TOO_LARGE":
                    too_large_error = exc
                errors.append(
                    {
                        "account": acc_label,
                        "peer_id": ser["peer_id"],
                        "story_id": sid,
                        "code": exc.code if isinstance(exc, GramgrepError) else type(exc).__name__,
                        "error": exc.message if isinstance(exc, GramgrepError) else str(exc),
                    }
                )

        if not tiles:
            if too_large_error is not None:
                raise too_large_error
            raise GramgrepError("NO_MEDIA", "No downloadable stories found for contact sheet.")

        jpeg_bytes, w, h = await ctx.decode(_build_contact_sheet, tiles)
        cols, rows = _sheet_grid_dims(len(tiles))
    finally:
        for _, img in tiles:
            try:
                img.close()
            except Exception:
                pass

    payload = {
        "action": "sheet",
        "source": "stories_feed",
        "count": len(sheet_items),
        "labels": [it["tile"] for it in sheet_items],
        "items": sheet_items,
        "errors": errors,
        "skipped": len(errors),
        "width": w,
        "height": h,
        "bytes": len(jpeg_bytes),
        "grid": {"cols": cols, "rows": rows, "width": w, "height": h},
    }
    return [
        TextContent(
            type="text",
            text=ok_response(
                payload,
                timer=timer,
                account=meta_account,
                returned=len(sheet_items),
                scanned=total_scanned,
                truncated=truncated,
                next_cursor=next_cursor,
                rate_limit=last_rl,
            ),
        ),
        Image(data=jpeg_bytes, format="jpeg"),
    ]


async def _handle_chat_photos_sheet(
    ctx: AppContext,
    *,
    timer: CallTimer,
    label: str,
    client: Any,
    entity: Any,
    cid: int | None,
    uname: str | None,
    is_forum: bool,
    from_date: str | None,
    to_date: str | None,
    topic_id: int | None,
    limit: int,
    cursor: str | None,
) -> list[TextContent | Image]:
    """Build a paginated contact sheet of photos from a single chat filtered by date and topic."""
    from_dt = _parse_date_bound(from_date, end_of_day=False) if (from_date and from_date.strip()) else None
    to_dt = _parse_date_bound(to_date, end_of_day=True) if (to_date and to_date.strip()) else None

    cursor_max_id = 0
    if cursor:
        cur_payload = _decode_cursor(cursor)
        raw_max = cur_payload.get("max_id")
        if not isinstance(raw_max, int) or isinstance(raw_max, bool) or raw_max <= 0:
            raise GramgrepError(
                "INVALID_CURSOR",
                "Chat photos cursor must contain a positive integer 'max_id'.",
            )
        cursor_max_id = raw_max

    ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
    scoped_topics = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)

    eff_limit = max(1, min(int(limit), MAX_SHEET_ITEMS))
    is_general_forum_topic = bool(is_forum and topic_id is not None and int(topic_id) == 1)
    fetch_cap = max(eff_limit * 8, 200) if is_general_forum_topic else max(eff_limit * 4, 100)

    rl = await ctx.floodgate.acquire(label, "media", peer_key=str(cid))

    matched: list[Any] = []
    sender_map: dict[int, Any] = {}
    scanned = 0
    truncated = False
    hit_from_bound = False

    try:
        needs_topic_search = topic_id is not None and not is_general_forum_topic and callable(client)
        use_iter_fallback = not needs_topic_search

        if needs_topic_search and topic_id is not None:
            input_peer = await _resolve_input_peer(client, entity)
            cur_offset_id = cursor_max_id
            page_idx = 0
            while len(matched) < eff_limit and scanned < fetch_cap:
                page_size = min(fetch_cap - scanned, 100)
                if page_size <= 0:
                    break
                req = functions.messages.SearchRequest(
                    peer=input_peer,
                    q="",
                    filter=types.InputMessagesFilterPhotos(),
                    min_date=from_dt,
                    max_date=(to_dt + timedelta(seconds=1)) if to_dt is not None else None,
                    offset_id=cur_offset_id,
                    add_offset=0,
                    limit=page_size,
                    max_id=cursor_max_id,
                    min_id=0,
                    hash=0,
                    top_msg_id=int(topic_id),
                )
                try:
                    res = await client(req)
                except (AssertionError, NotImplementedError) as exc:
                    if page_idx == 0 and not isinstance(exc, (tl_errors.RPCError, GramgrepError)):
                        use_iter_fallback = True
                        matched.clear()
                        scanned = 0
                        truncated = False
                        hit_from_bound = False
                        break
                    raise

                page_idx += 1
                for obj in list(getattr(res, "users", None) or []) + list(getattr(res, "chats", None) or []):
                    oid = entity_id(obj)
                    if oid is not None:
                        sender_map[oid] = obj

                batch = list(getattr(res, "messages", None) or [])
                if not batch:
                    break
                next_offset_id = cur_offset_id
                for m in batch:
                    mid_val = getattr(m, "id", None)
                    if isinstance(mid_val, int):
                        next_offset_id = mid_val
                    if isinstance(m, types.MessageEmpty):
                        continue
                    scanned += 1
                    if media_kind(getattr(m, "media", None)) != "photo":
                        continue
                    if message_peer_id(m) != cid:
                        continue
                    if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                        continue
                    if not _msg_in_topics(m, {int(topic_id)}, is_forum=is_forum):
                        continue
                    if cursor_max_id > 0 and isinstance(mid_val, int) and mid_val >= cursor_max_id:
                        continue
                    mdt = _dt_utc(getattr(m, "date", None))
                    if to_dt is not None and mdt is not None and mdt > to_dt:
                        continue
                    if from_dt is not None and mdt is not None and mdt < from_dt:
                        hit_from_bound = True
                        break
                    if len(matched) < eff_limit:
                        matched.append(m)
                    else:
                        truncated = True
                        break

                if truncated or hit_from_bound:
                    break
                if isinstance(res, types.messages.Messages) or len(batch) < page_size:
                    break
                if next_offset_id == cur_offset_id or next_offset_id <= 1:
                    break
                cur_offset_id = next_offset_id

        if use_iter_fallback:
            iter_kwargs: dict[str, Any] = {"filter": types.InputMessagesFilterPhotos}
            if cursor_max_id > 0:
                iter_kwargs["max_id"] = cursor_max_id
            elif to_dt is not None:
                iter_kwargs["offset_date"] = to_dt + timedelta(seconds=1)
            if topic_id is not None and not is_general_forum_topic:
                iter_kwargs["reply_to"] = int(topic_id)

            msg_iter = _open_photos_iter(client, entity, limit=fetch_cap, kwargs=iter_kwargs)
            async for m in msg_iter:
                if isinstance(m, types.MessageEmpty):
                    continue
                scanned += 1
                if media_kind(getattr(m, "media", None)) != "photo":
                    continue
                if message_peer_id(m) != cid:
                    continue
                if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                    continue
                if is_general_forum_topic and not _msg_in_topics(m, {1}, is_forum=True):
                    continue
                if (
                    topic_id is not None
                    and not is_general_forum_topic
                    and not _msg_in_topics(m, {int(topic_id)}, is_forum=is_forum)
                ):
                    continue
                mid_val = getattr(m, "id", None)
                if cursor_max_id > 0 and isinstance(mid_val, int) and mid_val >= cursor_max_id:
                    continue
                mdt = _dt_utc(getattr(m, "date", None))
                if to_dt is not None and mdt is not None and mdt > to_dt:
                    continue
                if from_dt is not None and mdt is not None and mdt < from_dt:
                    hit_from_bound = True
                    break
                if len(matched) < eff_limit:
                    matched.append(m)
                else:
                    truncated = True
                    break

        if not truncated and not hit_from_bound and scanned >= fetch_cap:
            truncated = True

        next_cursor = _encode_cursor({"max_id": int(matched[-1].id)}) if (truncated and matched) else None

        tiles: list[tuple[str, PILImage.Image]] = []
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        too_large_error: GramgrepError | None = None

        try:
            for m in matched:
                mid = int(m.id)
                mdt = _dt_utc(getattr(m, "date", None))
                tile_label = f"#{mid} {mdt.strftime('%m-%d')}" if mdt is not None else f"#{mid}"
                minfo = extract_media_info(m) or {}
                thumb = _pick_static_photo_thumb(m)
                try:
                    tile_img = await _download_sheet_tile(ctx, client, m, thumb=thumb, info=minfo)
                    tiles.append((tile_label, tile_img))
                    sender_obj = getattr(m, "sender", None)
                    if sender_obj is None and sender_map:
                        from_eid = entity_id(getattr(m, "from_id", None) or getattr(m, "sender_id", None))
                        if from_eid is not None:
                            sender_obj = sender_map.get(from_eid)
                    sender_name = (
                        entity_title(sender_obj)
                        if sender_obj is not None
                        else sanitize_name(getattr(m, "sender_name", None) or getattr(m, "post_author", None))
                    )
                    caption = sanitize_text(getattr(m, "raw_text", None) or getattr(m, "message", None) or "")
                    items.append(
                        {
                            "tile": tile_label,
                            "msg_id": mid,
                            "date": utc_iso(getattr(m, "date", None)),
                            "sender": sender_name,
                            "caption": caption,
                            "topic_id": extract_topic_id(m, is_forum=is_forum),
                        }
                    )
                except Exception as exc:
                    if _is_rate_limit_exc(exc):
                        raise
                    if isinstance(exc, GramgrepError) and exc.code == "MEDIA_TOO_LARGE":
                        too_large_error = exc
                    errors.append(
                        {
                            "msg_id": mid,
                            "code": exc.code if isinstance(exc, GramgrepError) else type(exc).__name__,
                            "error": exc.message if isinstance(exc, GramgrepError) else str(exc),
                        }
                    )

            if not tiles:
                if too_large_error is not None:
                    raise too_large_error
                raise GramgrepError(
                    "NO_MEDIA", "No downloadable photos found matching the requested date range."
                )

            jpeg_bytes, w, h = await ctx.decode(_build_contact_sheet, tiles)
            cols, rows = _sheet_grid_dims(len(tiles))
        finally:
            for _, img in tiles:
                try:
                    img.close()
                except Exception:
                    pass

        payload = {
            "action": "sheet",
            "source": "chat_photos",
            "chat_id": cid,
            "count": len(items),
            "labels": [it["tile"] for it in items],
            "items": items,
            "errors": errors,
            "skipped": len(errors),
            "width": w,
            "height": h,
            "bytes": len(jpeg_bytes),
            "grid": {"cols": cols, "rows": rows, "width": w, "height": h},
        }
        return [
            TextContent(
                type="text",
                text=ok_response(
                    payload,
                    timer=timer,
                    account=label,
                    returned=len(items),
                    scanned=scanned,
                    truncated=truncated,
                    next_cursor=next_cursor,
                    rate_limit=rl,
                ),
            ),
            Image(data=jpeg_bytes, format="jpeg"),
        ]
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="media", floodgate=ctx.floodgate) from exc


class _MediaTarget(NamedTuple):
    chat: int | str
    account: str | None
    msg_id: int | None
    story_id: int | None
    profile_photo_index: int | None
    topic_id: int | None


def _parse_batch_target(
    raw: Any,
    *,
    idx: int,
    default_chat: int | str | None,
    default_account: str | None,
    default_topic: int | None,
) -> _MediaTarget:
    if not isinstance(raw, Mapping):
        raise GramgrepError("INVALID_ARGUMENT", f"targets[{idx}] must be an object.")
    if raw.keys() - {"chat", "account", "msg_id", "story_id", "profile_photo_index", "topic_id"}:
        raise GramgrepError("INVALID_ARGUMENT", f"Unknown field in targets[{idx}].")
    t_chat = raw.get("chat")
    if t_chat is None or (isinstance(t_chat, str) and not t_chat.strip()):
        if (
            default_chat is not None
            and not _is_stories_feed_chat(default_chat)
            and (not isinstance(default_chat, str) or default_chat.strip())
        ):
            t_chat = default_chat
        else:
            raise GramgrepError("INVALID_ARGUMENT", f"targets[{idx}] is missing 'chat'.")
    t_account = raw.get("account") if raw.get("account") is not None else default_account
    if type(t_chat) not in (int, str) or (t_account is not None and not isinstance(t_account, str)):
        raise GramgrepError("INVALID_ARGUMENT", f"Invalid chat or account in targets[{idx}].")
    if _is_all_accounts(t_account):
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"targets[{idx}] must specify a single account, not '{t_account}'.",
        )
    raw_msg_id = raw.get("msg_id")
    raw_story_id = raw.get("story_id")
    raw_avatar = raw.get("profile_photo_index")
    chosen = sum(x is not None for x in (raw_msg_id, raw_story_id, raw_avatar))
    if chosen != 1:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"targets[{idx}] must specify exactly one of msg_id, story_id, or profile_photo_index.",
        )
    msg_id_val = positive_id(raw_msg_id, "msg_id") if raw_msg_id is not None else None
    story_id_val = positive_id(raw_story_id, "story_id") if raw_story_id is not None else None
    avatar_val = raw_avatar
    if avatar_val is not None and (type(avatar_val) is not int or avatar_val < 0):
        raise GramgrepError(
            "INVALID_ARGUMENT", f"targets[{idx}].profile_photo_index must be a nonnegative integer."
        )
    topic = raw.get("topic_id")
    if topic is None:
        topic = default_topic
    if topic is not None:
        positive_id(topic, "topic_id")
        if msg_id_val is None or (default_topic is not None and default_topic != topic):
            raise GramgrepError("INVALID_ARGUMENT", f"Incompatible topic for targets[{idx}].")
    return _MediaTarget(t_chat, t_account, msg_id_val, story_id_val, avatar_val, topic)


async def _handle_targets_batch(
    ctx: AppContext,
    *,
    timer: CallTimer,
    targets: list[dict[str, Any]],
    action: str,
    default_chat: int | str | None,
    default_account: str | None,
    default_topic: int | None,
    force: bool = False,
) -> str | list[TextContent | Image]:
    """Handle multi-peer target batching for action='sheet', 'transcribe', or 'info'."""
    if action not in {"sheet", "transcribe", "info"}:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"targets batching is only supported for action='sheet', 'transcribe', or 'info', not '{action}'.",
        )
    if not isinstance(targets, list) or not targets:
        raise GramgrepError("INVALID_ARGUMENT", "targets must be a non-empty list of target objects.")

    max_batch = {
        "sheet": _MAX_TARGETS_SHEET,
        "transcribe": _MAX_TARGETS_TRANSCRIBE,
        "info": _MAX_TARGETS_INFO,
    }[action]
    total_targets = len(targets)
    batch_truncated = total_targets > max_batch
    parsed_batch = [
        _parse_batch_target(
            raw_t,
            idx=idx,
            default_chat=default_chat,
            default_account=default_account,
            default_topic=default_topic,
        )
        for idx, raw_t in enumerate(targets[:max_batch])
    ]

    client_cache: dict[str | None, tuple[str, Any]] = {}
    peer_cache: dict[tuple[str, int | str], tuple[Any, int | None, str | None, bool]] = {}
    accounts_used: set[str] = set()

    async def _get_client(acc: str | None) -> tuple[str, Any]:
        if acc in client_cache:
            return client_cache[acc]
        lbl, cli, _ = await acquire_client(ctx, acc)
        client_cache[acc] = (lbl, cli)
        client_cache[lbl] = (lbl, cli)
        accounts_used.add(lbl)
        return lbl, cli

    async def _get_peer(lbl: str, cli: Any, chat_ref: int | str) -> tuple[Any, int | None, str | None, bool]:
        key = (lbl, chat_ref)
        if key in peer_cache:
            return peer_cache[key]
        try:
            ent = await resolve_chat_peer(ctx, cli, lbl, chat_ref)
        except Exception as exc:
            raise unwrap_error(exc, account=lbl, category="resolve", floodgate=ctx.floodgate) from exc
        cid = entity_id(ent)
        uname = entity_username(ent)
        is_forum = bool(getattr(ent, "forum", False) or getattr(ent, "is_forum", False))
        val = (ent, cid, uname, is_forum)
        peer_cache[key] = val
        return val

    def _meta_account() -> str:
        if len(accounts_used) == 1:
            return next(iter(accounts_used))
        if len(accounts_used) > 1:
            return "multi"
        return default_account or ctx.config.default_account

    def _target_error_entry(
        idx: int,
        acc_lbl: str,
        cid: int | None,
        t_msg_id: int | None,
        t_story_id: int | None,
        t_avatar_idx: int | None,
        err: GramgrepError,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "index": idx,
            "account": acc_lbl,
            "chat_id": cid,
            "code": err.code,
            "error": err.message,
        }
        if t_msg_id is not None:
            rec["msg_id"] = t_msg_id
        elif t_story_id is not None:
            rec["story_id"] = t_story_id
        elif t_avatar_idx is not None:
            rec["profile_photo_index"] = t_avatar_idx
        return rec

    # --- action == "sheet" (up to 16 targets across chats/stories/avatars/accounts) ---
    if action == "sheet":
        tiles: list[tuple[str, PILImage.Image]] = []
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        too_large_error: GramgrepError | None = None
        acquired_peers: set[tuple[str, str]] = set()
        last_rl: RateLimitSnapshot | None = None

        try:
            for idx, (t_chat, t_acc, t_msg_id, t_story_id, t_avatar_idx, t_topic) in enumerate(parsed_batch):
                t_label, t_client = await _get_client(t_acc)
                try:
                    entity, cid, uname, _ = await _get_peer(t_label, t_client, t_chat)
                except GramgrepError as exc:
                    if _is_rate_limit_exc(exc) or exc.code in {"CHAT_ACCESS_DENIED", "TOPIC_ACCESS_DENIED"}:
                        raise
                    errors.append(
                        _target_error_entry(idx, t_label, None, t_msg_id, t_story_id, t_avatar_idx, exc)
                    )
                    continue

                if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                    ctx.policy.check_access(chat_id=cid, username=uname)

                peer_slot = (t_label, str(cid))
                if peer_slot not in acquired_peers:
                    last_rl = await ctx.floodgate.acquire(t_label, "media", peer_key=str(cid))
                    acquired_peers.add(peer_slot)

                try:
                    target_type, downloadable, meta_src, tag, caption, _ = await _fetch_single_target(
                        ctx,
                        t_client,
                        entity,
                        cid,
                        uname,
                        msg_id=t_msg_id,
                        story_id=t_story_id,
                        profile_photo_index=t_avatar_idx,
                        topic_id=t_topic,
                    )
                    minfo = extract_media_info(meta_src)
                    if minfo is None:
                        raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
                    mtype = (minfo.get("type") or "").lower()
                    is_video = mtype in {"video", "video_note", "animation"}
                    peer_title = entity_title(entity)
                    peer_tag = (
                        uname.lstrip("@")
                        if uname
                        else (peer_title[:14] if peer_title else str(cid or "chat"))
                    )
                    if t_msg_id is not None:
                        ref = f"m:{t_msg_id}"
                    elif t_story_id is not None:
                        ref = f"s:{t_story_id}"
                    else:
                        ref = f"av:{t_avatar_idx}"
                    tile_label = f"#{len(tiles) + 1} @{peer_tag} {ref}" + (" [VID]" if is_video else "")

                    if is_video:
                        tile_img, is_placeholder = await _render_video_sheet_tile(
                            ctx, t_client, downloadable, minfo
                        )
                    else:
                        thumb = _pick_static_photo_thumb(downloadable)
                        tile_img = await _download_sheet_tile(
                            ctx, t_client, downloadable, thumb=thumb, info=minfo
                        )
                        is_placeholder = False

                    tiles.append((tile_label, tile_img))
                    item_meta: dict[str, Any] = {
                        "tile": tile_label,
                        "account": t_label,
                        "chat_id": cid,
                        "chat_title": peer_title,
                        "chat_username": uname,
                        "target_type": target_type,
                        "target": tag,
                        "media_type": mtype or None,
                        "caption": caption,
                        "date": utc_iso(getattr(meta_src, "date", None)),
                    }
                    if t_msg_id is not None:
                        item_meta["msg_id"] = t_msg_id
                    elif t_story_id is not None:
                        item_meta["story_id"] = t_story_id
                    elif t_avatar_idx is not None:
                        item_meta["profile_photo_index"] = t_avatar_idx
                    if is_placeholder:
                        item_meta["placeholder"] = True
                    items.append(item_meta)
                except Exception as exc:
                    if isinstance(exc, GramgrepError) and exc.code in {
                        "CHAT_ACCESS_DENIED",
                        "TOPIC_ACCESS_DENIED",
                    }:
                        raise
                    if _is_rate_limit_exc(exc):
                        raise unwrap_error(
                            exc, account=t_label, category="media", floodgate=ctx.floodgate
                        ) from exc
                    err = unwrap_error(exc, account=t_label, category="media", floodgate=ctx.floodgate)
                    if err.code == "MEDIA_TOO_LARGE":
                        too_large_error = err
                    errors.append(
                        _target_error_entry(idx, t_label, cid, t_msg_id, t_story_id, t_avatar_idx, err)
                    )

            if not tiles:
                if too_large_error is not None:
                    raise too_large_error
                raise GramgrepError("NO_MEDIA", "No downloadable images found for contact sheet.")

            jpeg_bytes, w, h = await ctx.decode(_build_contact_sheet, tiles)
            cols, rows = _sheet_grid_dims(len(tiles))
        finally:
            for _, img in tiles:
                try:
                    img.close()
                except Exception:
                    pass

        payload = {
            "action": "sheet",
            "source": "targets",
            "count": len(items),
            "labels": [it["tile"] for it in items],
            "items": items,
            "errors": errors,
            "skipped": len(errors),
            "width": w,
            "height": h,
            "bytes": len(jpeg_bytes),
            "grid": {"cols": cols, "rows": rows, "width": w, "height": h},
        }
        return [
            TextContent(
                type="text",
                text=ok_response(
                    payload,
                    timer=timer,
                    account=_meta_account(),
                    returned=len(items),
                    scanned=total_targets,
                    truncated=batch_truncated,
                    rate_limit=last_rl,
                ),
            ),
            Image(data=jpeg_bytes, format="jpeg"),
        ]

    # --- action == "transcribe" (up to 10 targets; cache FIRST, graceful stop on RATE_LIMITED/FLOOD_WAIT) ---
    if action == "transcribe":
        results: list[dict[str, Any]] = []
        errors = []
        rate_limited_remaining = 0
        rate_limit_error: dict[str, Any] | None = None
        last_rl = None

        for idx, (t_chat, t_acc, t_msg_id, t_story_id, t_avatar_idx, t_topic) in enumerate(parsed_batch):
            t_label, t_client = await _get_client(t_acc)
            try:
                entity, cid, uname, _ = await _get_peer(t_label, t_client, t_chat)
            except GramgrepError as exc:
                if _is_rate_limit_exc(exc):
                    rate_limited_remaining = len(parsed_batch) - idx
                    rate_limit_error = exc.to_dict()
                    snap_fn = getattr(ctx.floodgate, "snapshot", None)
                    last_rl = snap_fn(t_label, "resolve") if callable(snap_fn) else last_rl
                    break
                if exc.code in {"CHAT_ACCESS_DENIED", "TOPIC_ACCESS_DENIED"}:
                    raise
                errors.append(
                    _target_error_entry(idx, t_label, None, t_msg_id, t_story_id, t_avatar_idx, exc)
                )
                continue

            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                ctx.policy.check_access(chat_id=cid, username=uname)

            if t_msg_id is None:
                ctx.policy.check_access(chat_id=cid, username=uname)
            if t_msg_id is not None:
                prelim_cache_id = t_msg_id
            elif t_story_id is not None:
                prelim_cache_id = -t_story_id
            else:
                errors.append(
                    _target_error_entry(
                        idx,
                        t_label,
                        cid,
                        None,
                        None,
                        t_avatar_idx,
                        GramgrepError("NO_AUDIO", "Profile photos cannot be transcribed."),
                    )
                )
                continue

            cached_stt = None if force else await _get_cached_transcript(ctx, t_label, cid, prelim_cache_id)
            # Old rows without a document ID can still answer unscoped queries locally.
            scoped = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
            if cached_stt and not cached_stt.source_id and scoped is None and t_topic is None:
                entry = _build_transcript_payload(
                    transcript=cached_stt,
                    cached=True,
                    cid=cid,
                    msg_id=t_msg_id,
                    story_id=t_story_id,
                    info=None,
                )
                entry["account"] = t_label
                results.append(entry)
                continue

            if cached_stt is None and not ctx.config.transcribe.configured:
                err_unconf = GramgrepError(
                    "TRANSCRIBE_UNCONFIGURED",
                    "Audio transcription requires TELEGRAM_TRANSCRIBE_OPENAI_API_KEY.",
                )
                if not results and idx == 0 and len(parsed_batch) == 1:
                    raise err_unconf
                errors.append(
                    _target_error_entry(idx, t_label, cid, t_msg_id, t_story_id, t_avatar_idx, err_unconf)
                )
                continue

            try:
                last_rl = await ctx.floodgate.acquire(t_label, "media", peer_key=str(cid))
            except Exception as exc:
                err = unwrap_error(exc, account=t_label, category="media", floodgate=ctx.floodgate)
                if _is_rate_limit_exc(err):
                    rate_limited_remaining = len(parsed_batch) - idx
                    rate_limit_error = err.to_dict()
                    snap_fn = getattr(ctx.floodgate, "snapshot", None)
                    last_rl = snap_fn(t_label, "media") if callable(snap_fn) else last_rl
                    break
                raise err from exc

            try:
                _, downloadable, meta_src, tag, _, cache_id = await _fetch_single_target(
                    ctx,
                    t_client,
                    entity,
                    cid,
                    uname,
                    msg_id=t_msg_id,
                    story_id=t_story_id,
                    profile_photo_index=t_avatar_idx,
                    topic_id=t_topic,
                )
                info = extract_media_info(meta_src)
                if info is None:
                    raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
                if cached_stt and not cached_stt.matches(media_source_id(downloadable)):
                    cached_stt = None
                transcript = cached_stt or await transcribe_media(
                    ctx, t_client, t_label, cid, cache_id, downloadable, info
                )
                entry = _build_transcript_payload(
                    transcript=transcript,
                    cached=cached_stt is not None,
                    cid=cid,
                    msg_id=t_msg_id,
                    story_id=t_story_id,
                    info=info,
                )
                entry["account"] = t_label
                results.append(entry)
            except Exception as exc:
                if isinstance(exc, GramgrepError) and exc.code in {
                    "CHAT_ACCESS_DENIED",
                    "TOPIC_ACCESS_DENIED",
                }:
                    raise
                err = unwrap_error(exc, account=t_label, category="media", floodgate=ctx.floodgate)
                if _is_rate_limit_exc(err):
                    rate_limited_remaining = len(parsed_batch) - idx
                    rate_limit_error = err.to_dict()
                    snap_fn = getattr(ctx.floodgate, "snapshot", None)
                    last_rl = snap_fn(t_label, "media") if callable(snap_fn) else last_rl
                    break
                errors.append(_target_error_entry(idx, t_label, cid, t_msg_id, t_story_id, t_avatar_idx, err))

        if (
            not results
            and rate_limited_remaining == 0
            and errors
            and all(e.get("code") == "TRANSCRIBE_UNCONFIGURED" for e in errors)
        ):
            raise GramgrepError(
                "TRANSCRIBE_UNCONFIGURED",
                "Audio transcription requires TELEGRAM_TRANSCRIBE_OPENAI_API_KEY.",
            )

        if last_rl is None and accounts_used:
            snap_fn = getattr(ctx.floodgate, "snapshot", None)
            if callable(snap_fn):
                last_rl = snap_fn(next(iter(accounts_used)), "media")

        payload_stt: dict[str, Any] = {
            "action": "transcribe",
            "source": "targets",
            "count": len(results),
            "items": results,
            "errors": errors,
            "rate_limited_remaining": rate_limited_remaining,
        }
        if rate_limit_error is not None:
            payload_stt["rate_limit_error"] = rate_limit_error

        return ok_response(
            payload_stt,
            timer=timer,
            account=_meta_account(),
            returned=len(results),
            scanned=total_targets,
            truncated=bool(batch_truncated or rate_limited_remaining > 0),
            rate_limit=last_rl,
        )

    # --- action == "info" (up to 30 targets across chats) ---
    info_items: list[dict[str, Any]] = []
    errors = []
    acquired_accounts: set[str] = set()
    acquired_info_peers: set[tuple[str, str]] = set()
    messages_by_peer: dict[tuple[str | None, int | str], dict[int, Any]] = {}
    last_rl = None

    for idx, (t_chat, t_acc, t_msg_id, t_story_id, t_avatar_idx, t_topic) in enumerate(parsed_batch):
        t_label, t_client = await _get_client(t_acc)
        try:
            entity, cid, uname, is_forum = await _get_peer(t_label, t_client, t_chat)
        except GramgrepError as exc:
            if _is_rate_limit_exc(exc) or exc.code in {"CHAT_ACCESS_DENIED", "TOPIC_ACCESS_DENIED"}:
                raise
            errors.append(_target_error_entry(idx, t_label, None, t_msg_id, t_story_id, t_avatar_idx, exc))
            continue

        if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
            ctx.policy.check_access(chat_id=cid, username=uname)

        if t_label not in acquired_accounts:
            last_rl = await ctx.floodgate.acquire(t_label, "media")
            acquired_accounts.add(t_label)
        info_peer_key = (t_label, str(cid))
        if info_peer_key not in acquired_info_peers:
            await ctx.floodgate.acquire(t_label, "default", peer_key=str(cid))
            acquired_info_peers.add(info_peer_key)

        try:
            if t_msg_id is not None:
                key = (t_acc, t_chat)
                if key not in messages_by_peer:
                    ids = list(
                        dict.fromkeys(
                            target.msg_id
                            for target in parsed_batch
                            if (target.account, target.chat) == key and target.msg_id is not None
                        )
                    )
                    fetched = await t_client.get_messages(entity, ids=ids)
                    if not isinstance(fetched, list):
                        fetched = [fetched]
                    messages_by_peer[key] = {m.id: m for m in fetched if m is not None}
                target_type, _, meta_src, tag, caption, _ = _message_target(
                    ctx, messages_by_peer[key].get(t_msg_id), t_msg_id, entity, cid, uname, t_topic
                )
            else:
                target_type, _, meta_src, tag, caption, _ = await _fetch_single_target(
                    ctx,
                    t_client,
                    entity,
                    cid,
                    uname,
                    msg_id=None,
                    story_id=t_story_id,
                    profile_photo_index=t_avatar_idx,
                    topic_id=t_topic,
                )
            info = extract_media_info(meta_src)
            if info is None:
                raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
            entry_info: dict[str, Any] = {
                "account": t_label,
                "chat_id": cid,
                "chat_title": entity_title(entity),
                "chat_username": uname,
                "target_type": target_type,
                "target": tag,
                **info,
            }
            if t_msg_id is not None:
                entry_info["msg_id"] = t_msg_id
                entry_info["date"] = utc_iso(getattr(meta_src, "date", None))
                entry_info["topic_id"] = extract_topic_id(meta_src, is_forum=is_forum)
            elif t_story_id is not None:
                entry_info["story_id"] = t_story_id
                entry_info["date"] = utc_iso(getattr(meta_src, "date", None))
            elif t_avatar_idx is not None:
                entry_info["profile_photo_index"] = t_avatar_idx
                entry_info["date"] = utc_iso(getattr(meta_src, "date", None))
            if caption:
                entry_info["caption"] = caption
            info_items.append(entry_info)
        except Exception as exc:
            if isinstance(exc, GramgrepError) and exc.code in {
                "CHAT_ACCESS_DENIED",
                "TOPIC_ACCESS_DENIED",
            }:
                raise
            if _is_rate_limit_exc(exc):
                raise unwrap_error(exc, account=t_label, category="media", floodgate=ctx.floodgate) from exc
            err = unwrap_error(exc, account=t_label, category="media", floodgate=ctx.floodgate)
            errors.append(_target_error_entry(idx, t_label, cid, t_msg_id, t_story_id, t_avatar_idx, err))

    return ok_response(
        {
            "action": "info",
            "source": "targets",
            "count": len(info_items),
            "items": info_items,
            "errors": errors,
        },
        timer=timer,
        account=_meta_account(),
        returned=len(info_items),
        scanned=total_targets,
        truncated=batch_truncated,
        rate_limit=last_rl,
    )


async def tg_media_impl(
    ctx: AppContext,
    *,
    timer: CallTimer | None = None,
    chat: int | str | None = None,
    msg_id: int | None = None,
    msg_ids: list[int] | None = None,
    story_id: int | None = None,
    story_ids: list[int] | None = None,
    profile_photo_index: int | None = None,
    targets: list[dict[str, Any]] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    topic_id: int | None = None,
    limit: int = 16,
    cursor: str | None = None,
    action: str = "info",
    account: str | None = None,
    subdir: str | None = None,
    force: bool = False,
    start_sec: float | None = None,
    end_sec: float | None = None,
    frames: int | None = None,
    at_sec: float | None = None,
    timestamps: bool = False,
) -> str | list[TextContent | Image]:
    if timer is None:
        timeout = ctx.config.tool_timeout_sec
        timer = CallTimer(timeout if timeout and timeout > 0 else None)

    require_tool_enabled(ctx.config.security, "media")
    act = (action or "info").strip().lower()
    if act not in {"info", "view", "sheet", "download", "transcribe", "inspect"}:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"Unsupported action '{action}'. Use info, view, sheet, download, transcribe, or inspect.",
        )

    if act == "download" and not ctx.config.security.allow_media_download:
        raise GramgrepError(
            "DOWNLOAD_DISABLED",
            "Media downloads are disabled by TELEGRAM_EXPOSED_TOOLS.",
        )

    request = Inspection(start_sec, end_sec, frames, at_sec)
    if type(timestamps) is not bool or (
        timestamps
        and (
            act not in {"inspect", "transcribe"} or request.targeted or (msg_id is None and story_id is None)
        )
    ):
        raise GramgrepError(
            "INVALID_ARGUMENT", "Use timestamps=true with one full inspect or transcribe request."
        )
    if request.targeted and (
        act != "inspect"
        or (msg_id is None and story_id is None)
        or from_date is not None
        or to_date is not None
    ):
        raise GramgrepError("INVALID_ARGUMENT", "Video controls require inspect on one message or story.")
    if type(force) is not bool:
        raise GramgrepError("INVALID_ARGUMENT", "force must be a boolean.")
    if force and act not in {"inspect", "transcribe"}:
        raise GramgrepError("INVALID_ARGUMENT", "force applies to inspect and transcribe only.")
    for key, value in (("msg_id", msg_id), ("story_id", story_id), ("topic_id", topic_id)):
        if value is not None:
            positive_id(value, key)
    if profile_photo_index is not None and (type(profile_photo_index) is not int or profile_photo_index < 0):
        raise GramgrepError("INVALID_ARGUMENT", "profile_photo_index must be a nonnegative integer.")
    if act == "sheet":
        for key, ids in (("msg_ids", msg_ids), ("story_ids", story_ids)):
            if ids is not None:
                if not isinstance(ids, list) or not ids:
                    raise GramgrepError("INVALID_ARGUMENT", f"{key} must be a nonempty list.")
                for value in ids[:_MAX_SHEET_ITEMS]:
                    positive_id(value, key)
    if sum(x is not None for x in (targets, msg_ids, story_ids, msg_id, story_id, profile_photo_index)) > 1:
        raise GramgrepError("INVALID_ARGUMENT", "Specify a single media selector.")
    if act in {"info", "transcribe"}:
        if msg_ids is not None:
            targets = [{"msg_id": i} for i in msg_ids]
        if story_ids is not None:
            targets = [{"story_id": i} for i in story_ids]
    elif act != "sheet" and (msg_ids is not None or story_ids is not None):
        raise GramgrepError("INVALID_ARGUMENT", "Use msg_ids or story_ids with info, sheet or transcribe.")

    # 1. Multi-peer targets batching (sheet / transcribe / info)
    if targets is not None:
        return await _handle_targets_batch(
            ctx,
            timer=timer,
            targets=targets,
            action=act,
            default_chat=chat,
            default_account=account,
            default_topic=topic_id,
            force=force,
        )

    if topic_id is not None and (
        _is_stories_feed_chat(chat)
        or story_id is not None
        or story_ids is not None
        or profile_photo_index is not None
    ):
        raise GramgrepError("INVALID_ARGUMENT", "topic_id only applies to forum messages.")

    # 2. Stories feed mode (chat in {"feed", "stories_feed"})
    if _is_stories_feed_chat(chat):
        return await _handle_stories_feed(
            ctx,
            timer=timer,
            action=act,
            account=account,
            limit=limit,
            cursor=cursor,
        )

    # 3. Single-chat mode requires chat
    if chat is None or (isinstance(chat, str) and not chat.strip()):
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "chat is required (or pass targets=[...] or chat='feed').",
        )

    label, client, _ = await acquire_client(ctx, account)
    try:
        entity = await resolve_chat_peer(ctx, client, label, chat)
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="resolve", floodgate=ctx.floodgate) from exc

    cid = entity_id(entity)
    uname = entity_username(entity)
    is_forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))
    if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
        ctx.policy.check_access(chat_id=cid, username=uname)

    if (
        story_id is not None
        or story_ids is not None
        or profile_photo_index is not None
        or topic_id is not None
    ):
        ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
    if topic_id is not None and not is_forum:
        raise GramgrepError("INVALID_ARGUMENT", "topic_id requires a forum.")

    # Validate explicit target on action="sheet" (or route to chat photos-by-date sheet)
    # before consuming a FloodGate slot.
    if act == "sheet":
        has_sheet_target = (
            bool(msg_ids)
            or bool(story_ids)
            or (profile_photo_index is not None)
            or (msg_id is not None)
            or (story_id is not None)
        )
        has_date_range = bool((from_date or "").strip()) or bool((to_date or "").strip())
        if not has_sheet_target and has_date_range:
            return await _handle_chat_photos_sheet(
                ctx,
                timer=timer,
                label=label,
                client=client,
                entity=entity,
                cid=cid,
                uname=uname,
                is_forum=is_forum,
                from_date=from_date,
                to_date=to_date,
                topic_id=topic_id,
                limit=limit,
                cursor=cursor,
            )
        if not has_sheet_target:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                "action='sheet' requires msg_ids, story_ids, profile_photo_index, targets, from_date/to_date, or chat='feed'.",
            )

    # For action="transcribe", check cache FIRST and fail fast if STT is unconfigured
    # BEFORE consuming a FloodGate media slot.
    cached_stt = None
    if act == "transcribe":
        chosen = sum(x is not None for x in (msg_id, story_id, profile_photo_index))
        if chosen != 1:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                "Specify exactly one of msg_id, story_id, or profile_photo_index.",
            )
        if msg_id is not None:
            prelim_cache_id = int(msg_id)
        elif story_id is not None:
            prelim_cache_id = -int(story_id)
        else:
            raise GramgrepError("NO_AUDIO", "Profile photos cannot be transcribed.")

        cached_stt = (
            None
            if force
            else await _get_cached_transcript(ctx, label, cid, prelim_cache_id, timestamps=timestamps)
        )
        scoped = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
        if cached_stt and not cached_stt.source_id and scoped is None and topic_id is None:
            return ok_response(
                _build_transcript_payload(
                    transcript=cached_stt,
                    cached=True,
                    cid=cid,
                    msg_id=msg_id,
                    story_id=story_id,
                    info=None,
                    timestamps=timestamps,
                ),
                timer=timer,
                account=label,
                rate_limit=ctx.floodgate.snapshot(label, "media"),
            )

        if cached_stt is None and not ctx.config.transcribe.configured:
            raise GramgrepError(
                "TRANSCRIBE_UNCONFIGURED",
                "Audio transcription requires TELEGRAM_TRANSCRIBE_OPENAI_API_KEY.",
            )

    rl = await ctx.floodgate.acquire(label, "media", peer_key=str(cid))

    try:
        # Contact sheet action accepts multi-item targets; items are decoded and downscaled one-by-one.
        if act == "sheet":
            tiles: list[tuple[str, PILImage.Image]] = []
            skipped = 0
            too_large_error: GramgrepError | None = None
            unavailable_stories = 0
            try:
                if msg_ids:
                    fetched = await client.get_messages(
                        entity, ids=[int(i) for i in msg_ids[:_MAX_SHEET_ITEMS]]
                    )
                    if not isinstance(fetched, list):
                        fetched = [fetched] if fetched is not None else []
                    for m in fetched:
                        if m is None or m.id not in msg_ids[:_MAX_SHEET_ITEMS]:
                            skipped += 1
                            continue
                        _message_target(ctx, m, m.id, entity, cid, uname, topic_id)
                        minfo = extract_media_info(m) or {}
                        thumb = (
                            -1
                            if minfo.get("type") in {"video", "video_note", "animation"}
                            else _pick_static_photo_thumb(m)
                        )
                        try:
                            tile_img = await _download_sheet_tile(ctx, client, m, thumb=thumb, info=minfo)
                            tiles.append((f"#{m.id}", tile_img))
                        except Exception as exc:
                            if _is_rate_limit_exc(exc):
                                raise
                            if isinstance(exc, GramgrepError) and exc.code == "MEDIA_TOO_LARGE":
                                too_large_error = exc
                            skipped += 1
                elif story_ids:
                    res = await client(
                        functions.stories.GetStoriesByIDRequest(
                            peer=entity, id=[int(i) for i in story_ids[:_MAX_SHEET_ITEMS]]
                        )
                    )
                    for st in (getattr(res, "stories", res) or [])[:_MAX_SHEET_ITEMS]:
                        if _is_unavailable_story(st) or st.id not in story_ids[:_MAX_SHEET_ITEMS]:
                            unavailable_stories += 1
                            skipped += 1
                            continue
                        minfo = extract_media_info(st) or {}
                        dl_obj = getattr(st, "media", st)
                        thumb = (
                            -1
                            if minfo.get("type") in {"video", "video_note", "animation"}
                            else _pick_static_photo_thumb(dl_obj)
                        )
                        try:
                            tile_img = await _download_sheet_tile(
                                ctx, client, dl_obj, thumb=thumb, info=minfo
                            )
                            tiles.append((f"story#{st.id}", tile_img))
                        except Exception as exc:
                            if _is_rate_limit_exc(exc):
                                raise
                            if isinstance(exc, GramgrepError) and exc.code == "MEDIA_TOO_LARGE":
                                too_large_error = exc
                            skipped += 1
                elif profile_photo_index is not None:
                    start_idx = max(0, int(profile_photo_index))
                    photos = await client.get_profile_photos(entity, limit=start_idx + _MAX_SHEET_ITEMS)
                    for idx, ph in enumerate(
                        list(photos or [])[start_idx : start_idx + _MAX_SHEET_ITEMS], start=start_idx
                    ):
                        minfo = extract_media_info(ph) or {}
                        thumb = _pick_static_photo_thumb(ph)
                        try:
                            tile_img = await _download_sheet_tile(ctx, client, ph, thumb=thumb, info=minfo)
                            tiles.append((f"avatar#{idx}", tile_img))
                        except Exception as exc:
                            if _is_rate_limit_exc(exc):
                                raise
                            if isinstance(exc, GramgrepError) and exc.code == "MEDIA_TOO_LARGE":
                                too_large_error = exc
                            skipped += 1
                elif msg_id is not None or story_id is not None:
                    _, downloadable, meta_src, tag, _, _ = await _fetch_single_target(
                        ctx,
                        client,
                        entity,
                        cid,
                        uname,
                        msg_id=msg_id,
                        story_id=story_id,
                        profile_photo_index=profile_photo_index,
                        topic_id=topic_id,
                    )
                    minfo = extract_media_info(meta_src) or {}
                    thumb = (
                        -1
                        if minfo.get("type") in {"video", "video_note", "animation"}
                        else _pick_static_photo_thumb(downloadable)
                    )
                    tile_img = await _download_sheet_tile(ctx, client, downloadable, thumb=thumb, info=minfo)
                    tiles.append((tag, tile_img))
                else:
                    raise GramgrepError(
                        "INVALID_ARGUMENT",
                        "action='sheet' requires msg_ids, story_ids, or profile_photo_index.",
                    )

                if not tiles:
                    if too_large_error is not None:
                        raise too_large_error
                    if story_ids and unavailable_stories > 0 and unavailable_stories == skipped:
                        raise GramgrepError(
                            "STORY_NOT_FOUND", "Requested stories are deleted or unavailable."
                        )
                    raise GramgrepError("NO_MEDIA", "No downloadable images found for contact sheet.")

                jpeg_bytes, w, h = await ctx.decode(_build_contact_sheet, tiles)
                labels = [t[0] for t in tiles]
                count = len(tiles)
            finally:
                for _, img in tiles:
                    try:
                        img.close()
                    except Exception:
                        pass

            payload = {
                "count": count,
                "labels": labels,
                "width": w,
                "height": h,
                "bytes": len(jpeg_bytes),
                "skipped": skipped,
            }
            return [
                TextContent(
                    type="text",
                    text=ok_response(
                        payload,
                        timer=timer,
                        account=label,
                        returned=count,
                        rate_limit=rl,
                        truncated=len(msg_ids or story_ids or []) > _MAX_SHEET_ITEMS,
                    ),
                ),
                Image(data=jpeg_bytes, format="jpeg"),
            ]

        target_type, downloadable, meta_src, tag, caption, cache_id = await _fetch_single_target(
            ctx,
            client,
            entity,
            cid,
            uname,
            msg_id=msg_id,
            story_id=story_id,
            profile_photo_index=profile_photo_index,
            topic_id=topic_id,
        )
        info = extract_media_info(meta_src)

        if act == "info":
            if info is None:
                raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
            payload: dict[str, Any] = {"target_type": target_type, "target": tag, **info}
            if caption:
                payload["caption"] = caption
            return ok_response(payload, timer=timer, account=label, rate_limit=rl)

        if act == "view":
            if info is None:
                raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
            _validate_viewable_media(target_type, info)
            return await _do_view(
                ctx, client, label, target_type, tag, downloadable, info, caption, timer=timer, rl=rl
            )

        if act == "download":
            if info is None:
                raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
            if not ctx.config.security.allow_media_download:
                raise GramgrepError(
                    "DOWNLOAD_DISABLED",
                    "Media downloads are disabled by TELEGRAM_EXPOSED_TOOLS.",
                )

            async with ctx.audit.operation(
                tool="media",
                action="download",
                account=label,
                chat_id=cid,
                detail={"target": target_type, "id": cache_id},
            ):
                # Resolve/create download directory ONLY AFTER auth, policy, floodgate, and target checks.
                target_dir = await asyncio.to_thread(ctx.sandbox.resolve_download_dir, subdir)

                is_video_photo = (info.get("type") == "photo" or target_type == "profile_photo") and (
                    _has_video_sizes(downloadable) or bool(info.get("has_video"))
                )
                ext = ""
                if info.get("filename") and "." in str(info["filename"]):
                    ext = _safe_ext(Path(str(info["filename"])).suffix)
                elif is_video_photo:
                    ext = ".mp4"
                elif info.get("type") == "photo" or target_type == "profile_photo":
                    ext = ".jpg"
                elif info.get("type") == "voice":
                    ext = ".ogg"
                elif info.get("type") in {"video", "video_note"}:
                    ext = ".mp4"

                with tempfile.TemporaryDirectory(prefix="gramgrep_dl_") as tmpdir:
                    # For video profile photos (or unknown ext), omit suffix so Telethon chooses the real extension.
                    tmp_name = "payload" if (is_video_photo or not ext) else f"payload{ext}"
                    downloaded_path = await _download_to_temp_file(
                        client,
                        downloadable,
                        Path(tmpdir),
                        tmp_name,
                        max_bytes=None,
                    )
                    detected_ext = _safe_ext(downloaded_path.suffix)
                    final_ext = detected_ext or ext
                    base_name = _safe_filename(info.get("filename"), f"{tag}{final_ext}")
                    if final_ext and not base_name.lower().endswith(final_ext):
                        if not info.get("filename") or is_video_photo:
                            stem = Path(base_name).stem or tag
                            base_name = _safe_filename(f"{stem}{final_ext}", f"{tag}{final_ext}")
                    chat_prefix = _format_chat_file_prefix(cid)
                    final_name = _safe_filename(f"{chat_prefix}_{tag}_{base_name}", f"{tag}{final_ext}")

                    saved_path, saved_size = await asyncio.to_thread(
                        _commit_download_safely,
                        downloaded_path,
                        target_dir,
                        final_name,
                        ctx.sandbox,
                    )

            return ok_response(
                {
                    "path": str(saved_path),
                    "size": saved_size,
                    "media": info,
                },
                timer=timer,
                account=label,
                rate_limit=rl,
            )

        if act == "transcribe":
            if info is None:
                raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
            return await _do_transcribe(
                ctx,
                client,
                label,
                cid,
                cache_id,
                downloadable,
                info,
                timer=timer,
                rl=rl,
                msg_id=msg_id,
                story_id=story_id,
                cached=cached_stt,
                timestamps=timestamps,
            )

        # action == "inspect"
        if info is None:
            raise GramgrepError("NO_MEDIA", f"Target {tag} has no media.")
        kind = (info.get("type") or "").lower()
        mime = (info.get("mime") or "").partition(";")[0].strip().lower()
        fname = sanitize_name(info.get("filename"))
        ext = Path(fname).suffix.lower() if fname else ""

        if timestamps and kind not in {"voice", "audio", *_MOTION_TYPES}:
            raise GramgrepError("NO_AUDIO", "Timestamps require speech media.")
        if request.targeted and kind not in _MOTION_TYPES:
            raise GramgrepError(
                "INVALID_ARGUMENT", "Video controls require a video, video note or animation."
            )
        if kind in _MOTION_TYPES:
            return await _inspect_video(
                ctx,
                client,
                label,
                cid,
                cache_id,
                target_type,
                tag,
                downloadable,
                info,
                caption,
                timer=timer,
                rl=rl,
                force=force,
                request=request,
                timestamps=timestamps,
            )

        # PDF extraction (streamed directly from disk via pypdf, never loaded into bytes)
        if mime == "application/pdf" or ext == ".pdf":
            _check_media_size(info, MAX_INSPECT_BYTES)
            with tempfile.TemporaryDirectory(prefix="gramgrep_pdf_") as tmpdir:
                pdf_path = await _download_to_temp_file(
                    client,
                    downloadable,
                    Path(tmpdir),
                    "document.pdf",
                    max_bytes=MAX_INSPECT_BYTES,
                )
                text, num_pages, truncated = await ctx.decode(_extract_pdf_text, pdf_path)
            return ok_response(
                {"kind": "pdf", "pages": num_pages, "text": text, "media": info},
                timer=timer,
                account=label,
                truncated=truncated,
                rate_limit=rl,
            )

        doc_kind = document_kind(ext, mime)
        if (
            doc_kind
            or mime.startswith("text/")
            or mime in _TEXT_MIMES
            or ext in _TEXT_EXTS
            or (mime == "application/octet-stream" and not ext)
        ):
            _check_media_size(info, MAX_INSPECT_BYTES)
            with tempfile.TemporaryDirectory(prefix="gramgrep_doc_") as tmpdir:
                doc_path = await _download_to_temp_file(
                    client, downloadable, Path(tmpdir), "document.bin", max_bytes=MAX_INSPECT_BYTES
                )
                if doc_kind in {"docx", "xlsx", "zip"}:
                    details, truncated = await ctx.decode(inspect_archive, doc_path, doc_kind)
                else:
                    excerpt, truncated = await ctx.decode(read_text, doc_path, html=doc_kind == "html")
                    details = {"text": excerpt}
            return ok_response(
                {"kind": doc_kind or "text", **details, "media": info},
                timer=timer,
                account=label,
                truncated=truncated,
                rate_limit=rl,
            )

        # Photos / images / avatars -> view
        if kind == "photo" or mime.startswith("image/") or target_type == "profile_photo":
            return await _do_view(
                ctx, client, label, target_type, tag, downloadable, info, caption, timer=timer, rl=rl
            )

        # Voice / audio -> transcribe when configured or cached
        if kind in {"voice", "audio"}:
            cached_audio = (
                None
                if force
                else await _get_cached_transcript(ctx, label, cid, cache_id, timestamps=timestamps)
            )
            if cached_audio or ctx.config.transcribe.configured or timestamps:
                return await _do_transcribe(
                    ctx,
                    client,
                    label,
                    cid,
                    cache_id,
                    downloadable,
                    info,
                    timer=timer,
                    rl=rl,
                    msg_id=msg_id,
                    story_id=story_id,
                    cached=cached_audio,
                    timestamps=timestamps,
                )
            return ok_response(
                {"kind": kind, "transcribe_configured": False, "media": info},
                timer=timer,
                account=label,
                rate_limit=rl,
            )

        return ok_response(
            {"kind": kind or "binary", "media": info}, timer=timer, account=label, rate_limit=rl
        )
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="media", floodgate=ctx.floodgate) from exc
