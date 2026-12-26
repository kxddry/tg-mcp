"""Telethon object serializers and shared tool runtime helpers."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from telethon import errors as tl_errors
from telethon import utils as tl_utils
from telethon.tl import types

from gramgrep.models import GramgrepError
from gramgrep.security import sanitize_name, sanitize_text
from gramgrep.tools.context import AppContext

logger = logging.getLogger(__name__)

_TL_PEER_CLASSES = (
    types.User,
    types.Chat,
    types.ChatForbidden,
    types.Channel,
    types.ChannelForbidden,
    types.Community,
    types.CommunityForbidden,
    types.PeerUser,
    types.PeerChat,
    types.PeerChannel,
    types.InputPeerUser,
    types.InputPeerChat,
    types.InputPeerChannel,
    types.InputPeerChannelFromMessage,
    types.InputPeerUserFromMessage,
    types.InputChannelFromMessage,
    types.InputUserFromMessage,
    types.InputChannel,
    types.InputUser,
)


def utc_iso(value: Any) -> str | None:
    """Convert a datetime, unix timestamp, or ISO string to an ISO-8601 UTC string (%Y-%m-%dT%H:%M:%SZ)."""
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return raw
        if "T" in raw or " " in raw:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                dt = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return raw
        return raw
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


_iso = utc_iso


def mark_channel_id(raw_id: int | None) -> int | None:
    """Convert a raw positive Telegram channel ID into a marked -100... peer ID."""
    if raw_id is None:
        return None
    val = int(raw_id)
    if val <= 0:
        return val
    return int(tl_utils.get_peer_id(types.PeerChannel(val)))


def entity_id(entity: Any) -> int | None:
    """Return the marked Telegram peer ID for a Telethon object, dialog, peer, or mock."""
    if entity is None:
        return None
    if isinstance(entity, int) and not isinstance(entity, bool):
        return entity
    # Dialog objects already carry the marked `.id`.
    if hasattr(entity, "entity") and hasattr(entity, "id") and isinstance(entity.id, int):
        return int(entity.id)
    if isinstance(entity, _TL_PEER_CLASSES):
        try:
            return int(tl_utils.get_peer_id(entity))
        except Exception:
            pass
    for attr in ("id", "user_id", "chat_id", "channel_id"):
        val = getattr(entity, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def message_peer_id(message: Any) -> int | None:
    """The TL peer is authoritative, even if a wrapper reports another chat."""
    peer = getattr(message, "peer_id", None)
    return entity_id(peer if peer is not None else getattr(message, "chat_id", None))


def response_entities(response: Any) -> dict[int, Any]:
    return {
        uid: obj
        for objects in (getattr(response, "users", ()), getattr(response, "chats", ()))
        for obj in objects or ()
        if (uid := entity_id(obj)) is not None
    }


def entity_username(entity: Any) -> str | None:
    """Return primary or first active username for a Telegram entity."""
    if entity is None:
        return None
    uname = getattr(entity, "username", None)
    if uname:
        return str(uname)
    usernames = getattr(entity, "usernames", None)
    if usernames:
        for entry in usernames:
            if getattr(entry, "active", True) and getattr(entry, "username", None):
                return str(entry.username)
    return None


def chat_type_of(entity: Any, dialog: Any = None) -> str:
    """Classify a Telethon entity (and optional dialog wrapper) into user, bot, group, supergroup, channel, or unknown."""
    if entity is not None:
        if isinstance(entity, types.User):
            return "bot" if getattr(entity, "bot", False) else "user"
        if isinstance(entity, types.Channel):
            if getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False):
                return "supergroup"
            return "channel"
        if isinstance(entity, (types.Chat, types.ChatForbidden)):
            return "group"
    explicit = (
        (getattr(dialog, "chat_type", None) if dialog is not None else None)
        or (getattr(entity, "chat_type", None) if entity is not None else None)
        or (getattr(entity, "type", None) if entity is not None else None)
    )
    if isinstance(explicit, str) and explicit in {"user", "bot", "group", "supergroup", "channel"}:
        return explicit
    if entity is not None:
        if getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False):
            return "supergroup"
        if getattr(entity, "broadcast", False):
            return "channel"
        if getattr(entity, "bot", False):
            return "bot"
        if getattr(entity, "first_name", None) is not None or getattr(entity, "last_name", None) is not None:
            return "user"
    if dialog is not None:
        if getattr(dialog, "is_user", False) or getattr(dialog, "is_private", False):
            return "user"
        if getattr(dialog, "is_group", False):
            return "group"
        if getattr(dialog, "is_channel", False):
            return "channel"
    if entity is not None:
        if getattr(entity, "is_user", False) or getattr(entity, "is_private", False):
            return "user"
        if getattr(entity, "is_group", False):
            return "group"
        if getattr(entity, "is_channel", False):
            return "channel"
        if getattr(entity, "title", None) is not None:
            return "group"
    return "unknown"


def entity_title(entity: Any) -> str:
    """Return a clean human-readable display name for a user, chat, or channel."""
    if entity is None:
        return ""
    title = getattr(entity, "title", None)
    if title:
        return sanitize_name(str(title))
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = " ".join(part for part in (first, last) if part).strip()
    if full:
        return sanitize_name(full)
    name = getattr(entity, "name", None)
    if name:
        return sanitize_name(str(name))
    uname = entity_username(entity)
    if uname:
        return sanitize_name(uname)
    eid = entity_id(entity)
    return str(eid) if eid is not None else ""


def user_status_str(status: Any) -> str | None:
    """Serialize Telethon UserStatus into online / recently / last_week / last_month / ISO."""
    if status is None or isinstance(status, types.UserStatusEmpty):
        return None
    if isinstance(status, str):
        return status
    if isinstance(status, types.UserStatusOnline):
        return "online"
    if isinstance(status, types.UserStatusRecently):
        return "recently"
    if isinstance(status, types.UserStatusLastWeek):
        return "last_week"
    if isinstance(status, types.UserStatusLastMonth):
        return "last_month"
    if isinstance(status, types.UserStatusOffline):
        return utc_iso(getattr(status, "was_online", None))
    was_online = getattr(status, "was_online", None)
    if was_online is not None:
        return utc_iso(was_online)
    cls_name = type(status).__name__.lower()
    if "online" in cls_name:
        return "online"
    if "recently" in cls_name:
        return "recently"
    if "lastweek" in cls_name:
        return "last_week"
    if "lastmonth" in cls_name:
        return "last_month"
    return None


def _utf16_slice(text: str, offset: int, length: int) -> str:
    if not text or length <= 0 or offset < 0:
        return ""
    raw = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(raw):
        return ""
    return raw[start:end].decode("utf-16-le", errors="ignore")


def media_kind(media: Any) -> str | None:
    """Return compact normalized media type string with strict MTProto precedence."""
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None
    if isinstance(media, str):
        return media
    # Check MessageMediaWebPage BEFORE photo (Telethon's msg.photo falls back to webpage.photo).
    if isinstance(media, types.MessageMediaWebPage) or type(media).__name__ == "MessageMediaWebPage":
        return "webpage"
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        return _document_kind(doc)
    if isinstance(media, types.Document):
        return _document_kind(media)
    if isinstance(media, (types.MessageMediaPhoto, types.Photo)):
        return "photo"
    if isinstance(media, types.MessageMediaVenue) or type(media).__name__ == "MessageMediaVenue":
        return "venue"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        return "location"
    if isinstance(media, types.MessageMediaContact):
        return "contact"
    if isinstance(media, types.MessageMediaPoll):
        return "poll"
    if isinstance(media, types.MessageMediaToDo):
        return "todo"
    if isinstance(media, types.MessageMediaDice):
        return "dice"
    if isinstance(media, types.MessageMediaStory):
        return "story"
    if type(media).__name__.startswith("MessageMedia"):
        return "unsupported"
    # Duck-typed mocks
    explicit = getattr(media, "kind", None) or getattr(media, "type", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    if getattr(media, "webpage", None) is not None:
        return "webpage"
    doc = getattr(media, "document", None)
    if doc is not None:
        return _document_kind(doc)
    if getattr(media, "photo", None) is not None:
        return "photo"
    return type(media).__name__.lower()


def _document_kind(doc: Any) -> str:
    """Classify a Document, checking Sticker and Animated strictly before Video."""
    if doc is None:
        return "document"
    attrs = getattr(doc, "attributes", None) or []
    has_video = False
    is_round = False
    has_audio = False
    is_voice = False
    for attr in attrs:
        if isinstance(attr, types.DocumentAttributeSticker):
            return "sticker"
        if isinstance(attr, types.DocumentAttributeAnimated):
            return "animation"
        if isinstance(attr, types.DocumentAttributeVideo):
            has_video = True
            if getattr(attr, "round_message", False):
                is_round = True
        if isinstance(attr, types.DocumentAttributeAudio):
            has_audio = True
            if getattr(attr, "voice", False):
                is_voice = True
    if has_video:
        return "video_note" if is_round else "video"
    if has_audio:
        return "voice" if is_voice else "audio"
    mime = (getattr(doc, "mime_type", None) or "").lower()
    if mime == "image/gif":
        return "animation"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "document"


def _photo_dims(photo: Any) -> tuple[int | None, int | None, int | None]:
    sizes = getattr(photo, "sizes", None) or []
    best_w: int | None = None
    best_h: int | None = None
    best_size: int | None = None
    for s in sizes:
        w = getattr(s, "w", None)
        h = getattr(s, "h", None)
        sz = getattr(s, "size", None)
        if sz is None and hasattr(s, "sizes") and s.sizes:
            try:
                sz = max(s.sizes)
            except Exception:
                sz = None
        if w is not None and (best_w is None or w > best_w):
            best_w = int(w)
            best_h = int(h) if h is not None else best_h
        if isinstance(sz, int) and (best_size is None or sz > best_size):
            best_size = sz
    return best_w, best_h, best_size


def _text_with_entities_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    text = getattr(val, "text", None)
    return str(text) if text is not None else str(val)


def poll_option_token(option: bytes) -> str:
    """Expose printable Telegram option IDs verbatim, escaping reserved and binary IDs."""
    try:
        text = option.decode()
    except UnicodeDecodeError:
        text = ""
    if text and text.isprintable() and not text.startswith("hex:"):
        return text
    return "hex:" + option.hex()


def media_source_id(obj: Any) -> str | None:
    """Identify an immutable Telegram document, including media on a story."""
    media = getattr(obj, "media", obj)
    doc = media if isinstance(media, types.Document) else getattr(media, "document", None)
    doc_id = getattr(doc, "id", None)
    return f"document:{doc_id}" if type(doc_id) is int and doc_id else None


def extract_media_info(obj: Any) -> dict[str, Any] | None:
    """Extract normalized media metadata from a Message, StoryItem, Photo, or MessageMedia."""
    if obj is None:
        return None
    if isinstance(obj, types.Photo):
        w, h, sz = _photo_dims(obj)
        info: dict[str, Any] = {"type": "photo", "mime": "image/jpeg"}
        if sz is not None:
            info["size"] = sz
        if w is not None:
            info["width"] = w
        if h is not None:
            info["height"] = h
        if getattr(obj, "video_sizes", None):
            info["has_video"] = True
        return info

    has_media_attr = hasattr(obj, "media")
    media = getattr(obj, "media", None) if has_media_attr else obj
    kind = media_kind(media)

    if kind is None and has_media_attr and media is None and not isinstance(obj, types.MessageService):
        explicit_mt = getattr(obj, "media_type", None)
        if isinstance(explicit_mt, str) and explicit_mt:
            kind = explicit_mt
            media = obj
        else:
            for attr, fallback_kind in (
                ("web_preview", "webpage"),
                ("sticker", "sticker"),
                ("gif", "animation"),
                ("voice", "voice"),
                ("video_note", "video_note"),
                ("video", "video"),
                ("audio", "audio"),
                ("photo", "photo"),
                ("poll", "poll"),
                ("geo", "location"),
                ("contact", "contact"),
                ("document", "document"),
            ):
                val = getattr(obj, attr, None)
                if val is not None:
                    kind = fallback_kind
                    media = val if not isinstance(val, bool) else obj
                    break

    if kind is None:
        return None

    info = {"type": kind}

    if kind == "unsupported":
        return {"type": kind, "raw_class": type(media).__name__}
    if isinstance(media, types.MessageMediaToDo):
        todo = media.todo
        completed = {c.id: c for c in media.completions or ()}
        items = []
        for task in todo.list:
            completion = completed.get(task.id)
            item = {
                "id": task.id,
                "text": sanitize_text(_text_with_entities_str(task.title)),
                "completed": completion is not None,
            }
            if completion is not None:
                item["completed_by"] = entity_id(completion.completed_by)
                item["completed_at"] = utc_iso(completion.date)
            items.append(item)
        return {
            "type": kind,
            "title": sanitize_text(_text_with_entities_str(todo.title)),
            "items": items,
            "others_can_append": bool(todo.others_can_append),
            "others_can_complete": bool(todo.others_can_complete),
        }

    # Rich structured media kinds (skip Telethon msg.file fallback to avoid webpage.photo pollution).
    if kind == "webpage" or isinstance(media, types.MessageMediaWebPage):
        wp = getattr(media, "webpage", None) if not isinstance(media, types.WebPage) else media
        if wp is not None and not isinstance(wp, types.WebPageEmpty):
            if getattr(wp, "url", None):
                info["url"] = sanitize_text(str(wp.url))
            if getattr(wp, "site_name", None):
                info["site_name"] = sanitize_name(str(wp.site_name))
            if getattr(wp, "title", None):
                info["title"] = sanitize_text(str(wp.title))
            if getattr(wp, "description", None):
                info["description"] = sanitize_text(str(wp.description))
        return info

    if kind == "poll" or isinstance(media, types.MessageMediaPoll):
        poll = getattr(media, "poll", None)
        results = getattr(media, "results", None)
        if poll is not None:
            info["question"] = sanitize_text(_text_with_entities_str(getattr(poll, "question", None)))
            by_option = {r.option: r for r in getattr(results, "results", None) or ()}
            answers_out: list[dict[str, Any]] = []
            for ans in getattr(poll, "answers", None) or []:
                opt = getattr(ans, "option", b"")
                opt_str = poll_option_token(opt) if isinstance(opt, bytes) else str(opt or "")
                answer: dict[str, Any] = {
                    "text": sanitize_text(_text_with_entities_str(getattr(ans, "text", None))),
                    "option": opt_str,
                }
                result = by_option.get(opt)
                if result is not None:
                    if result.voters is not None:
                        answer["voters"] = result.voters
                    if not getattr(results, "min", False) or result.chosen:
                        answer["chosen"] = bool(result.chosen)
                    if result.correct is not None:
                        answer["correct"] = bool(result.correct)
                answers_out.append(answer)
            if getattr(poll, "multiple_choice", False):
                info["multiple_choice"] = True
            info["answers"] = answers_out
            info["closed"] = bool(getattr(poll, "closed", False))
            info["quiz"] = bool(getattr(poll, "quiz", False))
        if results is not None:
            tv = getattr(results, "total_voters", None)
            if tv is not None:
                info["total_voters"] = int(tv)
            if getattr(results, "solution", None):
                info["solution"] = sanitize_text(results.solution)
        return info

    if kind == "contact" or isinstance(media, types.MessageMediaContact):
        phone = getattr(media, "phone_number", None) or getattr(media, "phone", None)
        if phone:
            info["phone"] = sanitize_name(str(phone))
        first_name = getattr(media, "first_name", None)
        if first_name:
            info["first_name"] = sanitize_name(str(first_name))
        last_name = getattr(media, "last_name", None)
        if last_name:
            info["last_name"] = sanitize_name(str(last_name))
        uid = getattr(media, "user_id", None)
        if uid is not None:
            info["user_id"] = int(uid)
        return info

    if kind in {"location", "venue"} or isinstance(
        media, (types.MessageMediaGeo, types.MessageMediaGeoLive, types.MessageMediaVenue)
    ):
        geo = getattr(media, "geo", None)
        if geo is not None:
            lat = getattr(geo, "lat", None)
            lng = getattr(geo, "long", None)
            if lat is not None:
                info["lat"] = float(lat)
            if lng is not None:
                info["long"] = float(lng)
        title = getattr(media, "title", None)
        if title:
            info["title"] = sanitize_name(str(title))
        address = getattr(media, "address", None)
        if address:
            info["address"] = sanitize_text(str(address))
        return info

    mime: str | None = None
    size: int | None = None
    filename: str | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    sticker_emoji: str | None = None

    doc = getattr(media, "document", None) if not isinstance(media, types.Document) else media
    photo = getattr(media, "photo", None) if not isinstance(media, types.Photo) else media

    if doc is not None:
        mime = getattr(doc, "mime_type", None)
        size = getattr(doc, "size", None)
        for attr in getattr(doc, "attributes", None) or []:
            if isinstance(attr, types.DocumentAttributeFilename):
                filename = sanitize_name(getattr(attr, "file_name", None))
            elif isinstance(attr, types.DocumentAttributeVideo):
                duration = getattr(attr, "duration", duration)
                width = getattr(attr, "w", width)
                height = getattr(attr, "h", height)
            elif isinstance(attr, types.DocumentAttributeAudio):
                duration = getattr(attr, "duration", duration)
            elif isinstance(attr, types.DocumentAttributeImageSize):
                width = getattr(attr, "w", width)
                height = getattr(attr, "h", height)
            elif isinstance(attr, types.DocumentAttributeSticker):
                alt = getattr(attr, "alt", None)
                if alt:
                    sticker_emoji = str(alt)
    elif photo is not None:
        mime = "image/jpeg"
        width, height, size = _photo_dims(photo)

    # Also honor Telethon Message.file or duck-typed mock attributes.
    file_obj = getattr(obj, "file", None)
    if file_obj is not None:
        mime = mime or getattr(file_obj, "mime_type", None)
        size = size if size is not None else getattr(file_obj, "size", None)
        filename = filename or sanitize_name(getattr(file_obj, "name", None))
        duration = duration if duration is not None else getattr(file_obj, "duration", None)
        width = width if width is not None else getattr(file_obj, "width", None)
        height = height if height is not None else getattr(file_obj, "height", None)

    for src in (media,):
        mime = mime or getattr(src, "mime", None) or getattr(src, "mime_type", None)
        size = size if size is not None else getattr(src, "size", None)
        filename = filename or sanitize_name(getattr(src, "filename", None))
        duration = duration if duration is not None else getattr(src, "duration", None)
        width = width if width is not None else getattr(src, "width", None)
        height = height if height is not None else getattr(src, "height", None)

    if mime:
        info["mime"] = str(mime)
    if size is not None:
        info["size"] = int(size)
    if filename:
        info["filename"] = filename
    if duration is not None:
        info["duration"] = round(float(duration), 2)
    if width is not None:
        info["width"] = int(width)
    if height is not None:
        info["height"] = int(height)
    if sticker_emoji:
        info["emoji"] = sticker_emoji
    return info


def extract_links(msg: Any) -> list[str]:
    """Extract deduplicated URLs from message entities and webpage preview."""
    links: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None, *, auto: bool = False) -> None:
        if not raw:
            return
        cleaned = sanitize_text(raw).strip()
        # Telegram auto-links filenames and bare IPs. Explicit targets are intentional.
        bare = "://" not in cleaned
        try:
            parts = urlsplit("//" + cleaned if bare else cleaned)
            host = parts.hostname or ""
            if auto and bare:
                if host.endswith(".md") and not parts.path:
                    return
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    pass
                else:
                    return
            # A preview commonly adds a scheme, normalizes host case and adds a root slash.
            key = cleaned
            if host and (bare or parts.scheme in {"http", "https"}):
                key = repr((parts.netloc.lower(), parts.path or "/", parts.query, parts.fragment))
        except ValueError:
            return
        if cleaned and key not in seen:
            seen.add(key)
            links.append(cleaned)

    text = getattr(msg, "raw_text", None)
    if text is None:
        text = getattr(msg, "message", None) or getattr(msg, "text", None) or ""

    for ent in getattr(msg, "entities", None) or []:
        if isinstance(ent, types.MessageEntityTextUrl) or hasattr(ent, "url"):
            _add(getattr(ent, "url", None))
        elif isinstance(ent, types.MessageEntityUrl):
            _add(_utf16_slice(str(text), int(ent.offset), int(ent.length)), auto=True)

    media = getattr(msg, "media", None)
    webpage = getattr(media, "webpage", None) if media is not None else None
    if webpage is not None:
        _add(getattr(webpage, "url", None))

    for explicit in getattr(msg, "links", None) or []:
        if isinstance(explicit, str):
            _add(explicit)

    return links


def extract_custom_emojis(msg: Any) -> list[dict[str, Any]]:
    """Extract custom emoji entities with document_id and alt text."""
    out: list[dict[str, Any]] = []
    text = getattr(msg, "raw_text", None)
    if text is None:
        text = getattr(msg, "message", None) or getattr(msg, "text", None) or ""

    for ent in getattr(msg, "entities", None) or []:
        if isinstance(ent, types.MessageEntityCustomEmoji) or hasattr(ent, "document_id"):
            doc_id = getattr(ent, "document_id", None)
            if doc_id is not None:
                alt = _utf16_slice(str(text), int(getattr(ent, "offset", 0)), int(getattr(ent, "length", 0)))
                out.append({"document_id": int(doc_id), "alt": alt})

    if not out:
        for explicit in getattr(msg, "custom_emojis", None) or []:
            if isinstance(explicit, dict):
                out.append(explicit)
            elif isinstance(explicit, int):
                out.append({"document_id": explicit, "alt": ""})
    return out


def extract_topic_and_reply(msg: Any, *, is_forum: bool = False) -> tuple[int | None, int | None]:
    """Extract canonical `(topic_id, reply_to_id)` handling MTProto forum topic semantics accurately."""
    action = getattr(msg, "action", None)
    if (
        isinstance(action, types.MessageActionTopicCreate)
        or type(action).__name__ == "MessageActionTopicCreate"
    ):
        mid = getattr(msg, "id", None)
        if mid is not None:
            return (int(mid), None)
        return (1 if is_forum else None, None)

    rt = getattr(msg, "reply_to", None)
    if isinstance(rt, types.MessageReplyStoryHeader) or type(rt).__name__ == "MessageReplyStoryHeader":
        return (1, None) if is_forum else (None, None)

    if isinstance(rt, int) and not isinstance(rt, bool):
        explicit_topic = getattr(msg, "top_msg_id", None)
        if explicit_topic is None:
            explicit_topic = getattr(msg, "topic_id", None)
        tid = int(explicit_topic) if explicit_topic is not None else (1 if is_forum else None)
        return (tid, int(rt))

    if rt is not None:
        is_forum_topic = bool(getattr(rt, "forum_topic", False))
        top_id = getattr(rt, "reply_to_top_id", None)
        if top_id is None:
            top_id = getattr(rt, "top_msg_id", None)
        reply_id = getattr(rt, "reply_to_msg_id", None)

        if is_forum_topic:
            if top_id is not None:
                return (int(top_id), int(reply_id) if reply_id is not None else None)
            # Plain message inside a non-General forum topic: reply_to_msg_id is the topic_id, NOT a real reply!
            tid = int(reply_id) if reply_id is not None else (1 if is_forum else None)
            return (tid, None)
        if top_id is not None and (is_forum or isinstance(rt, types.InputReplyToMessage)):
            # Ordinary discussion threads use reply_to_top_id too, without a forum topic.
            return (int(top_id), int(reply_id) if reply_id is not None else None)
        if is_forum:
            # General topic (topic_id=1) real reply
            return (1, int(reply_id) if reply_id is not None else None)
        return (None, int(reply_id) if reply_id is not None else None)

    # rt is None: check explicit mock attributes, else General topic (1) in a forum.
    top_direct = getattr(msg, "top_msg_id", None)
    if top_direct is None:
        top_direct = getattr(msg, "topic_id", None)
    tid = int(top_direct) if top_direct is not None else (1 if is_forum else None)

    direct_reply = getattr(msg, "reply_to_msg_id", None)
    rid = int(direct_reply) if isinstance(direct_reply, int) and not isinstance(direct_reply, bool) else None
    return (tid, rid)


def extract_topic_id(msg: Any, *, is_forum: bool = False) -> int | None:
    """Extract forum topic_id from a Telethon Message, DraftMessage, or mock."""
    return extract_topic_and_reply(msg, is_forum=is_forum)[0]


def extract_reply_to(msg: Any, *, is_forum: bool = False) -> int | None:
    """Extract real replied-to message ID (never confusing forum topic_id for a reply)."""
    return extract_topic_and_reply(msg, is_forum=is_forum)[1]


extract_reply_to_id = extract_reply_to


_MAX_REACTIONS_PER_REQUEST = 10


def parse_reactions(
    reaction: str | list[str] | None,
    *,
    remove_reaction: bool = False,
) -> tuple[list[Any], list[str], bool]:
    """Parse reaction argument(s) into `(tl_reactions, normalized_labels, is_remove)`."""
    if remove_reaction:
        if reaction is not None:
            has_non_empty = (
                bool(reaction.strip())
                if isinstance(reaction, str)
                else bool(reaction)
                if isinstance(reaction, list)
                else True
            )
            if has_non_empty:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    "Do not pass a non-empty reaction together with remove_reaction=True.",
                )
        return [], [], True

    if reaction is None:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "Provide reaction (emoji string or list) or remove_reaction=True.",
        )

    raw_items: list[str]
    if isinstance(reaction, str):
        cleaned = sanitize_text(reaction).strip()
        raw_items = [cleaned] if cleaned else []
    elif isinstance(reaction, list):
        raw_items = []
        for entry in reaction:
            if not isinstance(entry, str):
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    "Each item in reaction must be a non-empty emoji string.",
                )
            cleaned = sanitize_text(entry).strip()
            if not cleaned:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    "Each item in reaction must be a non-empty emoji string.",
                )
            raw_items.append(cleaned)
    else:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "reaction must be an emoji string or a list of emoji strings.",
        )

    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)

    if len(deduped) > _MAX_REACTIONS_PER_REQUEST:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"Too many reactions in one request (maximum {_MAX_REACTIONS_PER_REQUEST}).",
        )

    tl_reactions: list[Any] = []
    labels: list[str] = []
    for item in deduped:
        if item.startswith("custom:"):
            doc_id_raw = item[len("custom:") :].strip()
            if not doc_id_raw.isdigit() or int(doc_id_raw) <= 0:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Invalid custom emoji reaction '{item}'. Expected 'custom:<positive_document_id>'.",
                )
            doc_id = int(doc_id_raw)
            tl_reactions.append(types.ReactionCustomEmoji(document_id=doc_id))
            labels.append(f"custom:{doc_id}")
        else:
            tl_reactions.append(types.ReactionEmoji(emoticon=item))
            labels.append(item)

    return tl_reactions, labels, len(tl_reactions) == 0


def reaction_label(reaction: Any) -> str | None:
    if reaction is None:
        return None
    if isinstance(reaction, types.ReactionEmoji) or hasattr(reaction, "emoticon"):
        return str(getattr(reaction, "emoticon", ""))
    if isinstance(reaction, types.ReactionCustomEmoji) or hasattr(reaction, "document_id"):
        return f"custom:{reaction.document_id}"
    if isinstance(reaction, types.ReactionPaid) or type(reaction).__name__ == "ReactionPaid":
        return "paid"
    if isinstance(reaction, str):
        return reaction
    return None


def extract_reactions(msg: Any) -> list[dict[str, Any]]:
    """Extract reaction counts and emoji identifiers from a Message or MessageReactions."""
    reactions_obj = (
        msg
        if isinstance(msg, types.MessageReactions) or hasattr(msg, "results")
        else getattr(msg, "reactions", None)
    )
    if reactions_obj is None:
        return []
    results = getattr(reactions_obj, "results", reactions_obj)
    if not isinstance(results, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in results:
        if isinstance(item, dict):
            out.append(item)
            continue
        label = reaction_label(getattr(item, "reaction", None))
        entry: dict[str, Any] = {
            "emoji": label or "unknown",
            "count": int(getattr(item, "count", 0) or 0),
        }
        if getattr(item, "chosen_order", None) is not None or getattr(item, "chosen", False):
            entry["chosen"] = True
        out.append(entry)
    return out


def extract_recent_reactions(msg: Any) -> list[dict[str, Any]]:
    """Extract per-peer recent reactions (who reacted and when) when provided by Telegram."""
    reactions_obj = (
        msg
        if isinstance(msg, types.MessageReactions) or hasattr(msg, "recent_reactions")
        else getattr(msg, "reactions", None)
    )
    if reactions_obj is None:
        return []
    recent = getattr(reactions_obj, "recent_reactions", None)
    if not isinstance(recent, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in recent:
        if isinstance(item, dict):
            out.append(dict(item))
            continue
        label = reaction_label(getattr(item, "reaction", None))
        peer_id = entity_id(getattr(item, "peer_id", None))
        entry: dict[str, Any] = {
            "peer_id": peer_id,
            "emoji": label or "unknown",
        }
        date_iso = utc_iso(getattr(item, "date", None))
        if date_iso is not None:
            entry["date"] = date_iso
        if getattr(item, "my", False):
            entry["my"] = True
        if getattr(item, "big", False):
            entry["big"] = True
        if getattr(item, "unread", False):
            entry["unread"] = True
        out.append(entry)
    return out


def extract_buttons(msg: Any) -> list[list[dict[str, Any]]]:
    """Extract inline/reply keyboard buttons cleanly across Telethon 1.46 TL and high-level forms."""
    rows_out: list[list[dict[str, Any]]] = []
    markup = getattr(msg, "reply_markup", None)
    tl_rows = getattr(markup, "rows", None) if markup is not None else None

    if tl_rows:
        for row in tl_rows:
            btns = getattr(row, "buttons", row)
            row_items: list[dict[str, Any]] = []
            for btn in btns or []:
                item: dict[str, Any] = {"text": sanitize_name(getattr(btn, "text", None))}
                btype = getattr(btn, "type", None)
                url = getattr(btn, "url", None) or (
                    getattr(btype, "url", None) if btype is not None else None
                )
                data = getattr(btn, "data", None) or (
                    getattr(btype, "data", None) if btype is not None else None
                )
                if isinstance(markup, types.ReplyKeyboardMarkup) and btype is not None:
                    item["type"] = type(btype).__name__.removeprefix("ButtonType")
                if url:
                    item["url"] = sanitize_text(str(url))
                if data is not None:
                    if isinstance(data, bytes):
                        try:
                            item["callback_data"] = data.decode("utf-8")
                        except UnicodeDecodeError:
                            item["callback_hex"] = data.hex()
                    else:
                        item["callback_data"] = str(data)
                row_items.append(item)
            if row_items:
                rows_out.append(row_items)
        return rows_out

    # Fallback: Telethon high-level Message.buttons or mock 2D list
    high_buttons = getattr(msg, "buttons", None)
    if high_buttons:
        for row in high_buttons:
            row_items = []
            for btn in row or []:
                if isinstance(btn, dict):
                    row_items.append(btn)
                    continue
                item = {"text": sanitize_name(getattr(btn, "text", None))}
                url = getattr(btn, "url", None)
                data = getattr(btn, "data", None)
                if url:
                    item["url"] = sanitize_text(str(url))
                if data is not None:
                    item["callback_data"] = (
                        data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
                    )
                row_items.append(item)
            if row_items:
                rows_out.append(row_items)
    return rows_out


def notify_category_for_chat_type(chat_type: str) -> str:
    """Map chat_type to Telegram global PeerNotifySettings category."""
    ct = (chat_type or "").strip().lower()
    if ct == "channel":
        return "broadcasts"
    if ct in {"group", "supergroup"}:
        return "chats"
    return "users"


def _parse_mute_until_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return float(dt.timestamp())
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            dt = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
            return float(dt.timestamp())
        except ValueError:
            return None
    return None


def notify_settings_to_dict(settings: Any) -> dict[str, Any]:
    """Normalize a Telethon PeerNotifySettings or Mapping to `{'silent': bool|None, 'mute_until': float|None}`."""
    if settings is None:
        return {"silent": None, "mute_until": None}
    if isinstance(settings, Mapping):
        raw_silent = settings.get("silent")
        raw_mute = settings.get("mute_until")
    else:
        raw_silent = getattr(settings, "silent", None)
        raw_mute = getattr(settings, "mute_until", None)
    silent = raw_silent if isinstance(raw_silent, bool) else None
    mute_until = _parse_mute_until_ts(raw_mute)
    return {"silent": silent, "mute_until": mute_until}


def _eval_notify_level(settings: Any, now_ts: float) -> bool | None:
    """Evaluate a single PeerNotifySettings level returning True (muted), False (explicitly unmuted), or None (inherit)."""
    if settings is None:
        return None
    if isinstance(settings, Mapping):
        silent = settings.get("silent")
        mute_until = settings.get("mute_until")
        explicit_muted = settings.get("is_muted")
    else:
        silent = getattr(settings, "silent", None)
        mute_until = getattr(settings, "mute_until", None)
        explicit_muted = getattr(settings, "is_muted", None)

    if silent is True:
        return True
    ts = _parse_mute_until_ts(mute_until)
    if ts is not None:
        if ts > now_ts:
            return True
        if ts <= 0:
            return False
    if silent is False:
        return False
    if explicit_muted is not None:
        return bool(explicit_muted)
    return None


def resolve_is_muted(
    peer_settings: Any,
    default_settings: dict[str, Any] | Any | None = None,
    *,
    now: float | None = None,
    parent_settings: Any = None,
) -> bool:
    """Resolve effective mute state across 3-state MTProto overrides (peer -> parent -> global default)."""
    now_ts = time.time() if now is None else float(now)
    for level in (peer_settings, parent_settings, default_settings):
        res = _eval_notify_level(level, now_ts)
        if res is not None:
            return res
    return False


def is_dialog_muted(
    dialog: Any,
    *,
    notify_defaults: dict[str, dict[str, Any]] | None = None,
    chat_type: str | None = None,
    now: float | None = None,
) -> bool:
    """Determine whether a Telethon Dialog (or mock) is currently muted, honoring global notify defaults."""
    explicit = getattr(dialog, "is_muted", None)
    if explicit is not None:
        return bool(explicit)
    explicit2 = getattr(dialog, "muted", None)
    if explicit2 is not None:
        return bool(explicit2)

    inner = getattr(dialog, "dialog", None)
    peer_settings = getattr(inner, "notify_settings", None) if inner is not None else None
    if peer_settings is None:
        peer_settings = getattr(dialog, "notify_settings", None)

    default_settings: Any = None
    if notify_defaults:
        ctype = chat_type
        if ctype is None:
            ent = getattr(dialog, "entity", None)
            ctype = chat_type_of(ent, dialog)
        if ctype and ctype != "unknown":
            cat = notify_category_for_chat_type(ctype)
            default_settings = notify_defaults.get(cat)

    return resolve_is_muted(peer_settings, default_settings, now=now)


def is_dialog_archived(dialog: Any) -> bool:
    """Determine whether a Telethon Dialog (or mock) is in the archive folder (folder_id == 1)."""
    inner = getattr(dialog, "dialog", None)
    inner_fid = getattr(inner, "folder_id", None) if inner is not None else None
    if inner_fid is not None:
        return int(inner_fid) == 1
    fid = getattr(dialog, "folder_id", None)
    if fid is not None:
        return int(fid) == 1
    return bool(getattr(dialog, "archived", False) or getattr(dialog, "is_archived", False))


def serialize_chat(
    obj: Any,
    *,
    is_dialog: bool = False,
    include_last_message: bool = False,
    about: str | None = None,
    participants_count: int | None = None,
    notify_defaults: dict[str, dict[str, Any]] | None = None,
    dialog_override: Any = None,
    folder_ids: list[int] | None = None,
    forum_unread_override: int | None = None,
) -> dict[str, Any]:
    """Serialize a Telethon Dialog or entity (User, Chat, Channel) into a clean canonical dict."""
    has_dialog_wrapper = hasattr(obj, "entity") and getattr(obj, "entity", None) is not None
    entity = obj.entity if has_dialog_wrapper else obj
    effective_is_dialog = bool(is_dialog) or has_dialog_wrapper or dialog_override is not None

    cid = entity_id(obj) if has_dialog_wrapper else entity_id(entity)
    uname = entity_username(entity) or (entity_username(obj) if has_dialog_wrapper else None)
    title = entity_title(entity) or sanitize_name(getattr(obj, "title", None) or getattr(obj, "name", None))
    ctype = chat_type_of(entity, obj if has_dialog_wrapper else None)
    is_bot = ctype == "bot" or bool(getattr(entity, "bot", False))
    is_forum = bool(
        getattr(entity, "forum", False)
        or getattr(entity, "is_forum", False)
        or (getattr(obj, "is_forum", False) if has_dialog_wrapper else False)
    )

    out: dict[str, Any] = {
        "id": cid,
        "type": ctype,
        "title": title,
        "username": uname,
        "bot": is_bot,
        "is_bot": is_bot,
        "is_forum": is_forum,
        "is_monoforum": bool(getattr(entity, "monoforum", False)),
        "is_saved_messages": bool(getattr(entity, "is_self", False)),
    }
    migrated = entity_id(getattr(entity, "migrated_to", None))
    if migrated is not None:
        out["migrated_to"] = migrated
    if getattr(entity, "deactivated", False):
        out["deactivated"] = True
    if getattr(entity, "left", False) or isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
        out["left"] = True

    if effective_is_dialog:
        dlg_source = dialog_override if dialog_override is not None else obj
        inner_dlg = dialog_override if dialog_override is not None else getattr(obj, "dialog", None)

        def _pick_dialog_attr(name: str, default: Any = None, *, prefer_inner: bool = False) -> Any:
            sources = (inner_dlg, dlg_source) if prefer_inner else (dlg_source, inner_dlg)
            for src in sources:
                if src is None:
                    continue
                val = getattr(src, name, None)
                if val is not None:
                    return val
            return default

        raw_unread = int(_pick_dialog_attr("unread_count", 0) or 0)
        if forum_unread_override is not None:
            out["unread_count"] = int(forum_unread_override)
            out["raw_dialog_unread_count"] = raw_unread
        else:
            out["unread_count"] = raw_unread

        out["is_archived"] = is_dialog_archived(dlg_source)
        out["is_muted"] = is_dialog_muted(dlg_source, notify_defaults=notify_defaults, chat_type=ctype)
        pinned_val = _pick_dialog_attr("pinned", None)
        if pinned_val is None:
            pinned_val = _pick_dialog_attr("is_pinned", False)
        out["is_pinned"] = bool(pinned_val)

        out["unread_mark"] = bool(_pick_dialog_attr("unread_mark", False, prefer_inner=True))
        out["unread_mentions_count"] = int(_pick_dialog_attr("unread_mentions_count", 0) or 0)
        out["unread_reactions_count"] = int(_pick_dialog_attr("unread_reactions_count", 0) or 0)

        read_in = _pick_dialog_attr("read_inbox_max_id", None, prefer_inner=True)
        out["read_inbox_max_id"] = int(read_in) if read_in is not None else None
        read_out = _pick_dialog_attr("read_outbox_max_id", None, prefer_inner=True)
        out["read_outbox_max_id"] = int(read_out) if read_out is not None else None
        out["view_forum_as_messages"] = bool(
            _pick_dialog_attr("view_forum_as_messages", False, prefer_inner=True)
        )

        if folder_ids is not None:
            out["folder_ids"] = [int(fid) for fid in folder_ids]
        else:
            explicit_fids = getattr(obj, "folder_ids", None)
            if isinstance(explicit_fids, (list, tuple)):
                out["folder_ids"] = [int(fid) for fid in explicit_fids]

        last_msg = getattr(obj, "message", None)
        if last_msg is not None:
            out["last_msg_id"] = int(last_msg.id) if getattr(last_msg, "id", None) is not None else None
            out["last_msg_at"] = utc_iso(getattr(last_msg, "date", None))
            out["last_msg_out"] = bool(getattr(last_msg, "out", False))
            if include_last_message:
                preview_text = getattr(last_msg, "raw_text", None)
                if preview_text is None:
                    preview_text = getattr(last_msg, "message", None) or getattr(last_msg, "text", None) or ""
                out["last_message"] = {
                    "id": getattr(last_msg, "id", None),
                    "date": utc_iso(getattr(last_msg, "date", None)),
                    "out": bool(getattr(last_msg, "out", False)),
                    "text": sanitize_text(str(preview_text))[:500],
                    "media": media_kind(getattr(last_msg, "media", None)),
                }
        else:
            top_mid = _pick_dialog_attr("top_message", None, prefer_inner=True)
            if top_mid is None:
                top_mid = getattr(obj, "last_msg_id", None)
            if top_mid is not None:
                out["last_msg_id"] = int(top_mid)
            last_at = utc_iso(getattr(obj, "last_msg_at", None) or getattr(obj, "date", None))
            if last_at is not None:
                out["last_msg_at"] = last_at
            last_out = getattr(obj, "last_msg_out", None)
            if last_out is not None:
                out["last_msg_out"] = bool(last_out)

    pcount = (
        participants_count if participants_count is not None else getattr(entity, "participants_count", None)
    )
    if pcount is not None:
        out["participants_count"] = int(pcount)
    if about is not None:
        out["about"] = sanitize_text(about)
    return out


def serialize_user(user: Any, *, full_info: Any = None) -> dict[str, Any]:
    """Serialize a Telethon User (and optional UserFull) into a normalized dict."""
    full_user = getattr(full_info, "full_user", full_info) if full_info is not None else None
    is_bot = bool(getattr(user, "bot", False))
    about = getattr(full_user, "about", None) if full_user is not None else getattr(user, "about", None)
    status = user_status_str(getattr(user, "status", None))

    out: dict[str, Any] = {
        "id": entity_id(user),
        "type": chat_type_of(user),
        "username": entity_username(user),
        "name": entity_title(user),
        "bot": is_bot,
        "is_bot": is_bot,
        "premium": bool(getattr(user, "premium", False)),
    }
    phone = getattr(user, "phone", None)
    if phone:
        out["phone"] = str(phone)
    if status is not None:
        out["status"] = status
    if about is not None:
        out["about"] = sanitize_text(str(about))

    if full_user is not None:
        bot_info = getattr(full_user, "bot_info", None)
        if bot_info is not None:
            bi: dict[str, Any] = {}
            if getattr(bot_info, "description", None):
                bi["description"] = sanitize_text(bot_info.description)
            cmds = getattr(bot_info, "commands", None) or []
            if cmds:
                bi["commands"] = [
                    {"command": sanitize_name(c.command), "description": sanitize_text(c.description)}
                    for c in cmds[:30]
                ]
            if bi:
                out["bot_info"] = bi
        personal_ch = getattr(full_user, "personal_channel_id", None)
        if personal_ch is not None:
            out["personal_channel_id"] = mark_channel_id(int(personal_ch))
        common_cnt = getattr(full_user, "common_chats_count", None)
        if common_cnt is not None:
            out["common_chats_count"] = int(common_cnt)
        stories_obj = getattr(full_user, "stories", None)
        stories_max = getattr(stories_obj, "max_read_id", None) if stories_obj is not None else None
        if stories_max is None and stories_obj is not None:
            items = getattr(stories_obj, "stories", None) or []
            ids = [int(s.id) for s in items if getattr(s, "id", None) is not None]
            if ids:
                stories_max = max(ids)
        if stories_max is None:
            stories_max = getattr(user, "stories_max_id", None)
        stories_max = getattr(stories_max, "max_id", stories_max)
        if isinstance(stories_max, int) and not isinstance(stories_max, bool):
            out["stories_max_id"] = int(stories_max)
    return out


def serialize_profile_photo(photo: Any, *, index: int) -> dict[str, Any]:
    """Serialize a Telethon Photo from get_profile_photos."""
    sizes_out: list[dict[str, Any]] = []
    for s in getattr(photo, "sizes", None) or []:
        entry: dict[str, Any] = {}
        stype = getattr(s, "type", None)
        if stype:
            entry["type"] = str(stype)
        if getattr(s, "w", None) is not None:
            entry["w"] = int(s.w)
        if getattr(s, "h", None) is not None:
            entry["h"] = int(s.h)
        sz = getattr(s, "size", None)
        if isinstance(sz, int):
            entry["size"] = sz
        if entry:
            sizes_out.append(entry)
    return {
        "index": index,
        "id": int(getattr(photo, "id", 0)),
        "date": utc_iso(getattr(photo, "date", None)),
        "has_video": bool(getattr(photo, "video_sizes", None) or getattr(photo, "has_video", False)),
        "sizes": sizes_out,
    }


def serialize_story(story: Any, *, peer: Any = None, peer_id: int | None = None) -> dict[str, Any]:
    """Serialize a Telethon StoryItem into a compact dict."""
    pid = peer_id if peer_id is not None else entity_id(peer)
    views_obj = getattr(story, "views", None)
    views_count = (
        int(views_obj.views_count)
        if views_obj is not None and getattr(views_obj, "views_count", None) is not None
        else (int(views_obj) if isinstance(views_obj, int) else None)
    )
    forwards_count = (
        int(views_obj.forwards_count)
        if views_obj is not None and getattr(views_obj, "forwards_count", None) is not None
        else getattr(story, "forwards", None)
    )
    return {
        "story_id": int(getattr(story, "id", 0)),
        "peer_id": pid,
        "peer_title": entity_title(peer) if peer is not None else "",
        "peer_username": entity_username(peer) if peer is not None else None,
        "date": utc_iso(getattr(story, "date", None)),
        "expire_date": utc_iso(getattr(story, "expire_date", None)),
        "caption": sanitize_text(getattr(story, "caption", None)),
        "media_type": media_kind(getattr(story, "media", None)),
        "views": views_count,
        "forwards": forwards_count,
        "pinned": bool(getattr(story, "pinned", False)),
        "edited": bool(getattr(story, "edited", False)),
    }


def extract_action_info(msg: Any) -> dict[str, Any] | None:
    """Extract structured service action info from MessageService / msg.action."""
    action = getattr(msg, "action", None)
    if action is None:
        return None
    if isinstance(action, dict):
        return dict(action)
    cls_name = type(action).__name__
    if isinstance(action, types.MessageActionPhoneCall) or cls_name == "MessageActionPhoneCall":
        reason = getattr(action, "reason", None)
        reason_name: str | None = None
        if reason is not None:
            reason_name = reason if isinstance(reason, str) else type(reason).__name__
        dur = getattr(action, "duration", None)
        return {
            "type": "phone_call",
            "video": bool(getattr(action, "video", False)),
            "duration": int(dur) if dur is not None else None,
            "reason": reason_name,
        }
    if isinstance(action, types.MessageActionTopicCreate) or cls_name == "MessageActionTopicCreate":
        return {
            "type": "topic_create",
            "title": sanitize_name(getattr(action, "title", None)),
        }
    if isinstance(action, types.MessageActionTopicEdit) or cls_name == "MessageActionTopicEdit":
        info: dict[str, Any] = {"type": "topic_edit"}
        if getattr(action, "title", None) is not None:
            info["title"] = sanitize_name(action.title)
        if getattr(action, "closed", None) is not None:
            info["closed"] = bool(action.closed)
        if getattr(action, "hidden", None) is not None:
            info["hidden"] = bool(action.hidden)
        return info
    if isinstance(action, types.MessageActionPinMessage) or cls_name == "MessageActionPinMessage":
        return {"type": "pin_message"}
    info = {"type": cls_name}
    for attr in (
        "title",
        "users",
        "user_id",
        "channel_id",
        "inviter_id",
        "months",
        "amount",
        "currency",
        "period",
        "auto_setting_from",
    ):
        val = getattr(action, attr, None)
        if val is not None:
            if isinstance(val, str):
                info[attr] = sanitize_name(val)
            elif isinstance(val, (int, float, bool)):
                info[attr] = val
            elif isinstance(val, (list, tuple)) and all(isinstance(x, int) for x in val):
                info[attr] = list(val)
    return info


def extract_forwarded_from(
    msg: Any,
    *,
    sender_map: dict[int, Any] | None = None,
) -> dict[str, Any] | None:
    """Extract structured forward metadata from msg.fwd_from."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    if isinstance(fwd, dict):
        return dict(fwd)
    out: dict[str, Any] = {}
    fwd_from_id = entity_id(getattr(fwd, "from_id", None))
    if fwd_from_id is not None:
        out["from_id"] = fwd_from_id
    fwd_from_name = getattr(fwd, "from_name", None)
    if fwd_from_name:
        out["from_name"] = sanitize_name(str(fwd_from_name))
    elif fwd_from_id is not None and sender_map and fwd_from_id in sender_map:
        resolved = entity_title(sender_map[fwd_from_id])
        if resolved:
            out["from_name"] = resolved
    fwd_date = utc_iso(getattr(fwd, "date", None))
    if fwd_date is not None:
        out["date"] = fwd_date
    if getattr(fwd, "channel_post", None) is not None:
        out["channel_post"] = int(fwd.channel_post)
    if getattr(fwd, "post_author", None):
        out["post_author"] = sanitize_name(str(fwd.post_author))
    saved_peer = entity_id(getattr(fwd, "saved_from_peer", None))
    if saved_peer is not None:
        out["saved_from_peer"] = saved_peer
    if getattr(fwd, "saved_from_msg_id", None) is not None:
        out["saved_from_msg_id"] = int(fwd.saved_from_msg_id)
    return out or None


def build_message_link(
    *,
    chat_id: int | None,
    msg_id: int | None,
    chat_username: str | None = None,
    topic_id: int | None = None,
    is_forum: bool = False,
) -> str | None:
    """Build a canonical t.me deep link for public or private supergroup/channel messages."""
    if not msg_id:
        return None
    include_topic = bool(is_forum and topic_id is not None and int(topic_id) > 1)
    if chat_username:
        uname = chat_username.lstrip("@")
        if include_topic:
            return f"https://t.me/{uname}/{int(topic_id)}/{int(msg_id)}"
        return f"https://t.me/{uname}/{int(msg_id)}"
    if chat_id is not None and int(chat_id) < -1_000_000_000_000:
        bare = abs(int(chat_id)) - 1_000_000_000_000
        if bare > 0:
            if include_topic:
                return f"https://t.me/c/{bare}/{int(topic_id)}/{int(msg_id)}"
            return f"https://t.me/c/{bare}/{int(msg_id)}"
    return None


def serialize_message(
    msg: Any,
    *,
    chat_id: int | None = None,
    chat_username: str | None = None,
    is_forum: bool = False,
    sender: Any = None,
    include_reactions: bool = False,
    include_buttons: bool = False,
    sender_map: dict[int, Any] | None = None,
) -> dict[str, Any]:
    """Serialize a Telethon Message into the canonical tool & mirror message contract."""
    cid = chat_id
    if cid is None:
        cid = entity_id(getattr(msg, "chat_id", None) or getattr(msg, "peer_id", None))

    sender_obj = sender or getattr(msg, "sender", None)
    sender_id = getattr(msg, "sender_id", None)
    if sender_id is None:
        sender_id = (
            entity_id(sender_obj) if sender_obj is not None else entity_id(getattr(msg, "from_id", None))
        )
    if sender_obj is None and sender_map and sender_id is not None:
        sender_obj = sender_map.get(int(sender_id))

    sender_name = (
        entity_title(sender_obj)
        if sender_obj is not None
        else sanitize_name(getattr(msg, "sender_name", None) or getattr(msg, "post_author", None))
    )
    sender_username = (
        entity_username(sender_obj) if sender_obj is not None else getattr(msg, "sender_username", None)
    )

    raw_text = getattr(msg, "raw_text", None)
    if raw_text is None:
        raw_text = getattr(msg, "message", None)
    if raw_text is None:
        raw_text = getattr(msg, "text", None)
    text = sanitize_text(str(raw_text) if raw_text is not None else "")

    topic_id, reply_to = extract_topic_and_reply(msg, is_forum=is_forum)

    msg_id = int(getattr(msg, "id", getattr(msg, "msg_id", 0)) or 0)
    out: dict[str, Any] = {
        "id": msg_id,
        "chat_id": cid,
        "date": utc_iso(getattr(msg, "date", None) or getattr(msg, "date_utc", None)),
        "sender_id": int(sender_id) if sender_id is not None else None,
        "sender": sender_name,
        "sender_username": sender_username,
        "out": bool(getattr(msg, "out", False)),
        "text": text,
        "reply_to": reply_to,
        "topic_id": topic_id,
        "media": extract_media_info(msg),
        "links": extract_links(msg),
        "custom_emojis": extract_custom_emojis(msg),
        "views": getattr(msg, "views", None),
        "forwards": getattr(msg, "forwards", None),
    }

    pinned_val = getattr(msg, "pinned", None)
    if pinned_val is None:
        pinned_val = getattr(msg, "is_pinned", None)
    if pinned_val is not None:
        out["pinned"] = bool(pinned_val)

    edit_date = utc_iso(getattr(msg, "edit_date", None) or getattr(msg, "edit_date_utc", None))
    if edit_date is not None and not getattr(msg, "edit_hide", False):
        out["edit_date"] = edit_date

    grouped_id = getattr(msg, "grouped_id", None)
    if grouped_id is not None:
        out["grouped_id"] = int(grouped_id)

    if bool(getattr(msg, "mentioned", False)):
        out["mentioned"] = True
    if out["media"] and bool(getattr(msg, "media_unread", False)):
        out["media_unread"] = True

    replies = getattr(msg, "replies", None)
    if replies is not None and getattr(replies, "comments", False):
        out["comments_count"] = int(replies.replies)
        if getattr(replies, "channel_id", None):
            out["discussion_chat_id"] = mark_channel_id(replies.channel_id)
    saved_peer = entity_id(getattr(msg, "saved_peer_id", None))
    if saved_peer is not None:
        out["saved_peer_id"] = saved_peer
    if getattr(getattr(msg, "reactions", None), "reactions_as_tags", False):
        out["saved_tags"] = [r["emoji"] for r in extract_reactions(msg)]

    # Telegram offsets are in UTF-16 code units, before sanitization.
    for ent in getattr(msg, "entities", None) or ():
        if isinstance(ent, (types.MessageEntityTextUrl, types.MessageEntityPre, types.MessageEntityCode)):
            part = sanitize_text(_utf16_slice(str(raw_text or ""), ent.offset, ent.length))
            if isinstance(ent, types.MessageEntityTextUrl):
                out.setdefault("anchors", []).append({"text": part, "url": sanitize_text(ent.url)})
            else:
                out.setdefault("code", []).append(
                    {
                        "text": part,
                        "language": sanitize_name(getattr(ent, "language", None)),
                        "inline": isinstance(ent, types.MessageEntityCode),
                    }
                )

    fwd_info = extract_forwarded_from(msg, sender_map=sender_map)
    if fwd_info is not None:
        out["forwarded_from"] = fwd_info

    action_info = extract_action_info(msg)
    if action_info is not None:
        out["action"] = action_info

    rt = getattr(msg, "reply_to", None)
    if rt is not None and not isinstance(rt, int):
        quote_text = getattr(rt, "quote_text", None)
        if quote_text:
            out["reply_quote"] = sanitize_text(str(quote_text))
        if isinstance(rt, types.MessageReplyStoryHeader) or hasattr(rt, "story_id"):
            sid = getattr(rt, "story_id", None)
            if sid is not None:
                out["reply_story_id"] = int(sid)

    link = build_message_link(
        chat_id=cid,
        msg_id=msg_id,
        chat_username=chat_username,
        topic_id=topic_id,
        is_forum=is_forum,
    )
    if link is not None:
        out["link"] = link

    if include_reactions:
        out["reactions"] = extract_reactions(msg)
        recent_reactions = extract_recent_reactions(msg)
        if recent_reactions:
            for reaction in recent_reactions:
                uid = reaction.get("peer_id")
                peer = (sender_map or {}).get(uid) or (sender_obj if uid == sender_id else None)
                if peer is not None:
                    reaction["name"] = entity_title(peer)
            out["recent_reactions"] = recent_reactions
    if include_buttons:
        out["buttons"] = extract_buttons(msg)
        markup = getattr(msg, "reply_markup", None)
        if isinstance(markup, types.ReplyInlineMarkup):
            out["keyboard"] = "inline"
        elif isinstance(markup, types.ReplyKeyboardMarkup):
            out["keyboard"] = "reply"
    return out


def serialize_topic(
    topic: Any,
    *,
    messages_map: dict[int, Any] | None = None,
    users_map: dict[int, Any] | None = None,
    dialog_notify_settings: Any = None,
    notify_defaults: dict[str, dict[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Serialize a Telethon ForumTopic with 3-level mute resolution and top-message activity preview."""
    tid = int(getattr(topic, "id", 0))
    raw_top = getattr(topic, "top_message", None)
    top_msg_id = int(raw_top) if raw_top is not None else None
    created_at = utc_iso(getattr(topic, "date", None))

    top_msg = messages_map.get(top_msg_id) if (messages_map and top_msg_id is not None) else None
    last_activity = utc_iso(getattr(top_msg, "date", None)) if top_msg is not None else None
    if last_activity is None:
        last_activity = created_at

    explicit_muted = getattr(topic, "is_muted", None)
    if explicit_muted is not None:
        is_muted = bool(explicit_muted)
    else:
        default_chats = notify_defaults.get("chats") if isinstance(notify_defaults, Mapping) else None
        is_muted = resolve_is_muted(
            getattr(topic, "notify_settings", None),
            default_chats,
            now=now,
            parent_settings=dialog_notify_settings,
        )

    read_in = getattr(topic, "read_inbox_max_id", None)
    out: dict[str, Any] = {
        "id": tid,
        "title": sanitize_name(getattr(topic, "title", None)),
        "is_closed": bool(getattr(topic, "closed", False) or getattr(topic, "is_closed", False)),
        "is_pinned": bool(getattr(topic, "pinned", False) or getattr(topic, "is_pinned", False)),
        "is_hidden": bool(getattr(topic, "hidden", False) or getattr(topic, "is_hidden", False)),
        "unread_count": int(getattr(topic, "unread_count", 0) or 0),
        "unread_mentions_count": int(getattr(topic, "unread_mentions_count", 0) or 0),
        "unread_reactions_count": int(getattr(topic, "unread_reactions_count", 0) or 0),
        "read_inbox_max_id": int(read_in) if read_in is not None else None,
        "is_muted": is_muted,
        "top_message": top_msg_id,
        "created_at": created_at,
        "last_activity": last_activity,
        "date": created_at,
    }

    if top_msg is not None:
        sender_obj = getattr(top_msg, "sender", None)
        if sender_obj is None and users_map:
            from_eid = entity_id(getattr(top_msg, "from_id", None) or getattr(top_msg, "sender_id", None))
            if from_eid is not None:
                sender_obj = users_map.get(from_eid)
        sender_name = (
            entity_title(sender_obj)
            if sender_obj is not None
            else sanitize_name(getattr(top_msg, "sender_name", None))
        )
        raw_text = getattr(top_msg, "raw_text", None)
        if raw_text is None:
            raw_text = getattr(top_msg, "message", None)
        if raw_text is None:
            raw_text = getattr(top_msg, "text", None) or ""
        out["last_message"] = {
            "id": int(getattr(top_msg, "id", top_msg_id or 0)),
            "date": utc_iso(getattr(top_msg, "date", None)),
            "sender": sender_name,
            "out": bool(getattr(top_msg, "out", False)),
            "text": sanitize_text(str(raw_text))[:200],
            "media": media_kind(getattr(top_msg, "media", None)),
        }
    return out


def serialize_draft(
    peer_id: int,
    draft: Any,
    *,
    topic_id: int | None = None,
    chat_title: str | None = None,
    chat_username: str | None = None,
    chat_type: str | None = None,
    is_forum: bool = False,
) -> dict[str, Any]:
    """Serialize a Telethon DraftMessage normalizing topic_id & reply_to."""
    extracted_topic, reply_to = extract_topic_and_reply(draft, is_forum=False)
    resolved_topic = int(topic_id) if topic_id is not None else extracted_topic
    if resolved_topic is not None and reply_to in (0, resolved_topic):
        reply_to = None
    if reply_to == 0:
        reply_to = None

    raw_text = getattr(draft, "message", None)
    if raw_text is None:
        raw_text = getattr(draft, "raw_text", None)
    if raw_text is None:
        raw_text = getattr(draft, "text", None)

    out: dict[str, Any] = {
        "chat_id": int(peer_id),
        "topic_id": int(resolved_topic) if resolved_topic is not None else None,
        "text": sanitize_text(str(raw_text) if raw_text is not None else ""),
        "reply_to": int(reply_to) if reply_to is not None else None,
        "date": utc_iso(getattr(draft, "date", None) or getattr(draft, "date_utc", None)),
    }
    if chat_title:
        out["chat_title"] = sanitize_name(chat_title)
    if chat_username:
        cleaned_u = sanitize_name(chat_username).lstrip("@").strip()
        if cleaned_u:
            out["chat_username"] = cleaned_u
    if chat_type:
        out["chat_type"] = sanitize_name(chat_type)
    if is_forum:
        out["is_forum"] = True
    return out


def _filter_title(raw_title: Any) -> str:
    if raw_title is None:
        return ""
    if isinstance(raw_title, str):
        return sanitize_name(raw_title)
    text = getattr(raw_title, "text", None)
    return sanitize_name(str(text) if text is not None else str(raw_title))


def _folder_peer_id(peer: Any, self_user_id: int | None) -> int | None:
    if isinstance(peer, types.InputPeerSelf) or type(peer).__name__ == "InputPeerSelf":
        return int(self_user_id) if self_user_id is not None else None
    return entity_id(peer)


def serialize_folder(f: Any, *, self_user_id: int | None = None) -> dict[str, Any]:
    """Serialize a Telethon DialogFilter or DialogFilterChatlist, resolving InputPeerSelf."""
    inc_ids = [
        eid
        for p in (getattr(f, "include_peers", None) or [])
        if (eid := _folder_peer_id(p, self_user_id)) is not None
    ]
    exc_ids = [
        eid
        for p in (getattr(f, "exclude_peers", None) or [])
        if (eid := _folder_peer_id(p, self_user_id)) is not None
    ]
    pin_ids = [
        eid
        for p in (getattr(f, "pinned_peers", None) or [])
        if (eid := _folder_peer_id(p, self_user_id)) is not None
    ]
    is_chatlist = isinstance(f, types.DialogFilterChatlist) or type(f).__name__ == "DialogFilterChatlist"
    out: dict[str, Any] = {
        "id": int(getattr(f, "id", 0)),
        "title": _filter_title(getattr(f, "title", None)),
        "emoticon": getattr(f, "emoticon", None),
        "is_chatlist": is_chatlist,
        "include_peer_ids": inc_ids,
        "exclude_peer_ids": exc_ids,
        "pinned_peer_ids": pin_ids,
    }
    for flag in (
        "contacts",
        "non_contacts",
        "groups",
        "broadcasts",
        "bots",
        "exclude_muted",
        "exclude_read",
        "exclude_archived",
    ):
        val = getattr(f, flag, None)
        if val is not None:
            out[flag] = bool(val)
        elif not is_chatlist:
            out[flag] = False
    return out


def folder_matches_chat(
    folder: Mapping[str, Any],
    chat_dict: Mapping[str, Any],
    *,
    is_contact: bool | None = None,
) -> bool:
    """Evaluate Telegram DialogFilter inclusion/exclusion rules for a serialized dialog."""
    cid = chat_dict.get("id", chat_dict.get("chat_id"))
    if cid is None:
        return False
    cid = int(cid)

    if cid in (folder.get("exclude_peer_ids") or ()):
        return False
    if cid in (folder.get("include_peer_ids") or ()) or cid in (folder.get("pinned_peer_ids") or ()):
        return True
    if folder.get("is_chatlist"):
        return False

    if folder.get("exclude_archived") and chat_dict.get("is_archived"):
        return False
    if folder.get("exclude_muted") and chat_dict.get("is_muted"):
        return False
    if folder.get("exclude_read"):
        has_unread = int(chat_dict.get("unread_count") or 0) > 0 or bool(chat_dict.get("unread_mark", False))
        if not has_unread:
            return False

    ctype = str(chat_dict.get("type", chat_dict.get("chat_type", "unknown")) or "unknown").lower()
    if ctype == "bot":
        return bool(folder.get("bots"))
    if ctype == "channel":
        return bool(folder.get("broadcasts"))
    if ctype in {"group", "supergroup"}:
        return bool(folder.get("groups"))
    if ctype == "user":
        if is_contact is True:
            return bool(folder.get("contacts"))
        if is_contact is False:
            return bool(folder.get("non_contacts"))
        return bool(folder.get("contacts") or folder.get("non_contacts"))
    return False


def _abs_prev(obj: Any) -> dict[str, float] | None:
    if obj is None:
        return None
    cur = getattr(obj, "current", None)
    prev = getattr(obj, "previous", None)
    if cur is None and prev is None:
        return None
    return {"current": round(float(cur or 0), 2), "previous": round(float(prev or 0), 2)}


def serialize_stats(stats_obj: Any) -> dict[str, Any]:
    """Serialize BroadcastStats, MegagroupStats, or MessageStats into compact JSON."""
    if stats_obj is None:
        return {}
    if isinstance(stats_obj, dict):
        return stats_obj
    out: dict[str, Any] = {}
    period = getattr(stats_obj, "period", None)
    if period is not None:
        out["period"] = {
            "min_date": utc_iso(getattr(period, "min_date", None)),
            "max_date": utc_iso(getattr(period, "max_date", None)),
        }
    for field_name in (
        "followers",
        "views_per_post",
        "shares_per_post",
        "reactions_per_post",
        "views_per_story",
        "shares_per_story",
        "reactions_per_story",
        "members",
        "messages",
        "viewers",
        "posters",
    ):
        val = _abs_prev(getattr(stats_obj, field_name, None))
        if val is not None:
            out[field_name] = val
    notif = getattr(stats_obj, "enabled_notifications", None)
    if notif is not None:
        part = getattr(notif, "part", 0) or 0
        total = getattr(notif, "total", 0) or 0
        out["enabled_notifications"] = {
            "part": float(part),
            "total": float(total),
            "pct": round((float(part) / float(total)) * 100.0, 2) if total else 0.0,
        }
    top_posters = getattr(stats_obj, "top_posters", None)
    if top_posters:
        out["top_posters"] = [
            {
                "user_id": int(p.user_id),
                "messages": int(p.messages),
                "avg_chars": int(getattr(p, "avg_chars", 0)),
            }
            for p in top_posters[:15]
        ]
    recent_posts = getattr(stats_obj, "recent_posts_interactions", None)
    if recent_posts:
        out["recent_posts"] = [
            {
                "msg_id": getattr(p, "msg_id", getattr(p, "story_id", None)),
                "views": int(getattr(p, "views", 0)),
                "forwards": int(getattr(p, "forwards", 0)),
                "reactions": int(getattr(p, "reactions", 0)),
            }
            for p in recent_posts[:15]
        ]
    for gname in ("views_graph", "reactions_by_emotion_graph"):
        g = getattr(stats_obj, gname, None)
        if g is not None:
            gjson = getattr(g, "json", None)
            data_str = getattr(gjson, "data", None) if gjson is not None else None
            if isinstance(data_str, str):
                out[gname] = data_str[:4000]
            else:
                g_err = getattr(g, "error", None)
                token = getattr(g, "token", None) or getattr(g, "zoom_token", None)
                if isinstance(g_err, str) and g_err:
                    out[gname] = {"error": sanitize_text(g_err)}
                elif token:
                    out[gname] = {"async_token": token}
    return out


def _opt_bool_int(mapping: Mapping[str, Any], key: str) -> int | None:
    if key in mapping and mapping[key] is not None:
        return int(bool(mapping[key]))
    return None


def _opt_int(mapping: Mapping[str, Any], key: str) -> int | None:
    if key in mapping and mapping[key] is not None:
        return int(mapping[key])
    return None


def chat_to_mirror_row(account: str, chat_dict: dict[str, Any]) -> dict[str, Any]:
    """Convert serialized chat dict into MirrorStore chats row format, keeping omitted dialog fields None for COALESCE."""
    folder_ids_json: str | None = None
    if "folder_ids_json" in chat_dict and chat_dict["folder_ids_json"] is not None:
        raw_f = chat_dict["folder_ids_json"]
        folder_ids_json = raw_f if isinstance(raw_f, str) else json.dumps(raw_f)
    elif "folder_ids" in chat_dict and chat_dict["folder_ids"] is not None:
        folder_ids_json = json.dumps(chat_dict["folder_ids"])

    is_bot_val = chat_dict.get("is_bot")
    if is_bot_val is None:
        is_bot_val = chat_dict.get("bot")

    return {
        "account": account,
        "chat_id": chat_dict["id"],
        "chat_type": chat_dict.get("type", "unknown"),
        "title": chat_dict.get("title", ""),
        "username": chat_dict.get("username"),
        "is_bot": int(bool(is_bot_val)) if is_bot_val is not None else None,
        "is_forum": int(bool(chat_dict.get("is_forum", False))),
        "in_dialogs": 0
        if chat_dict.get("left") or chat_dict.get("deactivated") or chat_dict.get("migrated_to")
        else _opt_bool_int(chat_dict, "in_dialogs"),
        "is_monoforum": _opt_bool_int(chat_dict, "is_monoforum"),
        "is_saved_messages": _opt_bool_int(chat_dict, "is_saved_messages"),
        "migrated_to": _opt_int(chat_dict, "migrated_to"),
        "is_archived": _opt_bool_int(chat_dict, "is_archived"),
        "is_muted": _opt_bool_int(chat_dict, "is_muted"),
        "is_pinned": _opt_bool_int(chat_dict, "is_pinned"),
        "unread_count": _opt_int(chat_dict, "unread_count"),
        "raw_dialog_unread_count": _opt_int(chat_dict, "raw_dialog_unread_count"),
        "unread_mark": _opt_bool_int(chat_dict, "unread_mark"),
        "unread_mentions_count": _opt_int(chat_dict, "unread_mentions_count"),
        "unread_reactions_count": _opt_int(chat_dict, "unread_reactions_count"),
        "read_inbox_max_id": _opt_int(chat_dict, "read_inbox_max_id"),
        "read_outbox_max_id": _opt_int(chat_dict, "read_outbox_max_id"),
        "view_forum_as_messages": _opt_bool_int(chat_dict, "view_forum_as_messages"),
        "last_msg_id": _opt_int(chat_dict, "last_msg_id"),
        "last_msg_at": chat_dict.get("last_msg_at"),
        "last_msg_out": _opt_bool_int(chat_dict, "last_msg_out"),
        "about": chat_dict.get("about"),
        "folder_ids_json": folder_ids_json,
    }


def topic_to_mirror_row(account: str, chat_id: int, topic_dict: dict[str, Any]) -> dict[str, Any]:
    """Convert serialized topic dict into MirrorStore topics row format."""
    top_msg = topic_dict.get("top_message")
    if top_msg is None:
        top_msg = topic_dict.get("top_message_id")
    last_activity = (
        topic_dict.get("last_activity") or topic_dict.get("last_activity_utc") or topic_dict.get("date")
    )
    return {
        "account": account,
        "chat_id": int(chat_id),
        "topic_id": int(topic_dict["id"]),
        "title": topic_dict.get("title", ""),
        "is_closed": int(bool(topic_dict.get("is_closed", False))),
        "is_pinned": int(bool(topic_dict.get("is_pinned", False))),
        "is_hidden": int(bool(topic_dict.get("is_hidden", False))),
        "is_muted": _opt_bool_int(topic_dict, "is_muted"),
        "unread_count": int(topic_dict.get("unread_count", 0) or 0),
        "unread_mentions_count": int(topic_dict.get("unread_mentions_count", 0) or 0),
        "unread_reactions_count": int(topic_dict.get("unread_reactions_count", 0) or 0),
        "read_inbox_max_id": _opt_int(topic_dict, "read_inbox_max_id"),
        "top_message_id": int(top_msg) if top_msg is not None else None,
        "last_activity_utc": last_activity,
    }


def folder_to_mirror_row(account: str, folder_dict: dict[str, Any]) -> dict[str, Any]:
    """Convert serialized folder dict into MirrorStore folders row format."""
    return {
        "account": account,
        "folder_id": int(folder_dict["id"]),
        "title": folder_dict.get("title", ""),
        "is_chatlist": int(bool(folder_dict.get("is_chatlist", False))),
        "filter_json": json.dumps(folder_dict, ensure_ascii=False, separators=(",", ":")),
    }


def message_to_mirror_row(
    account: str,
    msg_dict: dict[str, Any],
    *,
    is_pinned: bool | None = None,
) -> dict[str, Any]:
    """Convert serialized message dict into MirrorStore messages row format."""
    media_obj = msg_dict.get("media")
    media_t = media_obj.get("type") if isinstance(media_obj, dict) else media_obj
    if is_pinned is not None:
        pinned_int: int | None = 1 if is_pinned else 0
    elif msg_dict.get("pinned") is True:
        pinned_int = 1
    elif msg_dict.get("pinned") is False:
        pinned_int = 0
    else:
        pinned_int = None

    fwd_obj = msg_dict.get("forwarded_from")
    action_obj = msg_dict.get("action")
    media = media_obj if isinstance(media_obj, dict) else {}

    def encoded(obj: Any) -> str | None:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) if obj is not None else None

    return {
        "account": account,
        "chat_id": msg_dict["chat_id"],
        "msg_id": msg_dict["id"],
        "snapshot": True,
        "topic_id": msg_dict.get("topic_id"),
        "sender_id": msg_dict.get("sender_id"),
        "sender_name": msg_dict.get("sender", ""),
        "sender_username": msg_dict.get("sender_username"),
        "out": int(bool(msg_dict.get("out", False))),
        "date_utc": msg_dict.get("date"),
        "edit_date_utc": msg_dict.get("edit_date"),
        "text": msg_dict.get("text", ""),
        "reply_to_id": msg_dict.get("reply_to"),
        "media_type": media_t,
        "filename": media.get("filename"),
        "mime_type": media.get("mime"),
        "file_size": media.get("size"),
        "duration": media.get("duration"),
        "media_json": encoded(media_obj),
        "poll_json": encoded(media) if media_t == "poll" else None,
        "todo_json": encoded(media) if media_t == "todo" else None,
        "reply_quote": msg_dict.get("reply_quote"),
        "reactions_json": encoded(msg_dict.get("reactions")),
        "recent_reactions_json": encoded(
            msg_dict.get("recent_reactions", []) if "reactions" in msg_dict else None
        ),
        "comments_count": msg_dict.get("comments_count"),
        "discussion_chat_id": msg_dict.get("discussion_chat_id"),
        "saved_peer_id": msg_dict.get("saved_peer_id"),
        "saved_tags_json": encoded(msg_dict.get("saved_tags")),
        "anchors_json": encoded(msg_dict.get("anchors")),
        "code_json": encoded(msg_dict.get("code")),
        "links_json": json.dumps(msg_dict.get("links") or [], ensure_ascii=False),
        "custom_emojis_json": json.dumps(msg_dict.get("custom_emojis") or [], ensure_ascii=False),
        "views": msg_dict.get("views"),
        "forwards": msg_dict.get("forwards"),
        "grouped_id": msg_dict.get("grouped_id"),
        "forwarded_from_json": json.dumps(fwd_obj, ensure_ascii=False) if fwd_obj else None,
        "action_json": json.dumps(action_obj, ensure_ascii=False) if action_obj else None,
        "mentioned": 1 if msg_dict.get("mentioned") else 0,
        "media_unread": 1 if msg_dict.get("media_unread") else 0,
        "is_pinned": pinned_int,
        "is_deleted": int(bool(msg_dict.get("is_deleted", False))),
    }


async def acquire_client(ctx: AppContext, account: str | None) -> tuple[str, Any, Any]:
    """Call ctx.pool.ensure_connected handling both 2-tuple and 3-tuple return shapes."""
    res = await ctx.pool.ensure_connected(account)
    if isinstance(res, tuple):
        if len(res) == 3:
            return res[0], res[1], res[2]
        if len(res) == 2:
            return res[0], res[1], None
    raise GramgrepError("CLIENT_POOL_ERROR", "Unexpected result from ensure_connected.")


async def resolve_chat_peer(ctx: AppContext, client: Any, account: str, chat: int | str) -> Any:
    """Resolve chat peer using ClientPool.resolve_peer with optional mirror alias and username lookup."""
    resolve_fn = getattr(ctx.mirror, "resolve_alias", None) if ctx.mirror is not None else None
    if resolve_fn is None and ctx.mirror is not None:
        resolve_fn = getattr(ctx.mirror, "get_alias", None)
    username_fn = getattr(ctx.mirror, "resolve_chat_username", None) if ctx.mirror is not None else None

    def _alias_lookup(acc: str, name: str) -> Any:
        if resolve_fn is None:
            return None
        try:
            return resolve_fn(acc, name)
        except TypeError:
            return resolve_fn(name)

    def _username_lookup(acc: str, uname: str) -> Any:
        if username_fn is None:
            return None
        try:
            return username_fn(acc, uname)
        except TypeError:
            return username_fn(uname)

    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(ctx.pool.resolve_peer)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if resolve_fn is not None and (has_varkw or "alias_lookup" in params):
            kwargs["alias_lookup"] = _alias_lookup
        if callable(username_fn) and (has_varkw or "username_lookup" in params):
            kwargs["username_lookup"] = _username_lookup
    except (TypeError, ValueError):
        if resolve_fn is not None:
            kwargs["alias_lookup"] = _alias_lookup

    try:
        return await ctx.pool.resolve_peer(client, account, chat, **kwargs)
    except TypeError:
        return await ctx.pool.resolve_peer(client, account, chat)


def unwrap_error(
    exc: Exception,
    *,
    account: str | None = None,
    category: str = "default",
    floodgate: Any = None,
) -> GramgrepError:
    """Convert any exception (including Telethon RPC/FloodWait errors) into GramgrepError."""
    if isinstance(exc, GramgrepError):
        return exc
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return GramgrepError("TIMEOUT", "Tool execution timed out.")
    try:
        from gramgrep.clients import unwrap_telethon_error

        return unwrap_telethon_error(
            exc,
            account=account or "",
            category=category,
            floodgate=floodgate,
        )
    except ImportError:
        pass
    except Exception:
        pass

    if isinstance(exc, tl_errors.FloodWaitError):
        seconds = float(getattr(exc, "seconds", 1))
        if floodgate is not None and account is not None and hasattr(floodgate, "record_flood_wait"):
            floodgate.record_flood_wait(account, category, seconds)
        return GramgrepError(
            "FLOOD_WAIT",
            f"Telegram rate-limited this request for {int(seconds)}s.",
            retry_after_sec=seconds,
        )
    if isinstance(exc, tl_errors.RPCError):
        return GramgrepError(type(exc).__name__.upper(), str(exc))
    return GramgrepError(type(exc).__name__, str(exc))


def safe_mirror_call(mirror: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    """Best-effort MirrorStore call so mirror schema differences never break live reads."""
    if mirror is None:
        return None
    fn = getattr(mirror, method, None)
    if fn is None:
        return None
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        logger.debug("Mirror call %s failed: %s", method, exc)
        return None
