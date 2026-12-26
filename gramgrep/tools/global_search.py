"""Paged messages.searchGlobal, merged across accounts without dropping overflow hits."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from telethon import utils
from telethon.tl import functions, types

from gramgrep.models import CallTimer, GramgrepError, ok_response
from gramgrep.tools.chat_tools import (
    _fetch_folders,
    _fetch_peer_dialogs,
    _get_notify_defaults,
    _get_ready_runtimes,
    _is_all_accounts,
    _matches_chat_type,
    _msg_in_topics,
)
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import (
    acquire_client,
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    folder_matches_chat,
    message_peer_id,
    response_entities,
    serialize_chat,
    serialize_message,
    unwrap_error,
)


@dataclass(frozen=True)
class SearchFilters:
    query: str
    chat_type: str | None
    exclude_channels: bool
    unmuted_only: bool
    folder: str | int | None
    start: datetime | None
    end: datetime | None


@dataclass(frozen=True)
class Offset:
    rate: int = 0
    peer: Any = field(default_factory=types.InputPeerEmpty)
    mid: int = 0
    seen: int = field(default=0, compare=False)
    # next_rate is valid only at the end of the Telegram page. To resume within
    # a ranked page, replay it and skip through the last emitted (peer, id).
    after: tuple[int, int, int] | None = None


@dataclass
class Page:
    hits: list[tuple[dict[str, Any], Offset]] = field(default_factory=list)
    scanned: int = 0
    resume: Offset | None = None
    budget: Any = None


def _input_peer(obj: Any) -> Any:
    if obj is None:
        return types.InputPeerEmpty()
    return utils.get_input_peer(obj, check_hash=False)


async def _eligible_dialogs(
    ctx: AppContext,
    client: Any,
    label: str,
    candidates: dict[int, Any],
    defaults: Any,
    unmuted: bool,
    folder: dict[str, Any] | None,
) -> set[int]:
    if not candidates or (not unmuted and folder is None):
        return set(candidates)
    await ctx.floodgate.acquire(label, "peer_dialogs")
    peers = [_input_peer(obj) for obj in candidates.values() if obj is not None]
    res = await _fetch_peer_dialogs(client, peers, account=label, floodgate=ctx.floodgate)
    if res is None:
        raise GramgrepError("DIALOG_STATE_UNAVAILABLE", "Cannot check dialog mute or folder state.")
    accepted = set()
    for dialog in res.dialogs:
        cid = entity_id(dialog.peer)
        if cid is None or cid not in candidates:
            continue
        chat = candidates[cid]
        card = serialize_chat(chat, dialog_override=dialog, notify_defaults=defaults)
        if unmuted and card["is_muted"] is not False:
            continue
        if folder and not folder_matches_chat(folder, card, is_contact=getattr(chat, "contact", None)):
            continue
        accepted.add(cid)
    return accepted


async def _account_page(
    ctx: AppContext,
    label: str,
    client: Any,
    runtime: Any,
    filters: SearchFilters,
    offset: Offset,
    limit: int,
) -> Page:
    page = Page()
    folder = None
    defaults = None
    if filters.folder is not None or filters.unmuted_only:
        defaults = await _get_notify_defaults(ctx, label)
    if filters.folder is not None:
        await ctx.floodgate.acquire(label, "peer_dialogs")
        folders, _ = await _fetch_folders(client, self_user_id=getattr(runtime, "user_id", None))
        key = str(filters.folder).strip().lower()
        folder = next((f for f in folders if str(f["id"]) == key or f["title"].lower() == key), None)
        if folder is None:
            raise GramgrepError("FOLDER_NOT_FOUND", "No such folder on this account.")
    filtered = (
        ctx.policy.enabled or filters.chat_type or filters.exclude_channels or folder or filters.unmuted_only
    )
    default_size = min(100, max(30, limit * 3) if filtered else limit + 1)
    for _ in range(3):
        size = offset.after[2] if offset.after else default_size
        page.budget = await ctx.floodgate.acquire(label, "search")
        res = await client(
            functions.messages.SearchGlobalRequest(
                q=filters.query,
                filter=types.InputMessagesFilterEmpty(),
                min_date=filters.start,
                max_date=filters.end.replace(microsecond=0) + timedelta(seconds=1) if filters.end else None,
                offset_rate=offset.rate,
                offset_peer=offset.peer,
                offset_id=offset.mid,
                limit=size,
            )
        )
        entities = response_entities(res)
        raw = list(res.messages)
        page.scanned += len(raw)
        start = 0
        if offset.after:
            anchor_cid, anchor_mid, _ = offset.after
            for index, row in enumerate(raw):
                if row.id == anchor_mid and message_peer_id(row) == anchor_cid:
                    start = index + 1
                    break
            else:
                raise GramgrepError("INVALID_CURSOR", "Search results changed. Restart without cursor.")
        if not raw:
            page.resume = None
            break
        candidates = {}
        matches = []
        tail = offset
        next_rate = getattr(res, "next_rate", None)
        for i, msg in enumerate(raw):
            if isinstance(msg, types.MessageEmpty):
                continue
            cid = message_peer_id(msg)
            if cid is None:
                continue
            obj = entities.get(cid) or getattr(msg, "chat", None)
            date = msg.date
            rate = next_rate if i == len(raw) - 1 and next_rate is not None else int(date.timestamp())
            tail = Offset(rate, _input_peer(obj), int(msg.id), offset.seen + i + 1)
            if i < start:
                continue
            if (filters.start and date < filters.start) or (filters.end and date > filters.end):
                continue
            uname = entity_username(obj)
            if not ctx.policy.is_chat_allowed(cid, uname):
                continue
            scoped = ctx.policy.allowed_topics_for(cid, uname)
            if scoped and not _msg_in_topics(msg, scoped, is_forum=bool(getattr(obj, "forum", False))):
                continue
            kind = chat_type_of(obj)
            if filters.chat_type and not _matches_chat_type(kind, filters.chat_type):
                continue
            if filters.exclude_channels and kind == "channel":
                continue
            if (
                getattr(obj, "left", False)
                or getattr(obj, "deactivated", False)
                or getattr(obj, "migrated_to", None)
            ):
                continue
            candidates[cid] = obj
            position = (
                replace(offset, after=(cid, msg.id, size))
                if next_rate is not None and i != len(raw) - 1
                else tail
            )
            matches.append((msg, cid, position))
        allowed = await _eligible_dialogs(
            ctx, client, label, candidates, defaults, filters.unmuted_only, folder
        )
        for msg, cid, position in matches:
            if cid not in allowed:
                continue
            obj = candidates[cid]
            uname = entity_username(obj)
            item = serialize_message(
                msg,
                chat_id=cid,
                chat_username=uname,
                is_forum=bool(getattr(obj, "forum", False)),
                sender_map=entities,
            )
            item.update(chat_title=entity_title(obj), chat_type=chat_type_of(obj))
            if uname:
                item["chat_username"] = uname
            page.hits.append((item, position))
        count = getattr(res, "count", None)
        more = (
            next_rate is not None
            or (count is not None and count > offset.seen + len(raw))
            or (count is None and len(raw) == size)
        )
        page.resume = tail if more and tail != offset else None
        if len(page.hits) >= limit or not page.resume:
            break
        offset = tail
    return page


async def my_chats(
    ctx: AppContext,
    timer: CallTimer,
    account: str | None,
    filters: SearchFilters,
    limit: int,
    cursor: str | None,
) -> str:
    multi = _is_all_accounts(account)
    runtimes = await _get_ready_runtimes(ctx) if multi else [await acquire_client(ctx, account)]
    owner = "all" if multi else runtimes[0][0]
    scope = ("my_chats", owner, filters)
    offsets: dict[str, Offset] = (
        ctx.cursors.load(scope, cursor) if cursor else {label: Offset() for label, _, _ in runtimes}
    )
    active = [rt for rt in runtimes if rt[0] in offsets]
    if not active:
        raise GramgrepError("ACCOUNT_UNAVAILABLE", "No remaining account is ready.")
    outcomes = await asyncio.gather(
        *(
            _account_page(ctx, label, client, rt, filters, offsets[label], limit)
            for label, client, rt in active
        ),
        return_exceptions=True,
    )
    pages = {}
    unavailable = offsets.keys() - {label for label, _, _ in active}
    errors = {label: "ACCOUNT_UNAVAILABLE" for label in unavailable}
    remaining = {label: offsets[label] for label in unavailable}
    retries = {}
    first_error = None
    hits = []
    for (label, _, _), result in zip(active, outcomes, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            error = unwrap_error(result, account=label, category="search", floodgate=ctx.floodgate)
            first_error = first_error or error
            errors[label] = error.code
            if error.retry_after_sec is not None:
                retries[label] = error.retry_after_sec
            if (
                error.retry_after_sec is not None
                or error.code
                in {
                    "ACCOUNT_UNAVAILABLE",
                    "TIMEOUT",
                    "DIALOG_STATE_UNAVAILABLE",
                    "RATE_LIMITED",
                    "FLOOD_WAIT",
                }
                or isinstance(result, OSError)
                or (error.detail.get("rpc_code") or 0) >= 500
            ):
                remaining[label] = offsets[label]
            continue
        pages[label] = result
        for item, position in result.hits:
            if multi:
                item["account"] = label
            hits.append((label, item, position))
    if not pages and first_error:
        raise first_error
    if multi:
        hits.sort(key=lambda hit: (hit[1].get("date") or "", hit[1]["id"]), reverse=True)
    selected = hits[:limit]
    # A merged page may consume only a prefix of each account's page.
    for label, page in pages.items():
        consumed = [pos for acc, _, pos in selected if acc == label]
        if len(consumed) < len(page.hits):
            remaining[label] = consumed[-1] if consumed else offsets[label]
        elif page.resume:
            remaining[label] = page.resume
    return ok_response(
        {"scope": "my_chats", "results": [item for _, item, _ in selected]},
        timer=timer,
        account=owner,
        returned=len(selected),
        scanned=sum(p.scanned for p in pages.values()),
        truncated=bool(remaining or errors),
        next_cursor=ctx.cursors.save(scope, remaining) if remaining else None,
        extra_meta={"account_errors": errors or None, "account_retry_after_sec": retries or None},
        rate_limit=None if multi else pages[owner].budget,
    )
