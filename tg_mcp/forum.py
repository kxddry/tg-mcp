"""Fetch forum topic snapshots, including servers returning short intermediate pages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from telethon.tl import functions, types

from tg_mcp.tools.serializers import entity_id, response_entities, serialize_message, serialize_topic


@dataclass
class ForumSnapshot:
    topics: list[dict[str, Any]] = field(default_factory=list)
    latest: list[dict[str, Any]] = field(default_factory=list)
    complete: bool = False
    scanned: int = 0


async def load_forum(
    client: Any,
    peer: Any,
    *,
    account: str,
    chat_id: int,
    acquire: Any,
    defaults: Any,
    settings: Any,
    allowed: set[int] | None,
    background: bool = False,
    limit: int = 1000,
) -> ForumSnapshot:
    result = ForumSnapshot()
    seen = set()
    offset_topic = offset_id = 0
    offset_date = None
    while len(seen) < 1000 and len(result.topics) < limit:
        await acquire(account, "sync_topics" if background else "topics", peer_key=str(chat_id))
        size = min(100, limit - len(result.topics), 1000 - len(seen))
        res = await client(
            functions.messages.GetForumTopicsRequest(
                peer=peer, offset_date=offset_date, offset_id=offset_id, offset_topic=offset_topic, limit=size
            )
        )
        if res is None:
            break
        messages = {m.id: m for m in getattr(res, "messages", ()) or ()}
        entities = response_entities(res)
        batch = getattr(res, "topics", res) or ()
        count = getattr(res, "count", None)
        start = len(seen)
        last = None
        for topic in batch:
            if topic.id in seen:
                continue
            seen.add(topic.id)
            result.scanned += 1
            if isinstance(topic, types.ForumTopicDeleted):
                continue
            last = topic
            if allowed is not None and topic.id not in allowed:
                continue
            item = serialize_topic(
                topic,
                messages_map=messages,
                users_map=entities,
                dialog_notify_settings=settings,
                notify_defaults=defaults,
            )
            result.topics.append(item)
            msg = messages.get(item.get("top_message"))
            if background and msg is not None and entity_id(getattr(msg, "peer_id", None)) == chat_id:
                serialized = serialize_message(
                    msg, chat_id=chat_id, is_forum=True, sender_map=entities, include_reactions=True
                )
                if serialized["topic_id"] == topic.id:
                    result.latest.append(serialized)
        if (isinstance(count, int) and len(seen) >= count) or (count is None and len(batch) < size):
            result.complete = True
            break
        if start == len(seen) or last is None:
            break
        offset_topic = last.id
        offset_id = getattr(last, "top_message", None) or 0
        offset_date = getattr(last, "date", None)
        if not getattr(res, "order_by_create_date", False):
            offset_date = getattr(messages.get(offset_id), "date", None) or offset_date
    return result
