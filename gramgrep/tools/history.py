"""MTProto history modes that cannot be represented by iter_messages(chat)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from telethon.tl import functions, types

from gramgrep.models import CallTimer, GramgrepError, ok_response
from gramgrep.tools.chat_tools import _resolve_input_peer, _sync_chats_to_mirror
from gramgrep.tools.context import AppContext
from gramgrep.tools.message_details import add_details
from gramgrep.tools.message_transcripts import TranscriptBudget, attach_transcripts
from gramgrep.tools.serializers import (
    acquire_client,
    entity_id,
    entity_username,
    message_to_mirror_row,
    parse_reactions,
    resolve_chat_peer,
    response_entities,
    safe_mirror_call,
    serialize_chat,
    serialize_message,
    unwrap_error,
)


async def discussion(
    ctx: AppContext,
    client: Any,
    label: str,
    channel: Any,
    post_id: int,
) -> tuple[Any, int]:
    """Resolve the auto-forwarded root. Its ID is local to the discussion group."""
    if post_id <= 0 or not getattr(channel, "broadcast", False):
        raise GramgrepError(
            "INVALID_ARGUMENT", "comments_of needs a broadcast channel and a positive post ID."
        )
    await ctx.floodgate.acquire(label, "history", peer_key=str(entity_id(channel)))
    res = await client(
        functions.messages.GetDiscussionMessageRequest(
            peer=await _resolve_input_peer(client, channel), msg_id=post_id
        )
    )
    entities = response_entities(res)
    for root in reversed(res.messages):
        cid = entity_id(root.peer_id)
        group = entities.get(cid) if cid is not None else None
        if group is not None and cid != entity_id(channel) and getattr(group, "megagroup", False):
            ctx.policy.check_access(chat_id=cid, username=entity_username(group))
            return group, int(root.id)
    raise GramgrepError("NO_DISCUSSION", "No linked discussion thread was returned for this post.")


async def special_history(
    ctx: AppContext,
    *,
    timer: CallTimer,
    account: str | None,
    chat: int | str | None,
    calls: bool,
    comments_of: int | None,
    saved_peer: int | str | None,
    saved_tag: str | None,
    limit: int,
    before_id: int | None,
    after_id: int | None,
    from_dt: datetime | None,
    to_dt: datetime | None,
    includes: set[str],
    sync_to_db: bool,
) -> str:
    label, client, rt = await acquire_client(ctx, account)
    entity = await resolve_chat_peer(ctx, client, label, chat) if chat is not None else None
    if entity is not None:
        ctx.policy.check_access(chat_id=entity_id(entity), username=entity_username(entity))

    data: dict[str, Any] = {}
    saved_source = None
    thread_id = None
    tag = None
    if comments_of is not None:
        data.update(channel_id=entity_id(entity), comments_of=comments_of)
        entity, thread_id = await discussion(ctx, client, label, entity, comments_of)
        data["thread_id"] = thread_id
    elif not calls:
        if not (
            getattr(entity, "is_self", False)
            or (entity_id(entity) is not None and entity_id(entity) == getattr(rt, "user_id", None))
        ):
            raise GramgrepError(
                "INVALID_ARGUMENT", "saved_peer and saved_tag require Saved Messages (chat='me')."
            )
        if saved_peer is not None:
            source = await resolve_chat_peer(ctx, client, label, saved_peer)
            ctx.policy.check_access(chat_id=entity_id(source), username=entity_username(source))
            saved_source = await _resolve_input_peer(client, source)
            data["saved_peer_id"] = entity_id(source)
        if saved_tag is not None:
            tags, _, _ = parse_reactions(saved_tag)
            if len(tags) != 1:
                raise GramgrepError("INVALID_ARGUMENT", "Provide a single saved reaction tag.")
            tag = tags[0]

    cid = entity_id(entity)
    peer = types.InputPeerEmpty() if calls else await _resolve_input_peer(client, entity)
    category = "search" if calls or tag is not None else "history"
    offset = before_id or 0
    entities = {cid: entity} if cid is not None else {}
    selected: list[dict[str, Any]] = []
    originals: list[Any] = []
    scanned = 0
    more = False
    last_id = None
    rl = None
    # A peer-filtered call query may scan several pages of account-wide results.
    for _ in range(5):
        page_size = min(100, max(1, limit - len(selected) + 1))
        if calls and (cid is not None or ctx.policy.enabled):
            page_size = 100
        opts: dict[str, Any] = dict(
            offset_id=offset,
            add_offset=0,
            limit=page_size,
            max_id=before_id or 0,
            min_id=after_id or 0,
            hash=0,
        )
        if calls or tag is not None:
            req = functions.messages.SearchRequest(
                peer=peer,
                q="",
                min_date=from_dt,
                max_date=to_dt + timedelta(seconds=1) if to_dt else None,
                filter=types.InputMessagesFilterPhoneCalls() if calls else types.InputMessagesFilterEmpty(),
                saved_peer_id=saved_source,
                saved_reaction=[tag] if tag else None,
                **opts,
            )
        elif thread_id is not None:
            req = functions.messages.GetRepliesRequest(peer=peer, msg_id=thread_id, offset_date=to_dt, **opts)
        else:
            assert saved_source is not None
            req = functions.messages.GetSavedHistoryRequest(peer=saved_source, offset_date=to_dt, **opts)
        rl = await ctx.floodgate.acquire(label, category, peer_key=str(cid) if cid else None)
        try:
            res = await client(req)
        except Exception as exc:
            raise unwrap_error(exc, account=label, category=category, floodgate=ctx.floodgate) from exc
        if isinstance(res, types.messages.MessagesNotModified):
            if res.count > scanned:
                raise GramgrepError("DIALOG_STATE_UNAVAILABLE", "Telegram omitted a nonempty message page.")
            more = False
            break
        entities.update(response_entities(res))
        batch = res.messages
        more = False
        for message in batch:
            scanned += 1
            if isinstance(message, types.MessageEmpty):
                continue
            mid = int(message.id)
            if (offset and mid >= offset) or mid <= (after_id or 0):
                continue
            actual = entity_id(getattr(message, "peer_id", None) or getattr(message, "chat_id", None))
            if actual is None or (cid is not None and actual != cid):
                continue
            if calls and not isinstance(getattr(message, "action", None), types.MessageActionPhoneCall):
                continue
            actual_entity = entities.get(actual)
            uname = entity_username(actual_entity)
            if not ctx.policy.is_chat_allowed(
                chat_id=actual, username=uname
            ) or ctx.policy.allowed_topics_for(actual, uname):
                continue
            if (from_dt and message.date < from_dt) or (to_dt and message.date > to_dt):
                continue
            if len(selected) >= limit:
                more = True
                break
            item = serialize_message(
                message,
                chat_id=actual,
                chat_username=uname,
                is_forum=bool(getattr(actual_entity, "forum", False)),
                sender_map=entities,
                include_reactions=sync_to_db or "reactions" in includes,
                include_buttons="buttons" in includes,
            )
            selected.append(item)
            originals.append(message)
            last_id = mid
        if more or not batch:
            break
        next_id = int(batch[-1].id)
        if next_id <= 0 or (offset and next_id >= offset):
            break
        offset = next_id
        total = getattr(res, "count", None)
        more = len(batch) >= page_size or (isinstance(total, int) and scanned < total)
        if not more or (total is not None and scanned >= total):
            more = False
            break
        if len(selected) >= limit:
            break

    meta: dict[str, Any] = {"order": "desc"}
    if not calls:
        await attach_transcripts(
            ctx,
            label,
            client,
            entity,
            selected,
            originals,
            TranscriptBudget(timer),
            premium=getattr(rt, "is_premium", False),
            sync_to_db=sync_to_db,
            include_source="transcript_source" in includes,
        )
        await add_details(ctx, label, client, entity, selected, entities, includes, meta)
    if sync_to_db and selected:
        seen = {m["chat_id"] for m in selected}
        await _sync_chats_to_mirror(
            ctx.mirror, label, [serialize_chat(entities[pid]) for pid in seen if pid in entities]
        )
        await asyncio.to_thread(
            safe_mirror_call,
            ctx.mirror,
            "upsert_messages",
            label,
            [message_to_mirror_row(label, m) for m in selected],
        )
    if "reactions" not in includes:
        for item in selected:
            item.pop("reactions", None)
            item.pop("recent_reactions", None)
    if more:
        meta["next_before_id"] = last_id or (offset if not ctx.policy.enabled else None)
    data.update(chat_id=cid, messages=selected)
    return ok_response(
        data,
        timer=timer,
        account=label,
        returned=len(selected),
        scanned=scanned,
        truncated=more,
        rate_limit=rl,
        extra_meta=meta,
    )
