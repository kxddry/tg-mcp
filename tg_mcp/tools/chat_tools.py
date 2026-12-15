"""Dialog listing, folder filtering, forum reconciliation, and chat inspection: chats."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from telethon import errors as tl_errors
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, TgMcpError, ok_response
from tg_mcp.security import sanitize_name
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.serializers import (
    acquire_client,
    chat_to_mirror_row,
    entity_id,
    entity_title,
    entity_username,
    extract_topic_id,
    folder_matches_chat,
    folder_to_mirror_row,
    mark_channel_id,
    reaction_label,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_chat,
    serialize_draft,
    serialize_folder,
    serialize_stats,
    serialize_topic,
    serialize_user,
    topic_to_mirror_row,
    unwrap_error,
    utc_iso,
)

_VALID_CHATS_INCLUDES: frozenset[str] = frozenset(
    {
        "full",
        "topics",
        "participants",
        "admins",
        "banned",
        "drafts",
        "stats",
        "folders",
        "saved_dialogs",
        "saved_tags",
        "migrated",
    }
)
_ALL_ACCOUNTS_SENTINELS: frozenset[str] = frozenset({"all", "*"})

_FORUM_TOPIC_RECONCILE_LIMIT = 50
_FORUM_TOPIC_CACHE_MAX_AGE_SEC = 180.0
_MAX_LIVE_FORUM_RECONCILES_PER_CALL = 6
_FOLDER_EXTRA_PEERS_CAP = 30

_INPUT_PEER_TYPES = (
    types.InputPeerChannel,
    types.InputPeerChat,
    types.InputPeerUser,
    types.InputPeerSelf,
)


def _is_all_accounts(account: str | None) -> bool:
    return isinstance(account, str) and account.strip().lower() in _ALL_ACCOUNTS_SENTINELS


def _norm_include(include: list[str] | None, *, valid: frozenset[str] | None = None) -> set[str]:
    if not include:
        return set()
    out: set[str] = set()
    invalid: list[str] = []
    for item in include:
        if not isinstance(item, str) or not item.strip():
            invalid.append(repr(item))
            continue
        norm = item.strip().lower()
        if valid is not None and norm not in valid:
            invalid.append(item)
        else:
            out.add(norm)
    if invalid and valid is not None:
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Unsupported include value(s): {', '.join(invalid)}. Valid options: {', '.join(sorted(valid))}.",
        )
    return out


def _is_mock_unsupported_tl_error(exc: Exception) -> bool:
    if isinstance(exc, (tl_errors.RPCError, TgMcpError)):
        return False
    if isinstance(exc, NotImplementedError):
        return True
    if isinstance(exc, AssertionError) and "Unexpected TL request" in str(exc):
        return True
    return False


def _rethrow_if_rate_limit(
    exc: Exception,
    *,
    account: str,
    category: str,
    floodgate: Any,
) -> None:
    """Propagate FloodWait / FloodPremiumWait / rate-limit errors instead of swallowing them."""
    if isinstance(exc, (tl_errors.FloodWaitError, tl_errors.FloodPremiumWaitError)):
        raise unwrap_error(exc, account=account, category=category, floodgate=floodgate) from exc
    if isinstance(exc, TgMcpError) and exc.code in {"RATE_LIMITED", "FLOOD_WAIT"}:
        raise exc


def _msg_in_topics(msg: Any, allowed_topics: set[int], *, is_forum: bool = False) -> bool:
    mtid = extract_topic_id(msg, is_forum=is_forum)
    mid = getattr(msg, "id", None)
    return (mtid in allowed_topics) or (mid in allowed_topics)


async def _get_notify_defaults(ctx: AppContext, label: str) -> dict[str, dict[str, Any]] | None:
    defaults: dict[str, dict[str, Any]] | None = None
    get_fn = getattr(ctx.pool, "get_notify_defaults", None)
    if callable(get_fn):
        try:
            defaults = get_fn(label)
        except Exception:
            defaults = None
    if not defaults:
        refresh_fn = getattr(ctx.pool, "refresh_notify_defaults", None)
        if callable(refresh_fn):
            try:
                res = refresh_fn(label)
                defaults = await res if inspect.isawaitable(res) else res
            except Exception:
                defaults = defaults or None
    return defaults or None


async def _get_ready_runtimes(ctx: AppContext) -> list[tuple[str, Any, Any]]:
    iter_ready = getattr(ctx.pool, "iter_ready_runtimes", None)
    if callable(iter_ready):
        runtimes = [rt for rt in iter_ready() if getattr(rt, "client", None) is not None]
        if not runtimes:
            raise TgMcpError("ACCOUNT_UNAVAILABLE", "No ready Telegram accounts are connected.")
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


async def _fetch_peer_dialogs(
    client: Any,
    input_peers: list[Any],
    *,
    account: str,
    floodgate: Any,
) -> Any | None:
    if not callable(client) or not input_peers:
        return None
    dialog_peers: list[types.TypeInputDialogPeer] = [
        p if isinstance(p, types.InputDialogPeer) else types.InputDialogPeer(peer=p) for p in input_peers
    ]
    try:
        return await client(functions.messages.GetPeerDialogsRequest(peers=dialog_peers))
    except Exception as exc:
        _rethrow_if_rate_limit(exc, account=account, category="dialogs", floodgate=floodgate)
        if _is_mock_unsupported_tl_error(exc) or isinstance(exc, TypeError):
            return None
        return None


def _open_dialogs_iter(
    client: Any,
    *,
    limit: int,
    archived: bool | None,
    offset_date: datetime | None = None,
    offset_id: int = 0,
) -> Any:
    kwargs: dict[str, Any] = {"limit": limit}
    if archived is not None:
        kwargs["archived"] = archived
    if offset_date is not None:
        kwargs["offset_date"] = offset_date
    if offset_id:
        kwargs["offset_id"] = int(offset_id)
    try:
        return client.iter_dialogs(**kwargs)
    except TypeError:
        for drop_keys in (("offset_date", "offset_id"), ("archived",)):
            for k in drop_keys:
                kwargs.pop(k, None)
            try:
                return client.iter_dialogs(**kwargs)
            except TypeError:
                continue
        return client.iter_dialogs(limit=limit)


async def _sync_chats_to_mirror(mirror: Any, account: str, chats: list[dict[str, Any]]) -> None:
    if mirror is None or not chats:
        return
    rows = [chat_to_mirror_row(account, c) for c in chats if c.get("id") is not None]
    if not rows:
        return
    if hasattr(mirror, "upsert_chats"):
        await asyncio.to_thread(safe_mirror_call, mirror, "upsert_chats", account, rows)
    elif hasattr(mirror, "upsert_chat"):

        def _write_each() -> None:
            for row in rows:
                safe_mirror_call(mirror, "upsert_chat", row)

        await asyncio.to_thread(_write_each)


async def _sync_topics_to_mirror(
    mirror: Any, account: str, chat_id: int, topics: list[dict[str, Any]]
) -> None:
    if mirror is None or not topics:
        return
    rows = [topic_to_mirror_row(account, chat_id, t) for t in topics if t.get("id") is not None]
    if not rows:
        return
    if hasattr(mirror, "upsert_topics"):
        await asyncio.to_thread(safe_mirror_call, mirror, "upsert_topics", account, rows, chat_id=chat_id)
    elif hasattr(mirror, "upsert_topic"):

        def _write_each() -> None:
            for row in rows:
                safe_mirror_call(mirror, "upsert_topic", row)

        await asyncio.to_thread(_write_each)


def _matches_chat_type(actual: str, requested: str) -> bool:
    req = requested.strip().lower()
    if req in {"private", "dm"}:
        return actual in {"user", "bot"}
    if req == "groups":
        return actual in {"group", "supergroup"}
    return actual == req


async def _fetch_folders(
    client: Any,
    *,
    self_user_id: int | None = None,
) -> tuple[list[dict[str, Any]], dict[int, Any]]:
    res = await client(functions.messages.GetDialogFiltersRequest())
    raw_filters = getattr(res, "filters", res) or []
    out: list[dict[str, Any]] = []
    raw_by_id: dict[int, Any] = {}
    for f in raw_filters:
        if isinstance(f, types.DialogFilterDefault) or type(f).__name__ == "DialogFilterDefault":
            continue
        fid = getattr(f, "id", None)
        if fid is None:
            continue
        fd = serialize_folder(f, self_user_id=self_user_id)
        out.append(fd)
        raw_by_id[int(fd["id"])] = f
    return out, raw_by_id


def _encode_chats_cursor(*, offset_date: str | None, offset_id: int) -> str:
    raw = json.dumps(
        {"offset_date": offset_date, "offset_id": int(offset_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_chats_cursor(cursor: str) -> tuple[datetime | None, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Cursor payload must be an object")
        raw_date = payload.get("offset_date")
        offset_dt: datetime | None = None
        if raw_date is not None and raw_date != "":
            if isinstance(raw_date, (int, float)) and not isinstance(raw_date, bool):
                offset_dt = datetime.fromtimestamp(float(raw_date), tz=UTC)
            else:
                dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
                offset_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        offset_id = int(payload.get("offset_id", 0) or 0)
        return offset_dt, offset_id
    except Exception as exc:
        raise TgMcpError("INVALID_CURSOR", "Malformed chats pagination cursor.") from exc


def _build_topic_context_maps(res: Any) -> tuple[dict[int, Any], dict[int, Any]]:
    messages_map: dict[int, Any] = {}
    for m in getattr(res, "messages", None) or []:
        mid = getattr(m, "id", None)
        if mid is not None:
            messages_map[int(mid)] = m
    users_map: dict[int, Any] = {}
    for obj in list(getattr(res, "users", None) or []) + list(getattr(res, "chats", None) or []):
        oid = entity_id(obj)
        if oid is not None:
            users_map[oid] = obj
    return messages_map, users_map


async def _reconcile_forum_unread(
    ctx: AppContext,
    *,
    label: str,
    client: Any,
    cid: int,
    peer_entity: Any,
    dialog_notify_settings: Any,
    notify_defaults: dict[str, dict[str, Any]] | None,
    scoped_topics: set[int] | None,
    allow_live_fetch: bool,
    sync_to_db: bool = True,
) -> tuple[int | None, int | None, bool, bool]:
    """Reconcile forum unread counts from fresh cached topics or live GetForumTopicsRequest.

    Returns `(forum_unread_override, forum_mentions_override, did_live_fetch, budget_exhausted)`.
    """
    cached: list[dict[str, Any]] = []
    if ctx.mirror is not None and hasattr(ctx.mirror, "get_cached_topics"):
        cached = (
            await asyncio.to_thread(
                safe_mirror_call,
                ctx.mirror,
                "get_cached_topics",
                label,
                cid,
                max_age_sec=_FORUM_TOPIC_CACHE_MAX_AGE_SEC,
            )
            or []
        )
    if cached and len(cached) < _FORUM_TOPIC_RECONCILE_LIMIT:
        relevant = (
            [t for t in cached if int(t["topic_id"]) in scoped_topics]
            if scoped_topics is not None
            else cached
        )
        unread_sum = sum(int(t.get("unread_count") or 0) for t in relevant)
        mentions_sum = sum(int(t.get("unread_mentions_count") or 0) for t in relevant)
        return unread_sum, mentions_sum, False, False

    if not allow_live_fetch or not callable(client):
        return None, None, False, False

    snapshot_fn = getattr(ctx.floodgate, "snapshot", None)
    if callable(snapshot_fn):
        snap = snapshot_fn(label, "dialogs")
        reserve = 2 if snap.max_calls >= 5 else 0
        if snap.retry_after_sec > 0 or snap.remaining <= reserve:
            return None, None, False, True

    try:
        await ctx.floodgate.acquire(label, "dialogs", peer_key=str(cid))
    except TgMcpError as exc:
        if exc.code in {"RATE_LIMITED", "FLOOD_WAIT"}:
            return None, None, False, True
        raise

    input_peer = await _resolve_input_peer(client, peer_entity)
    try:
        res = await client(
            functions.messages.GetForumTopicsRequest(
                peer=input_peer,
                offset_date=None,
                offset_id=0,
                offset_topic=0,
                limit=_FORUM_TOPIC_RECONCILE_LIMIT,
            )
        )
    except (tl_errors.FloodWaitError, tl_errors.FloodPremiumWaitError) as exc:
        if hasattr(ctx.floodgate, "record_flood_wait"):
            ctx.floodgate.record_flood_wait(label, "dialogs", float(getattr(exc, "seconds", 0) or 0))
        return None, None, True, True
    except TgMcpError as exc:
        if exc.code in {"RATE_LIMITED", "FLOOD_WAIT"}:
            return None, None, True, True
        return None, None, True, False
    except Exception:
        return None, None, True, False

    messages_map, users_map = _build_topic_context_maps(res)
    raw_topics = [
        t for t in (getattr(res, "topics", res) or []) if not isinstance(t, types.ForumTopicDeleted)
    ]
    if not raw_topics:
        return None, None, True, False

    serialized_all = [
        serialize_topic(
            t,
            messages_map=messages_map,
            users_map=users_map,
            dialog_notify_settings=dialog_notify_settings,
            notify_defaults=notify_defaults,
        )
        for t in raw_topics
    ]
    serialized_allowed = (
        [td for td in serialized_all if td["id"] in scoped_topics]
        if scoped_topics is not None
        else serialized_all
    )

    res_count = getattr(res, "count", None)
    topics_complete = len(raw_topics) < _FORUM_TOPIC_RECONCILE_LIMIT and (
        res_count is None or int(res_count) <= len(raw_topics)
    )

    if sync_to_db and ctx.mirror is not None and serialized_allowed:
        await _sync_topics_to_mirror(ctx.mirror, label, cid, serialized_allowed)
        if topics_complete and scoped_topics is None and hasattr(ctx.mirror, "reconcile_forum_unread"):
            await asyncio.to_thread(
                safe_mirror_call,
                ctx.mirror,
                "reconcile_forum_unread",
                label,
                cid,
                topics_complete=True,
            )

    if topics_complete:
        unread_sum = sum(int(td.get("unread_count") or 0) for td in serialized_allowed)
        mentions_sum = sum(int(td.get("unread_mentions_count") or 0) for td in serialized_allowed)
        return unread_sum, mentions_sum, True, False
    return None, None, True, False


def _folder_static_allows(
    folder: dict[str, Any],
    chat_dict: dict[str, Any],
    *,
    is_contact: bool | None,
) -> bool:
    """Check folder rules that don't depend on forum unread reconciliation."""
    if not folder.get("exclude_read"):
        return folder_matches_chat(folder, chat_dict, is_contact=is_contact)
    probe = dict(chat_dict)
    probe["unread_count"] = max(1, int(chat_dict.get("unread_count") or 0))
    return folder_matches_chat(folder, probe, is_contact=is_contact)


def _extract_missing_folder_peers(
    raw_filter: Any,
    folder_dict: dict[str, Any],
    *,
    seen_dialog_ids: set[int],
    self_user_id: int | None,
) -> list[Any]:
    if raw_filter is None:
        return []
    exclude_ids = set(folder_dict.get("exclude_peer_ids") or ())
    missing: list[Any] = []
    added_ids: set[int] = set()
    raw_peers = list(getattr(raw_filter, "pinned_peers", None) or []) + list(
        getattr(raw_filter, "include_peers", None) or []
    )
    for peer in raw_peers:
        if isinstance(peer, types.InputPeerSelf) or type(peer).__name__ == "InputPeerSelf":
            pid = int(self_user_id) if self_user_id is not None else None
        else:
            pid = entity_id(peer)
        if pid is None or pid in seen_dialog_ids or pid in exclude_ids or pid in added_ids:
            continue
        added_ids.add(pid)
        missing.append(peer)
        if len(missing) >= _FOLDER_EXTRA_PEERS_CAP:
            break
    return missing


async def _list_dialogs_for_account(
    ctx: AppContext,
    *,
    label: str,
    client: Any,
    runtime: Any,
    chat_type: str | None,
    unread_only: bool,
    unmuted_only: bool,
    archived: bool | None,
    folder: str | int | None,
    includes: set[str],
    include_last_message: bool,
    limit: int,
    cursor: str | None,
    sync_to_db: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, int, bool, str | None, Any]:
    offset_date: datetime | None = None
    offset_id = 0
    if cursor:
        offset_date, offset_id = _decode_chats_cursor(cursor)

    rl = await ctx.floodgate.acquire(label, "dialogs")
    notify_defaults = await _get_notify_defaults(ctx, label)
    self_uid = getattr(runtime, "user_id", None)
    if self_uid is None:
        me_obj = getattr(client, "me", None)
        if me_obj is not None:
            self_uid = getattr(me_obj, "id", None)

    try:
        folders_list: list[dict[str, Any]] | None = None
        raw_filters_by_id: dict[int, Any] = {}
        active_folder: dict[str, Any] | None = None
        active_raw_filter: Any = None
        if "folders" in includes or folder is not None:
            folders_list, raw_filters_by_id = await _fetch_folders(client, self_user_id=self_uid)
            if (
                sync_to_db
                and not ctx.policy.enabled
                and ctx.mirror is not None
                and hasattr(ctx.mirror, "replace_folders_for_account")
            ):
                folder_rows = [folder_to_mirror_row(label, fd) for fd in folders_list]
                await asyncio.to_thread(
                    safe_mirror_call, ctx.mirror, "replace_folders_for_account", label, folder_rows
                )
            if folder is not None:
                f_str = str(folder).strip()
                for fd in folders_list:
                    if f_str.isdigit() and fd["id"] == int(f_str):
                        active_folder = fd
                        break
                    if fd["title"].lower() == f_str.lower():
                        active_folder = fd
                        break
                if active_folder is None:
                    raise TgMcpError("FOLDER_NOT_FOUND", f"Dialog folder '{folder}' not found.")
                active_raw_filter = raw_filters_by_id.get(int(active_folder["id"]))

        scan_limit = max(limit * 8, 250)
        results: list[dict[str, Any]] = []
        seen_usernames: dict[int, str | None] = {}
        seen_dialog_ids: set[int] = set()
        warm_fn = getattr(ctx.pool, "warm_peer", None)
        scanned = 0
        truncated = False
        truncated_by_limit = False
        live_forum_fetches = 0
        live_topic_budget_exhausted = False
        last_scanned_date: str | None = None
        last_scanned_msg_id: int = 0

        async def _evaluate_dialog(dlg: Any, *, dialog_override: Any = None) -> bool:
            """Process one dialog; returns True if loop should stop due to limit overflow."""
            nonlocal truncated, truncated_by_limit, live_forum_fetches, live_topic_budget_exhausted
            ent = getattr(dlg, "entity", dlg)
            cid = entity_id(dlg)
            uname = entity_username(ent)
            if cid is not None:
                seen_dialog_ids.add(cid)
            if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                return False
            if cid is not None:
                seen_usernames[cid] = uname
            if callable(warm_fn) and ent is not None:
                try:
                    warm_fn(label, ent)
                except Exception:
                    pass

            is_forum = bool(
                getattr(ent, "forum", False)
                or getattr(ent, "is_forum", False)
                or getattr(dlg, "is_forum", False)
            )
            scoped_topics = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
            effective_include_last = include_last_message
            if scoped_topics is not None and effective_include_last:
                dlg_msg = getattr(dlg, "message", None)
                if dlg_msg is not None and not _msg_in_topics(dlg_msg, scoped_topics, is_forum=is_forum):
                    effective_include_last = False

            item = serialize_chat(
                dlg,
                is_dialog=True,
                include_last_message=effective_include_last,
                notify_defaults=notify_defaults,
                dialog_override=dialog_override,
            )
            if item.get("left"):
                return False
            if (item.get("migrated_to") or item.get("deactivated")) and "migrated" not in includes:
                return False
            if cid is not None and cid == self_uid:
                item["is_saved_messages"] = True
            if archived is not None and bool(item.get("is_archived", False)) != bool(archived):
                return False
            if chat_type and not _matches_chat_type(item["type"], chat_type):
                return False
            if unmuted_only and bool(item.get("is_muted", False)):
                return False

            is_contact = getattr(ent, "contact", None)
            if active_folder is not None and not _folder_static_allows(
                active_folder, item, is_contact=is_contact
            ):
                return False

            raw_unread = int(item.get("unread_count", 0) or 0)
            if is_forum and raw_unread > 0 and cid is not None:
                inner_dlg = dialog_override if dialog_override is not None else getattr(dlg, "dialog", None)
                dialog_ns = (
                    getattr(inner_dlg, "notify_settings", None)
                    if inner_dlg is not None
                    else getattr(dlg, "notify_settings", None)
                )
                allow_live = (
                    not live_topic_budget_exhausted
                    and live_forum_fetches < _MAX_LIVE_FORUM_RECONCILES_PER_CALL
                )
                forum_unread, forum_mentions, did_live, exhausted = await _reconcile_forum_unread(
                    ctx,
                    label=label,
                    client=client,
                    cid=cid,
                    peer_entity=getattr(dlg, "input_entity", None) or ent or cid,
                    dialog_notify_settings=dialog_ns,
                    notify_defaults=notify_defaults,
                    scoped_topics=scoped_topics,
                    allow_live_fetch=allow_live,
                    sync_to_db=sync_to_db,
                )
                if did_live:
                    live_forum_fetches += 1
                if exhausted:
                    live_topic_budget_exhausted = True
                if forum_unread is not None:
                    item["raw_dialog_unread_count"] = raw_unread
                    item["unread_count"] = forum_unread
                    if forum_mentions is not None:
                        item["unread_mentions_count"] = forum_mentions

            is_unread = int(item.get("unread_count", 0) or 0) > 0 or bool(item.get("unread_mark", False))
            if unread_only and not is_unread:
                return False
            if active_folder is not None and not folder_matches_chat(
                active_folder, item, is_contact=is_contact
            ):
                return False

            if len(results) < limit:
                results.append(item)
                return False
            truncated = True
            truncated_by_limit = True
            return True

        dialog_iter = _open_dialogs_iter(
            client,
            limit=scan_limit,
            archived=archived,
            offset_date=offset_date,
            offset_id=offset_id,
        )
        async for dlg in dialog_iter:
            scanned += 1
            dlg_msg = getattr(dlg, "message", None)
            if dlg_msg is not None:
                d_iso = utc_iso(getattr(dlg_msg, "date", None))
                if d_iso is not None:
                    last_scanned_date = d_iso
                mid_val = getattr(dlg_msg, "id", None)
                if isinstance(mid_val, int):
                    last_scanned_msg_id = mid_val
            else:
                d_iso = utc_iso(getattr(dlg, "date", None) or getattr(dlg, "last_msg_at", None))
                if d_iso is not None:
                    last_scanned_date = d_iso
                inner = getattr(dlg, "dialog", None)
                top_mid = (
                    getattr(inner, "top_message", None)
                    if inner is not None
                    else getattr(dlg, "last_msg_id", None)
                )
                if isinstance(top_mid, int):
                    last_scanned_msg_id = top_mid

            if await _evaluate_dialog(dlg):
                break

        # Folder completeness: fetch explicit pinned/included folder peers missed by iter_dialogs.
        if (
            active_folder is not None
            and cursor is None
            and not truncated
            and len(results) < limit
            and callable(client)
        ):
            missing_peers = _extract_missing_folder_peers(
                active_raw_filter,
                active_folder,
                seen_dialog_ids=seen_dialog_ids,
                self_user_id=self_uid,
            )
            if missing_peers:
                peer_res = await _fetch_peer_dialogs(
                    client, missing_peers, account=label, floodgate=ctx.floodgate
                )
                if peer_res is not None:
                    ent_map: dict[int, Any] = {}
                    for obj in list(getattr(peer_res, "chats", None) or []) + list(
                        getattr(peer_res, "users", None) or []
                    ):
                        oid = entity_id(obj)
                        if oid is not None:
                            ent_map[oid] = obj
                    msg_by_peer_id: dict[tuple[int, int], Any] = {}
                    msg_by_id: dict[int, Any] = {}
                    for m in getattr(peer_res, "messages", None) or []:
                        mid = getattr(m, "id", None)
                        if mid is None:
                            continue
                        msg_by_id[int(mid)] = m
                        mpid = entity_id(getattr(m, "peer_id", None) or getattr(m, "chat_id", None))
                        if mpid is not None:
                            msg_by_peer_id[(mpid, int(mid))] = m
                    for tl_dlg in getattr(peer_res, "dialogs", None) or []:
                        d_cid = entity_id(getattr(tl_dlg, "peer", None))
                        if d_cid is None or d_cid in seen_dialog_ids:
                            continue
                        ent = ent_map.get(d_cid)
                        if ent is None:
                            continue
                        scanned += 1
                        top_mid = getattr(tl_dlg, "top_message", None)
                        top_msg = None
                        if top_mid is not None:
                            top_msg = msg_by_peer_id.get((d_cid, int(top_mid))) or msg_by_id.get(int(top_mid))
                        synth = SimpleNamespace(id=d_cid, entity=ent, dialog=tl_dlg, message=top_msg)
                        if await _evaluate_dialog(synth, dialog_override=tl_dlg):
                            break

        if not truncated and scanned >= scan_limit:
            truncated = True
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="dialogs", floodgate=ctx.floodgate) from exc

    if sync_to_db:
        await _sync_chats_to_mirror(ctx.mirror, label, results)

    next_cursor: str | None = None
    if truncated:
        if truncated_by_limit and results:
            tail = results[-1]
            c_date = tail.get("last_msg_at")
            c_id = int(tail.get("last_msg_id") or 0)
            if c_date is not None or c_id:
                next_cursor = _encode_chats_cursor(offset_date=c_date, offset_id=c_id)
        elif last_scanned_date is not None or last_scanned_msg_id:
            next_cursor = _encode_chats_cursor(offset_date=last_scanned_date, offset_id=last_scanned_msg_id)

    folders_out: list[dict[str, Any]] | None = None
    if "folders" in includes and folders_list is not None:
        if ctx.policy.enabled:
            filtered_folders: list[dict[str, Any]] = []
            for fd in folders_list:
                fd_copy = dict(fd)
                for key in ("include_peer_ids", "exclude_peer_ids", "pinned_peer_ids"):
                    fd_copy[key] = [
                        pid
                        for pid in fd.get(key, ())
                        if ctx.policy.is_chat_allowed(chat_id=pid, username=seen_usernames.get(pid))
                    ]
                filtered_folders.append(fd_copy)
            folders_out = filtered_folders
        else:
            folders_out = folders_list

    return results, folders_out, scanned, truncated, next_cursor, rl


async def tg_chats_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    chat: int | str | None = None,
    account: str | None = None,
    chat_type: str | None = None,
    unread_only: bool = False,
    unmuted_only: bool = False,
    archived: bool | None = False,
    folder: str | int | None = None,
    include: list[str] | None = None,
    include_last_message: bool = False,
    limit: int = 30,
    cursor: str | None = None,
    sync_to_db: bool = True,
) -> str:
    includes = _norm_include(include, valid=_VALID_CHATS_INCLUDES)
    limit = max(1, min(int(limit), 200))

    if _is_all_accounts(account):
        if chat is not None:
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "account='all' is only supported when listing chats (chat=None); specify a single account.",
            )
        if cursor is not None:
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "cursor pagination is not supported with account='all'; specify a single account.",
            )
        runtimes = await _get_ready_runtimes(ctx)

        async def _run_one(acc_label: str, acc_client: Any, acc_rt: Any) -> Any:
            return await _list_dialogs_for_account(
                ctx,
                label=acc_label,
                client=acc_client,
                runtime=acc_rt,
                chat_type=chat_type,
                unread_only=unread_only,
                unmuted_only=unmuted_only,
                archived=archived,
                folder=folder,
                includes=includes,
                include_last_message=include_last_message,
                limit=limit,
                cursor=None,
                sync_to_db=sync_to_db,
            )

        outcomes = await asyncio.gather(
            *(_run_one(lbl, cl, rt) for lbl, cl, rt in runtimes),
            return_exceptions=True,
        )

        all_chats: list[dict[str, Any]] = []
        all_folders: list[dict[str, Any]] = []
        total_scanned = 0
        any_truncated = False
        account_errors: dict[str, str] = {}
        first_error: Exception | None = None
        folder_not_found_count = 0
        succeeded = 0

        for (acc_label, _, _), outcome in zip(runtimes, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                if isinstance(outcome, TgMcpError) and outcome.code == "FOLDER_NOT_FOUND":
                    folder_not_found_count += 1
                    continue
                if first_error is None:
                    first_error = outcome
                account_errors[acc_label] = (
                    outcome.code if isinstance(outcome, TgMcpError) else type(outcome).__name__
                )
                continue
            succeeded += 1
            chats_part, folders_part, scanned_part, trunc_part, _, _ = outcome
            total_scanned += scanned_part
            if trunc_part:
                any_truncated = True
            for c in chats_part:
                tagged = dict(c)
                tagged["account"] = acc_label
                all_chats.append(tagged)
            if folders_part is not None:
                for fd in folders_part:
                    fd_tagged = dict(fd)
                    fd_tagged["account"] = acc_label
                    all_folders.append(fd_tagged)

        if succeeded == 0:
            if folder is not None and folder_not_found_count == len(runtimes):
                raise TgMcpError("FOLDER_NOT_FOUND", f"Dialog folder '{folder}' not found.")
            if first_error is not None:
                raise first_error

        all_chats.sort(
            key=lambda c: (str(c.get("last_msg_at") or ""), int(c.get("last_msg_id") or 0)),
            reverse=True,
        )
        if len(all_chats) > limit:
            any_truncated = True
            all_chats = all_chats[:limit]

        data_all: dict[str, Any] = {"chats": all_chats}
        if "folders" in includes:
            data_all["folders"] = all_folders
        extra_meta_all = {"account_errors": account_errors} if account_errors else None
        return ok_response(
            data_all,
            timer=timer,
            account="all",
            returned=len(all_chats),
            scanned=total_scanned,
            truncated=any_truncated,
            extra_meta=extra_meta_all,
        )

    label, client, runtime = await acquire_client(ctx, account)

    if chat is None:
        results, folders_out, scanned, truncated, next_cursor, rl = await _list_dialogs_for_account(
            ctx,
            label=label,
            client=client,
            runtime=runtime,
            chat_type=chat_type,
            unread_only=unread_only,
            unmuted_only=unmuted_only,
            archived=archived,
            folder=folder,
            includes=includes,
            include_last_message=include_last_message,
            limit=limit,
            cursor=cursor,
            sync_to_db=sync_to_db,
        )
        data: dict[str, Any] = {"chats": results}
        if "folders" in includes and folders_out is not None:
            data["folders"] = folders_out
        return ok_response(
            data,
            timer=timer,
            account=label,
            returned=len(results),
            scanned=scanned,
            truncated=truncated,
            next_cursor=next_cursor,
            rate_limit=rl,
        )

    # Single chat inspection
    try:
        entity = await resolve_chat_peer(ctx, client, label, chat)
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="resolve", floodgate=ctx.floodgate) from exc

    cid = entity_id(entity)
    uname = entity_username(entity)
    if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
        ctx.policy.check_access(chat_id=cid, username=uname)
    scoped_topics = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
    is_forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))

    rl = await ctx.floodgate.acquire(label, "peer_dialogs", peer_key=str(cid))
    notify_defaults = await _get_notify_defaults(ctx, label)
    input_peer = await _resolve_input_peer(client, entity)

    tl_dlg: Any = None
    top_msg: Any = None
    try:
        peer_res = await _fetch_peer_dialogs(client, [input_peer], account=label, floodgate=ctx.floodgate)
        if peer_res is not None:
            dlgs = list(getattr(peer_res, "dialogs", None) or [])
            for d in dlgs:
                if entity_id(getattr(d, "peer", None)) == cid:
                    tl_dlg = d
                    break
            if tl_dlg is None and len(dlgs) == 1:
                tl_dlg = dlgs[0]
            if tl_dlg is not None:
                top_mid = getattr(tl_dlg, "top_message", None)
                if top_mid is not None:
                    for m in getattr(peer_res, "messages", None) or []:
                        if getattr(m, "id", None) == top_mid:
                            mpid = entity_id(getattr(m, "peer_id", None) or getattr(m, "chat_id", None))
                            if mpid is None or mpid == cid:
                                top_msg = m
                                break
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="dialogs", floodgate=ctx.floodgate) from exc

    forum_unread_override: int | None = None
    forum_mentions_override: int | None = None
    if is_forum and "topics" not in includes and cid is not None:
        forum_unread_override, forum_mentions_override, _, _ = await _reconcile_forum_unread(
            ctx,
            label=label,
            client=client,
            cid=cid,
            peer_entity=input_peer,
            dialog_notify_settings=getattr(tl_dlg, "notify_settings", None) if tl_dlg is not None else None,
            notify_defaults=notify_defaults,
            scoped_topics=scoped_topics,
            allow_live_fetch=False,
        )

    effective_include_last = include_last_message
    if scoped_topics is not None and effective_include_last and top_msg is not None:
        if not _msg_in_topics(top_msg, scoped_topics, is_forum=is_forum):
            effective_include_last = False

    if tl_dlg is not None:
        dlg_obj = (
            SimpleNamespace(id=cid, entity=entity, dialog=tl_dlg, message=top_msg)
            if top_msg is not None
            else entity
        )
        data = serialize_chat(
            dlg_obj,
            is_dialog=True,
            include_last_message=effective_include_last,
            notify_defaults=notify_defaults,
            dialog_override=tl_dlg,
            forum_unread_override=forum_unread_override,
        )
        if forum_unread_override is not None and forum_mentions_override is not None:
            data["unread_mentions_count"] = forum_mentions_override
    else:
        data = serialize_chat(entity, notify_defaults=notify_defaults)
        if forum_unread_override is not None:
            data["unread_count"] = forum_unread_override
            if forum_mentions_override is not None:
                data["unread_mentions_count"] = forum_mentions_override

    if cid is not None and cid == getattr(runtime, "user_id", None):
        data["is_saved_messages"] = True
    if scoped_topics is not None:
        data["allowed_topics"] = sorted(scoped_topics)

    section_limit = min(limit, 100)
    section_scanned = 0
    any_truncated = False
    has_list_section = False
    truncated_sections: list[str] = []

    try:
        if includes.intersection({"saved_dialogs", "saved_tags"}):
            ctx.policy.check_access(chat_id=cid, username=uname)
            if not data["is_saved_messages"]:
                raise TgMcpError("INVALID_ARGUMENT", "Use chat='me' for saved_dialogs or saved_tags.")
        if "saved_tags" in includes:
            await ctx.floodgate.acquire(label, "peer_dialogs")
            tags = await client(functions.messages.GetSavedReactionTagsRequest(hash=0))
            data["saved_tags"] = [
                {
                    "reaction": reaction_label(tag.reaction),
                    "title": sanitize_name(tag.title),
                    "count": tag.count,
                }
                for tag in tags.tags
            ]
        if "saved_dialogs" in includes:
            has_list_section = True
            await ctx.floodgate.acquire(label, "peer_dialogs")
            saved = await client(
                functions.messages.GetSavedDialogsRequest(
                    offset_date=None,
                    offset_id=0,
                    offset_peer=types.InputPeerEmpty(),
                    limit=min(section_limit + 1, 100),
                    hash=0,
                )
            )
            _, peers = _build_topic_context_maps(saved)
            section_scanned += len(saved.dialogs)
            saved_dialogs = []
            for dialog in saved.dialogs:
                pid = entity_id(dialog.peer)
                if pid is None:
                    continue
                source = peers.get(pid)
                username = entity_username(source)
                if not ctx.policy.is_chat_allowed(pid, username) or ctx.policy.allowed_topics_for(
                    pid, username
                ):
                    continue
                saved_dialogs.append(
                    {
                        "peer_id": pid,
                        "title": entity_title(source),
                        "top_message": dialog.top_message,
                        "pinned": bool(dialog.pinned),
                    }
                )
            data["saved_dialogs"] = saved_dialogs[:section_limit]
            if len(saved_dialogs) > section_limit or getattr(saved, "count", 0) > len(saved.dialogs):
                any_truncated = True
                truncated_sections.append("saved_dialogs")

        if "full" in includes:
            ctype = data["type"]
            if ctype in {"user", "bot"}:
                full = await client(functions.users.GetFullUserRequest(id=entity))
                full_user = getattr(full, "full_user", full)
                if getattr(full_user, "about", None) is not None:
                    data["about"] = full_user.about
                if getattr(full_user, "common_chats_count", None) is not None:
                    data["common_chats_count"] = int(full_user.common_chats_count)
            elif ctype in {"channel", "supergroup"}:
                full = await client(functions.channels.GetFullChannelRequest(channel=entity))
                full_chat = getattr(full, "full_chat", full)
                if getattr(full_chat, "about", None) is not None:
                    data["about"] = full_chat.about
                if getattr(full_chat, "participants_count", None) is not None:
                    data["participants_count"] = int(full_chat.participants_count)
                if getattr(full_chat, "online_count", None) is not None:
                    data["online_count"] = int(full_chat.online_count)
                if getattr(full_chat, "linked_chat_id", None) is not None:
                    data["linked_chat_id"] = mark_channel_id(int(full_chat.linked_chat_id))
                if getattr(full_chat, "slowmode_seconds", None) is not None:
                    data["slowmode_seconds"] = int(full_chat.slowmode_seconds)
            else:
                raw_id = abs(int(getattr(entity, "id", cid or 0)))
                full = await client(functions.messages.GetFullChatRequest(chat_id=raw_id))
                full_chat = getattr(full, "full_chat", full)
                if getattr(full_chat, "about", None) is not None:
                    data["about"] = full_chat.about
                if getattr(full_chat, "participants", None) is not None:
                    plist = getattr(full_chat.participants, "participants", None)
                    if plist is not None:
                        data["participants_count"] = len(plist)

        if "topics" in includes:
            has_list_section = True
            req_limit = min(section_limit + 1, 100)
            res = await client(
                functions.messages.GetForumTopicsRequest(
                    peer=input_peer,
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=req_limit,
                )
            )
            messages_map, users_map = _build_topic_context_maps(res)
            dialog_ns = getattr(tl_dlg, "notify_settings", None) if tl_dlg is not None else None
            raw_topics = list(getattr(res, "topics", res) or [])
            topics: list[dict[str, Any]] = []
            t_truncated = False
            for t in raw_topics:
                if isinstance(t, types.ForumTopicDeleted):
                    continue
                section_scanned += 1
                td = serialize_topic(
                    t,
                    messages_map=messages_map,
                    users_map=users_map,
                    dialog_notify_settings=dialog_ns,
                    notify_defaults=notify_defaults,
                )
                if scoped_topics is not None and td["id"] not in scoped_topics:
                    continue
                if len(topics) < section_limit:
                    topics.append(td)
                else:
                    t_truncated = True
                    break
            res_count = getattr(res, "count", None)
            if not t_truncated and isinstance(res_count, int) and res_count > len(raw_topics):
                t_truncated = True
            elif not t_truncated and section_limit == 100 and len(raw_topics) >= 100:
                t_truncated = True
            if t_truncated:
                any_truncated = True
                truncated_sections.append("topics")
            data["topics"] = topics
            topics_complete = bool(topics) and not t_truncated
            if sync_to_db and cid is not None:
                await _sync_topics_to_mirror(ctx.mirror, label, cid, topics)
                if (
                    topics_complete
                    and scoped_topics is None
                    and ctx.mirror is not None
                    and hasattr(ctx.mirror, "reconcile_forum_unread")
                ):
                    await asyncio.to_thread(
                        safe_mirror_call,
                        ctx.mirror,
                        "reconcile_forum_unread",
                        label,
                        cid,
                        topics_complete=True,
                    )
            if topics_complete and is_forum:
                reconciled_unread = sum(int(td.get("unread_count") or 0) for td in topics)
                reconciled_mentions = sum(int(td.get("unread_mentions_count") or 0) for td in topics)
                if "unread_count" in data and "raw_dialog_unread_count" not in data:
                    data["raw_dialog_unread_count"] = int(data["unread_count"])
                data["unread_count"] = reconciled_unread
                data["unread_mentions_count"] = reconciled_mentions

        if "participants" in includes:
            has_list_section = True
            members: list[dict[str, Any]] = []
            p_truncated = False
            async for u in client.iter_participants(entity, limit=section_limit + 1):
                section_scanned += 1
                if len(members) < section_limit:
                    members.append(serialize_user(u))
                else:
                    p_truncated = True
                    break
            if p_truncated:
                any_truncated = True
                truncated_sections.append("participants")
            data["participants"] = members

        if "admins" in includes:
            has_list_section = True
            admins: list[dict[str, Any]] = []
            a_truncated = False
            async for u in client.iter_participants(
                entity, limit=section_limit + 1, filter=types.ChannelParticipantsAdmins
            ):
                section_scanned += 1
                if len(admins) < section_limit:
                    admins.append(serialize_user(u))
                else:
                    a_truncated = True
                    break
            if a_truncated:
                any_truncated = True
                truncated_sections.append("admins")
            data["admins"] = admins

        if "banned" in includes:
            has_list_section = True
            banned: list[dict[str, Any]] = []
            b_truncated = False
            async for u in client.iter_participants(
                entity, limit=section_limit + 1, filter=types.ChannelParticipantsKicked
            ):
                section_scanned += 1
                if len(banned) < section_limit:
                    banned.append(serialize_user(u))
                else:
                    b_truncated = True
                    break
            if b_truncated:
                any_truncated = True
                truncated_sections.append("banned")
            data["banned"] = banned

        if "drafts" in includes:
            res = await client(functions.messages.GetAllDraftsRequest())
            chat_drafts: list[dict[str, Any]] = []
            for upd in getattr(res, "updates", res) or []:
                d_peer = entity_id(getattr(upd, "peer", None))
                if cid is None or d_peer != cid:
                    continue
                draft_obj = getattr(upd, "draft", None)
                if draft_obj is None or isinstance(draft_obj, types.DraftMessageEmpty):
                    continue
                top_id = getattr(upd, "top_msg_id", None)
                if scoped_topics is not None and top_id not in scoped_topics:
                    continue
                chat_drafts.append(serialize_draft(cid, draft_obj, topic_id=top_id, is_forum=is_forum))
            data["drafts"] = chat_drafts

        if "stats" in includes:
            ctype = data["type"]
            if ctype not in {"channel", "supergroup"}:
                raise TgMcpError(
                    "UNSUPPORTED_STATS", "Stats are only available for channels and supergroups."
                )
            get_stats_fn = getattr(client, "get_stats", None)
            if callable(get_stats_fn):
                st = await get_stats_fn(entity)
            elif ctype == "channel":
                st = await client(functions.stats.GetBroadcastStatsRequest(channel=entity))
            else:
                st = await client(functions.stats.GetMegagroupStatsRequest(channel=entity))
            data["stats"] = serialize_stats(st)
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="dialogs", floodgate=ctx.floodgate) from exc

    if sync_to_db:
        await _sync_chats_to_mirror(ctx.mirror, label, [data])

    return ok_response(
        data,
        timer=timer,
        account=label,
        scanned=section_scanned if has_list_section else None,
        truncated=any_truncated if has_list_section else None,
        extra_meta={"truncated_sections": truncated_sections} if truncated_sections else None,
        rate_limit=rl,
    )
