"""Search and people/profile inspection tool implementations: search and people."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from telethon import errors as tl_errors
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, TgMcpError, ok_response
from tg_mcp.tools.chat_tools import (
    _get_ready_runtimes,
    _is_all_accounts,
    _msg_in_topics,
    _rethrow_if_rate_limit,
)
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.serializers import (
    acquire_client,
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    mark_channel_id,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_chat,
    serialize_message,
    serialize_profile_photo,
    serialize_story,
    serialize_user,
    unwrap_error,
    utc_iso,
)


def _decode_search_cursor(cursor: str) -> dict[str, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return {
            "rate": int(payload.get("rate", 0)),
            "peer_id": int(payload.get("peer_id", 0)),
            "access_hash": int(payload.get("access_hash", 0)),
            "msg_id": int(payload.get("msg_id", 0)),
        }
    except Exception as exc:
        raise TgMcpError("INVALID_CURSOR", "Malformed search pagination cursor.") from exc


def _encode_search_cursor(*, rate: int, peer_id: int, access_hash: int, msg_id: int) -> str:
    raw = json.dumps(
        {"rate": rate, "peer_id": peer_id, "access_hash": access_hash, "msg_id": msg_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


async def _search_my_chats_for_account(
    ctx: AppContext,
    *,
    label: str,
    client: Any,
    query: str,
    limit: int,
) -> tuple[list[dict[str, Any]], int, bool, Any]:
    rl = await ctx.floodgate.acquire(label, "search")
    results: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    scan_cap = limit * 4 if ctx.policy.enabled else limit + 1
    try:
        async for m in client.iter_messages(None, search=query, limit=scan_cap):
            scanned += 1
            chat_obj = getattr(m, "chat", None)
            cid = (
                entity_id(chat_obj)
                if chat_obj is not None
                else entity_id(getattr(m, "chat_id", None) or getattr(m, "peer_id", None))
            )
            uname = entity_username(chat_obj)
            is_forum = bool(getattr(chat_obj, "forum", False)) if chat_obj is not None else False
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                continue
            scoped = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
            if scoped is not None and not _msg_in_topics(m, scoped, is_forum=is_forum):
                continue
            item = serialize_message(m, chat_id=cid, chat_username=uname, is_forum=is_forum)
            if chat_obj is not None:
                item["chat_title"] = entity_title(chat_obj)
                item["chat_type"] = chat_type_of(chat_obj)
            if uname:
                item["chat_username"] = uname
            if len(results) < limit:
                results.append(item)
            else:
                truncated = True
                break
        if not truncated and scanned >= scan_cap:
            truncated = True
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="search", floodgate=ctx.floodgate) from exc
    return results, scanned, truncated, rl


async def tg_search_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    query: str,
    scope: str = "my_chats",
    account: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
    check_only: bool = False,
) -> str:
    if not query or not query.strip():
        raise TgMcpError("INVALID_ARGUMENT", "Search query must not be empty.")
    scope_norm = (scope or "my_chats").strip().lower()
    if scope_norm not in {"my_chats", "public_chats", "public_posts"}:
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Unsupported scope '{scope}'. Use my_chats, public_chats, or public_posts.",
        )

    limit = max(1, min(int(limit), 100))

    if _is_all_accounts(account):
        if scope_norm != "my_chats":
            raise TgMcpError(
                "INVALID_ARGUMENT",
                f"account='all' is only supported for scope='my_chats', not '{scope_norm}'.",
            )
        runtimes = await _get_ready_runtimes(ctx)
        outcomes = await asyncio.gather(
            *(
                _search_my_chats_for_account(ctx, label=lbl, client=cl, query=query, limit=limit)
                for lbl, cl, _ in runtimes
            ),
            return_exceptions=True,
        )
        all_results: list[dict[str, Any]] = []
        total_scanned = 0
        any_truncated = False
        account_errors: dict[str, str] = {}
        first_error: Exception | None = None
        succeeded = 0
        for (acc_label, _, _), outcome in zip(runtimes, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                if first_error is None:
                    first_error = outcome
                account_errors[acc_label] = (
                    outcome.code if isinstance(outcome, TgMcpError) else type(outcome).__name__
                )
                continue
            succeeded += 1
            part_results, part_scanned, part_trunc, _ = outcome
            total_scanned += part_scanned
            if part_trunc:
                any_truncated = True
            for hit in part_results:
                tagged = dict(hit)
                tagged["account"] = acc_label
                all_results.append(tagged)

        if succeeded == 0 and first_error is not None:
            raise first_error

        all_results.sort(
            key=lambda r: (str(r.get("date") or ""), int(r.get("id") or 0)),
            reverse=True,
        )
        if len(all_results) > limit:
            any_truncated = True
            all_results = all_results[:limit]

        extra_meta = {"account_errors": account_errors} if account_errors else None
        return ok_response(
            {"scope": "my_chats", "results": all_results},
            timer=timer,
            account="all",
            returned=len(all_results),
            scanned=total_scanned,
            truncated=any_truncated,
            extra_meta=extra_meta,
        )

    label, client, _ = await acquire_client(ctx, account)

    if scope_norm == "my_chats":
        results, scanned, truncated, rl = await _search_my_chats_for_account(
            ctx, label=label, client=client, query=query, limit=limit
        )
        return ok_response(
            {"scope": "my_chats", "results": results},
            timer=timer,
            account=label,
            returned=len(results),
            scanned=scanned,
            truncated=truncated,
            rate_limit=rl,
        )

    if scope_norm == "public_chats":
        rl = await ctx.floodgate.acquire(label, "search")
        req_limit = min(max(limit + 1, limit * 2 if ctx.policy.enabled else limit + 1), 100)
        try:
            res = await client(functions.contacts.SearchRequest(q=query, limit=req_limit))
        except Exception as exc:
            raise unwrap_error(exc, account=label, category="search", floodgate=ctx.floodgate) from exc

        chats_list = list(getattr(res, "chats", None) or [])
        users_list = list(getattr(res, "users", None) or [])
        entity_map: dict[int, tuple[str, Any]] = {}
        for ch in chats_list:
            eid = entity_id(ch)
            if eid is not None:
                entity_map[eid] = ("chat", ch)
        for u in users_list:
            eid = entity_id(u)
            if eid is not None:
                entity_map[eid] = ("user", u)

        global_peers = getattr(res, "results", None)
        my_peers = getattr(res, "my_results", None)
        candidates: list[tuple[str, Any]] = []
        seen_ids: set[int] = set()

        if global_peers is not None or my_peers is not None:
            # Prefer global res.results first; exclude private contacts from res.my_results.
            for p in global_peers or []:
                pid = entity_id(p)
                if pid is None or pid in seen_ids:
                    continue
                entry = entity_map.get(pid)
                if entry is not None:
                    seen_ids.add(pid)
                    candidates.append(entry)
            for p in my_peers or []:
                pid = entity_id(p)
                if pid is None or pid in seen_ids:
                    continue
                entry = entity_map.get(pid)
                if entry is None:
                    continue
                kind_tag, obj = entry
                if kind_tag == "chat" and isinstance(obj, types.Channel) and entity_username(obj):
                    seen_ids.add(pid)
                    candidates.append(entry)
        else:
            for ch in chats_list:
                eid = entity_id(ch)
                if eid is not None and eid not in seen_ids:
                    seen_ids.add(eid)
                    candidates.append(("chat", ch))
            for u in users_list:
                eid = entity_id(u)
                if eid is not None and eid not in seen_ids:
                    seen_ids.add(eid)
                    candidates.append(("user", u))

        items: list[dict[str, Any]] = []
        scanned = 0
        truncated = False
        for kind_tag, obj in candidates:
            scanned += 1
            cid = entity_id(obj)
            uname = entity_username(obj)
            if ctx.policy.enabled and not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                continue
            if kind_tag == "chat":
                serialized_item = serialize_chat(obj)
                serialized_item.setdefault("name", serialized_item.get("title", ""))
            else:
                serialized_item = serialize_user(obj)
                serialized_item.setdefault("title", serialized_item.get("name", ""))
            is_bot_val = bool(serialized_item.get("is_bot", serialized_item.get("bot", False)))
            serialized_item["bot"] = is_bot_val
            serialized_item["is_bot"] = is_bot_val
            if len(items) < limit:
                items.append(serialized_item)
            else:
                truncated = True
                break

        raw_total = len(global_peers) if global_peers is not None else len(candidates)
        if not truncated and raw_total >= req_limit and (len(items) >= limit or ctx.policy.enabled):
            truncated = True

        return ok_response(
            {"scope": "public_chats", "results": items},
            timer=timer,
            account=label,
            returned=len(items),
            scanned=scanned,
            truncated=truncated,
            rate_limit=rl,
        )

    # scope == "public_posts" (Telegram Premium global public post search; never spends Stars)
    rl = await ctx.floodgate.acquire(label, "public_search")
    quota: dict[str, Any] | None = None
    try:
        flood = await client(functions.channels.CheckSearchPostsFloodRequest(query=query))
        quota = {
            "total_daily": int(getattr(flood, "total_daily", 0)),
            "remains": int(getattr(flood, "remains", 0)),
            "stars_amount": int(getattr(flood, "stars_amount", 0)),
            "query_is_free": bool(getattr(flood, "query_is_free", False)),
            "wait_till": utc_iso(getattr(flood, "wait_till", None)),
        }
    except tl_errors.PremiumAccountRequiredError:
        return ok_response(
            {"scope": "public_posts", "results": [], "quota": quota, "reason": "telegram_premium_required"},
            timer=timer,
            account=label,
            returned=0,
            rate_limit=rl,
        )
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="public_search", floodgate=ctx.floodgate) from exc

    if check_only:
        return ok_response(
            {"scope": "public_posts", "results": [], "quota": quota},
            timer=timer,
            account=label,
            returned=0,
            rate_limit=rl,
        )

    # Hard Stars guardrail: never spend paid Telegram Stars.
    if not quota["query_is_free"] and not quota["remains"]:
        return ok_response(
            {"scope": "public_posts", "results": [], "quota": quota, "reason": "no_free_search_slots"},
            timer=timer,
            account=label,
            returned=0,
            rate_limit=rl,
        )

    offset_rate = 0
    offset_id = 0
    offset_peer: Any = types.InputPeerEmpty()
    if cursor:
        cur = _decode_search_cursor(cursor)
        offset_rate = cur["rate"]
        offset_id = cur["msg_id"]
        if cur["peer_id"]:
            offset_peer = types.InputPeerChannel(channel_id=cur["peer_id"], access_hash=cur["access_hash"])

    try:
        res = await client(
            functions.channels.SearchPostsRequest(
                offset_rate=offset_rate,
                offset_peer=offset_peer,
                offset_id=offset_id,
                limit=limit,
                query=query,
            )
        )
    except tl_errors.PremiumAccountRequiredError:
        return ok_response(
            {"scope": "public_posts", "results": [], "quota": quota, "reason": "telegram_premium_required"},
            timer=timer,
            account=label,
            returned=0,
            rate_limit=rl,
        )
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="public_search", floodgate=ctx.floodgate) from exc

    chats_by_raw_id = {
        int(c.id): c for c in (getattr(res, "chats", None) or []) if getattr(c, "id", None) is not None
    }
    users_by_id = {
        int(u.id): u for u in (getattr(res, "users", None) or []) if getattr(u, "id", None) is not None
    }
    sender_map: dict[int, Any] = {}
    for obj in list(getattr(res, "users", None) or []) + list(getattr(res, "chats", None) or []):
        oid = entity_id(obj)
        if oid is not None:
            sender_map[oid] = obj

    raw_msgs = list(getattr(res, "messages", None) or [])
    results = []
    for m in raw_msgs:
        peer = getattr(m, "peer_id", None)
        raw_chan_id = getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
        chat_obj = chats_by_raw_id.get(int(raw_chan_id)) if raw_chan_id is not None else None
        cid = entity_id(chat_obj) if chat_obj is not None else entity_id(peer)
        uname = entity_username(chat_obj)
        is_forum = bool(getattr(chat_obj, "forum", False)) if chat_obj is not None else False
        if ctx.policy.enabled:
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                continue
            scoped = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
            if scoped is not None and not _msg_in_topics(m, scoped, is_forum=is_forum):
                continue
        from_peer = getattr(m, "from_id", None)
        from_eid = entity_id(from_peer)
        sender_obj = sender_map.get(from_eid) if from_eid is not None else None
        if sender_obj is None and from_peer is not None:
            from_uid = getattr(from_peer, "user_id", None)
            from_cid = getattr(from_peer, "channel_id", None) or getattr(from_peer, "chat_id", None)
            if from_uid is not None:
                sender_obj = users_by_id.get(int(from_uid))
            elif from_cid is not None:
                sender_obj = chats_by_raw_id.get(int(from_cid))
        item = serialize_message(
            m,
            chat_id=cid,
            chat_username=uname,
            is_forum=is_forum,
            sender=sender_obj,
            sender_map=sender_map or None,
        )
        if chat_obj is not None:
            item["chat_title"] = entity_title(chat_obj)
        results.append(item)

    next_cursor: str | None = None
    next_rate = getattr(res, "next_rate", None)
    if next_rate and raw_msgs:
        last_msg = raw_msgs[-1]
        last_peer = getattr(last_msg, "peer_id", None)
        last_raw_id = getattr(last_peer, "channel_id", None)
        if last_raw_id is not None:
            last_ch = chats_by_raw_id.get(int(last_raw_id))
            next_cursor = _encode_search_cursor(
                rate=int(next_rate),
                peer_id=int(last_raw_id),
                access_hash=int(getattr(last_ch, "access_hash", 0) or 0),
                msg_id=int(last_msg.id),
            )

    return ok_response(
        {"scope": "public_posts", "results": results, "quota": quota},
        timer=timer,
        account=label,
        returned=len(results),
        scanned=len(raw_msgs),
        truncated=bool(next_cursor),
        next_cursor=next_cursor,
        rate_limit=rl,
    )


async def tg_people_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    action: str = "resolve",
    query: str | None = None,
    account: str | None = None,
    story_scope: str = "active",
    cursor: str | None = None,
    limit: int = 50,
) -> str:
    act = (action or "resolve").strip().lower()
    limit = max(1, min(int(limit), 1000 if act == "contacts" else 200))

    offset = 0
    if cursor:
        if act != "contacts" or not cursor.isascii() or not cursor.isdigit() or len(cursor) > 10:
            raise TgMcpError("INVALID_CURSOR", "Use the contacts cursor returned in meta.next_cursor.")
        offset = int(cursor)

    if act == "aliases":
        if _is_all_accounts(account):
            meta_account = "all"
            raw_aliases = await asyncio.to_thread(safe_mirror_call, ctx.mirror, "list_aliases", None) or []
        else:
            resolver = getattr(ctx.pool, "resolve_account_label", None)
            meta_account = (
                resolver(account) if callable(resolver) else (account or ctx.config.default_account)
            )
            raw_aliases = (
                await asyncio.to_thread(safe_mirror_call, ctx.mirror, "list_aliases", meta_account) or []
            )
        scanned = len(raw_aliases)
        if ctx.policy.enabled:
            raw_aliases = [
                a
                for a in raw_aliases
                if ctx.policy.is_chat_allowed(
                    chat_id=a.get("user_id") if a.get("user_id") is not None else a.get("chat_id"),
                    username=a.get("username"),
                )
            ]
        if query:
            q = query.strip().lower()
            raw_aliases = [a for a in raw_aliases if q in json.dumps(a, ensure_ascii=False).lower()]
        truncated = len(raw_aliases) > limit
        items = raw_aliases[:limit]
        return ok_response(
            {"aliases": items},
            timer=timer,
            account=meta_account,
            returned=len(items),
            scanned=scanned,
            truncated=truncated,
        )

    if act not in {"resolve", "profile", "contacts", "common_chats", "photos", "stories"}:
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Unsupported action '{action}'. Use resolve, profile, contacts, aliases, common_chats, photos, or stories.",
        )

    if _is_all_accounts(account):
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"account='all' is only supported for action='aliases', not '{act}'.",
        )

    label, client, _ = await acquire_client(ctx, account)

    try:
        if act == "resolve":
            if not query or not str(query).strip():
                raise TgMcpError("INVALID_ARGUMENT", "query is required for action='resolve'.")
            # Do not manually charge FloodGate "resolve" here; resolve_chat_peer charges on cache misses only.
            entity = await resolve_chat_peer(ctx, client, label, query)
            cid = entity_id(entity)
            uname = entity_username(entity)
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                ctx.policy.check_access(chat_id=cid, username=uname)
            rl = ctx.floodgate.snapshot(label, "resolve") if hasattr(ctx.floodgate, "snapshot") else None
            ctype = chat_type_of(entity)
            if ctype in {"user", "bot"}:
                card = serialize_user(entity)
                card.setdefault("title", card.get("name", ""))
            else:
                card = serialize_chat(entity)
                card["name"] = card.get("title", "")
                card["is_bot"] = bool(card.get("bot", False))
                card["premium"] = False
            return ok_response(card, timer=timer, account=label, rate_limit=rl)

        if act == "profile":
            entity = (
                await client.get_me() if not query else await resolve_chat_peer(ctx, client, label, query)
            )
            cid = entity_id(entity)
            uname = entity_username(entity)
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                ctx.policy.check_access(chat_id=cid, username=uname)
            rl = await ctx.floodgate.acquire(label, "default")
            ctype = chat_type_of(entity)
            if ctype in {"user", "bot"}:
                full = await client(functions.users.GetFullUserRequest(id=entity))
                full_user = getattr(full, "full_user", full)
                target_uid = getattr(full_user, "id", None) or getattr(entity, "id", None)
                users_list = getattr(full, "users", None) or []
                user_obj = next(
                    (u for u in users_list if getattr(u, "id", None) == target_uid),
                    None,
                )
                if user_obj is None:
                    user_obj = entity if entity is not None else (users_list[0] if users_list else entity)
                profile = serialize_user(user_obj, full_info=full)
                try:
                    photos = await client.get_profile_photos(entity, limit=1)
                    total_photos = getattr(photos, "total", None)
                    profile["photos_count"] = (
                        int(total_photos) if total_photos is not None else len(photos or [])
                    )
                except Exception as exc:
                    _rethrow_if_rate_limit(exc, account=label, category="default", floodgate=ctx.floodgate)
                    profile.setdefault("photos_count", None)
                return ok_response(profile, timer=timer, account=label, rate_limit=rl)
            if ctype == "group" or isinstance(entity, types.Chat):
                raw_chat_id = abs(int(getattr(entity, "id", cid or 0)))
                full = await client(functions.messages.GetFullChatRequest(chat_id=raw_chat_id))
                full_chat = getattr(full, "full_chat", full)
                pcount = None
                if getattr(full_chat, "participants", None) is not None:
                    plist = getattr(full_chat.participants, "participants", None)
                    if plist is not None:
                        pcount = len(plist)
                card = serialize_chat(
                    entity,
                    about=getattr(full_chat, "about", None),
                    participants_count=pcount,
                )
                return ok_response(card, timer=timer, account=label, rate_limit=rl)
            # Graceful fallback when profile is called on a channel/supergroup
            full = await client(functions.channels.GetFullChannelRequest(channel=entity))
            full_chat = getattr(full, "full_chat", full)
            card = serialize_chat(
                entity,
                about=getattr(full_chat, "about", None),
                participants_count=getattr(full_chat, "participants_count", None),
            )
            if getattr(full_chat, "linked_chat_id", None) is not None:
                card["linked_chat_id"] = mark_channel_id(int(full_chat.linked_chat_id))
            return ok_response(card, timer=timer, account=label, rate_limit=rl)

        if act == "contacts":
            rl = await ctx.floodgate.acquire(label, "default")
            res = await client(functions.contacts.GetContactsRequest(hash=0))
            users = list(getattr(res, "users", res) or [])
            scanned = len(users)
            allowed_users = [
                u
                for u in users
                if not ctx.policy.enabled
                or ctx.policy.is_chat_allowed(chat_id=entity_id(u), username=entity_username(u))
            ]
            if allowed_users and ctx.mirror is not None and hasattr(ctx.mirror, "upsert_contacts"):
                contact_rows = [
                    {
                        "user_id": int(uid),
                        "username": entity_username(u),
                        "first_name": getattr(u, "first_name", None),
                        "last_name": getattr(u, "last_name", None),
                        "phone": getattr(u, "phone", None),
                        "is_bot": bool(getattr(u, "bot", False)),
                    }
                    for u in allowed_users
                    if (uid := entity_id(u)) is not None
                ]
                if contact_rows:
                    await asyncio.to_thread(
                        safe_mirror_call, ctx.mirror, "upsert_contacts", label, contact_rows
                    )
            contacts = [serialize_user(u) for u in allowed_users]
            if query:
                q = query.strip().lower()
                contacts = [
                    c
                    for c in contacts
                    if q in (c.get("name") or "").lower()
                    or q in (c.get("username") or "").lower()
                    or q in (c.get("phone") or "").lower()
                    or q == str(c.get("id", ""))
                ]
            truncated = len(contacts) > offset + limit
            items = contacts[offset : offset + limit]
            return ok_response(
                {"contacts": items},
                next_cursor=str(offset + limit) if truncated else None,
                timer=timer,
                account=label,
                returned=len(items),
                scanned=scanned,
                truncated=truncated,
                rate_limit=rl,
            )

        if act == "common_chats":
            if not query or not str(query).strip():
                raise TgMcpError("INVALID_ARGUMENT", "query is required for action='common_chats'.")
            entity = await resolve_chat_peer(ctx, client, label, query)
            rl = await ctx.floodgate.acquire(label, "default")
            req_limit = min(limit + 1, 100)
            res = await client(
                functions.messages.GetCommonChatsRequest(user_id=entity, max_id=0, limit=req_limit)
            )
            raw_chats = list(getattr(res, "chats", res) or [])
            chats_out: list[dict[str, Any]] = []
            scanned = 0
            truncated = False
            for ch in raw_chats:
                scanned += 1
                cid = entity_id(ch)
                uname = entity_username(ch)
                if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                    continue
                if len(chats_out) < limit:
                    chats_out.append(serialize_chat(ch))
                else:
                    truncated = True
                    break
            total_count = getattr(res, "count", None)
            if not truncated and isinstance(total_count, int) and total_count > scanned:
                truncated = True
            elif not truncated and len(raw_chats) >= req_limit and req_limit <= limit:
                truncated = True
            return ok_response(
                {"chats": chats_out},
                timer=timer,
                account=label,
                returned=len(chats_out),
                scanned=scanned,
                truncated=truncated,
                rate_limit=rl,
            )

        if act == "photos":
            entity = (
                await client.get_me() if not query else await resolve_chat_peer(ctx, client, label, query)
            )
            cid = entity_id(entity)
            uname = entity_username(entity)
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                ctx.policy.check_access(chat_id=cid, username=uname)
            rl = await ctx.floodgate.acquire(label, "default")
            photos = await client.get_profile_photos(entity, limit=limit)
            photo_list = list(photos or [])
            total_photos = getattr(photos, "total", None)
            items = [serialize_profile_photo(p, index=idx) for idx, p in enumerate(photo_list)]
            truncated = (isinstance(total_photos, int) and total_photos > len(items)) or (
                total_photos is None and len(photo_list) >= limit
            )
            return ok_response(
                {"peer_id": cid, "photos": items},
                timer=timer,
                account=label,
                returned=len(items),
                scanned=len(photo_list),
                truncated=truncated,
                rate_limit=rl,
            )

        if act == "stories":
            s_scope = (story_scope or "active").strip().lower()
            if s_scope not in {"active", "pinned", "archive", "feed"}:
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    f"Unsupported story_scope '{story_scope}'. Use active, pinned, archive, or feed.",
                )

            stories_out: list[dict[str, Any]] = []
            scanned = 0
            truncated = False
            if s_scope == "feed":
                rl = await ctx.floodgate.acquire(label, "default")
                res = await client(functions.stories.GetAllStoriesRequest())
                peer_map: dict[int, Any] = {}
                for obj in list(getattr(res, "users", None) or []) + list(getattr(res, "chats", None) or []):
                    oid = entity_id(obj)
                    if oid is not None:
                        peer_map[oid] = obj
                for ps in getattr(res, "peer_stories", None) or []:
                    pid = entity_id(getattr(ps, "peer", None))
                    pobj = peer_map.get(pid) if pid is not None else None
                    if not ctx.policy.is_chat_allowed(chat_id=pid, username=entity_username(pobj)):
                        continue
                    for st in getattr(ps, "stories", None) or []:
                        if isinstance(st, (types.StoryItemDeleted, types.StoryItemSkipped)):
                            continue
                        scanned += 1
                        if len(stories_out) < limit:
                            stories_out.append(serialize_story(st, peer=pobj, peer_id=pid))
                        else:
                            truncated = True
                            break
                    if truncated:
                        break
                if not truncated and getattr(res, "has_more", False):
                    truncated = True
            else:
                entity = (
                    await client.get_me() if not query else await resolve_chat_peer(ctx, client, label, query)
                )
                pid = entity_id(entity)
                if not ctx.policy.is_chat_allowed(chat_id=pid, username=entity_username(entity)):
                    ctx.policy.check_access(chat_id=pid, username=entity_username(entity))
                rl = await ctx.floodgate.acquire(label, "default")
                req_limit = min(limit + 1, 200)
                if s_scope == "active":
                    res = await client(functions.stories.GetPeerStoriesRequest(peer=entity))
                    container = getattr(res, "stories", res)
                    raw_stories = getattr(container, "stories", container) or []
                elif s_scope == "pinned":
                    res = await client(
                        functions.stories.GetPinnedStoriesRequest(peer=entity, offset_id=0, limit=req_limit)
                    )
                    raw_stories = getattr(res, "stories", res) or []
                else:
                    res = await client(
                        functions.stories.GetStoriesArchiveRequest(peer=entity, offset_id=0, limit=req_limit)
                    )
                    raw_stories = getattr(res, "stories", res) or []

                for st in raw_stories:
                    if isinstance(st, (types.StoryItemDeleted, types.StoryItemSkipped)):
                        continue
                    scanned += 1
                    if len(stories_out) < limit:
                        stories_out.append(serialize_story(st, peer=entity, peer_id=pid))
                    else:
                        truncated = True
                        break
                total_count = getattr(res, "count", None)
                if not truncated and isinstance(total_count, int) and total_count > len(stories_out):
                    truncated = True

            return ok_response(
                {"story_scope": s_scope, "stories": stories_out},
                timer=timer,
                account=label,
                returned=len(stories_out),
                scanned=scanned,
                truncated=truncated,
                rate_limit=rl,
            )
    except Exception as exc:
        err_cat = "resolve" if act == "resolve" else "default"
        raise unwrap_error(exc, account=label, category=err_cat, floodgate=ctx.floodgate) from exc
    raise TgMcpError("INVALID_ARGUMENT", f"Unsupported action '{action}'.")
