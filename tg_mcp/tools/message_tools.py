"""Message retrieval tool implementation: messages (single, multi-account, batch, unread_only)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from telethon import errors as tl_errors
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, RateLimitSnapshot, TgMcpError, ok_response
from tg_mcp.security import require_tool_enabled, sanitize_name
from tg_mcp.tools.chat_tools import (
    _FORUM_TOPIC_CACHE_MAX_AGE_SEC,
    _fetch_peer_dialogs,
    _get_ready_runtimes,
    _is_all_accounts,
    _msg_in_topics,
    _norm_include,
    _resolve_input_peer,
    _rethrow_if_rate_limit,
    _sync_chats_to_mirror,
)
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.history import special_history
from tg_mcp.tools.message_details import add_details
from tg_mcp.tools.serializers import (
    acquire_client,
    entity_id,
    entity_title,
    entity_username,
    extract_links,
    extract_topic_id,
    media_kind,
    media_source_id,
    message_peer_id,
    message_to_mirror_row,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_chat,
    serialize_message,
    unwrap_error,
)

_MESSAGE_KIND_FILTERS: dict[str, Any] = {
    "normal": None,
    "pinned": types.InputMessagesFilterPinned,
    "scheduled": None,
    "photos": types.InputMessagesFilterPhotos,
    "files": types.InputMessagesFilterDocument,
    "voice": types.InputMessagesFilterRoundVoice,
    "links": types.InputMessagesFilterUrl,
    "calls": None,
}
_VALID_MESSAGES_INCLUDES: frozenset[str] = frozenset({"reactions", "buttons", "read_by", "stats"})
_AUDIO_MEDIA_TYPES: frozenset[str] = frozenset({"voice", "video_note", "audio", "video", "animation"})

_MAX_BATCH_CHATS = 20
_MAX_BATCH_PER_CHAT_LIMIT = 30
_NOT_FOUND_CODES: frozenset[str] = frozenset({"NOT_FOUND", "PEER_NOT_FOUND", "PERMISSION_DENIED"})
_RATE_LIMIT_CODES: frozenset[str] = frozenset({"RATE_LIMITED", "FLOOD_WAIT"})


def _parse_date_bound(raw: str, *, end_of_day: bool = False) -> datetime:
    text = raw.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as exc:
            raise TgMcpError("INVALID_DATE", f"Invalid date '{raw}'. Use YYYY-MM-DD or ISO-8601.") from exc
        if end_of_day:
            return dt + timedelta(days=1) - timedelta(microseconds=1)
        return dt
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TgMcpError("INVALID_DATE", f"Invalid date '{raw}'. Use YYYY-MM-DD or ISO-8601.") from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _msg_dt_utc(msg: Any) -> datetime | None:
    dt = getattr(msg, "date", None)
    if dt is None:
        return None
    if isinstance(dt, (int, float)):
        return datetime.fromtimestamp(dt, tz=UTC)
    if isinstance(dt, datetime):
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return None


def _matches_from_user(msg: Any, from_uid: int | None) -> bool:
    if from_uid is None:
        return True
    sid = getattr(msg, "sender_id", None)
    if sid is None:
        sid = entity_id(getattr(msg, "sender", None)) or entity_id(getattr(msg, "from_id", None))
    return sid is not None and int(sid) == int(from_uid)


def _matches_query_local(msg: Any, query: str | None) -> bool:
    if not query:
        return True
    raw_text = getattr(msg, "raw_text", None)
    if raw_text is None:
        raw_text = getattr(msg, "message", None)
    if raw_text is None:
        raw_text = getattr(msg, "text", None)
    return query.lower() in str(raw_text or "").lower()


def _matches_kind_local(msg: Any, kind_norm: str) -> bool:
    if kind_norm in {"normal", "scheduled"}:
        return True
    if kind_norm == "pinned":
        return bool(getattr(msg, "pinned", False))
    if kind_norm == "photos":
        return media_kind(getattr(msg, "media", None)) == "photo"
    if kind_norm == "files":
        return media_kind(getattr(msg, "media", None)) == "document"
    if kind_norm == "voice":
        return media_kind(getattr(msg, "media", None)) in {"voice", "video_note"}
    if kind_norm == "links":
        return bool(extract_links(msg))
    return True


def _open_messages_iter(
    client: Any,
    entity: Any,
    *,
    limit: int,
    kwargs: dict[str, Any],
) -> tuple[Any, bool]:
    """Open client.iter_messages with graceful TypeError fallback for simple mock clients."""
    call_kwargs = dict(kwargs)
    reverse_dropped = False
    try:
        return client.iter_messages(entity, limit=limit, **call_kwargs), reverse_dropped
    except TypeError:
        if "from_user" in call_kwargs:
            call_kwargs.pop("from_user", None)
            try:
                return client.iter_messages(entity, limit=limit, **call_kwargs), reverse_dropped
            except TypeError:
                pass
        if "reverse" in call_kwargs:
            call_kwargs.pop("reverse", None)
            reverse_dropped = True
            try:
                return client.iter_messages(entity, limit=limit, **call_kwargs), reverse_dropped
            except TypeError:
                pass
        return client.iter_messages(entity, limit=limit), reverse_dropped


async def _sync_messages_to_mirror(
    mirror: Any,
    account: str,
    msgs: list[dict[str, Any]],
    *,
    force_pinned: bool = False,
) -> None:
    if mirror is None or not msgs:
        return
    rows = [
        message_to_mirror_row(account, m, is_pinned=True if force_pinned else None)
        for m in msgs
        if m.get("id") is not None and m.get("chat_id") is not None
    ]
    if not rows:
        return
    if hasattr(mirror, "upsert_messages"):
        await asyncio.to_thread(safe_mirror_call, mirror, "upsert_messages", account, rows)
    elif hasattr(mirror, "upsert_message"):

        def _write_each() -> None:
            for row in rows:
                safe_mirror_call(mirror, "upsert_message", row)

        await asyncio.to_thread(_write_each)


@dataclass(slots=True)
class _UnreadState:
    found: bool = False
    read_inbox_max_id: int | None = None
    unread_count: int | None = None
    unread_mark: bool = False


def _read_mirror_chat_unread_sync(db_path: Path, account: str, chat_id: int) -> _UnreadState:
    if not db_path.exists():
        return _UnreadState()
    clean_account = sanitize_name(account)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT read_inbox_max_id, unread_count, unread_mark
            FROM chats
            WHERE account = ? AND chat_id = ?
            LIMIT 1
            """,
            (clean_account, int(chat_id)),
        ).fetchone()
        if row is None:
            return _UnreadState()
        raw_read = row["read_inbox_max_id"]
        raw_unread = row["unread_count"]
        return _UnreadState(
            found=True,
            read_inbox_max_id=int(raw_read) if raw_read is not None else None,
            unread_count=int(raw_unread) if raw_unread is not None else None,
            unread_mark=bool(row["unread_mark"]),
        )
    except Exception:
        return _UnreadState()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


async def _get_unread_state(
    ctx: AppContext,
    *,
    label: str,
    client: Any,
    entity: Any,
    cid: int | None,
    topic_id: int | None,
    is_forum: bool,
) -> _UnreadState:
    input_peer = await _resolve_input_peer(client, entity)
    if topic_id is not None and is_forum and cid is not None:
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
        for topic in cached:
            if topic["topic_id"] == topic_id and topic.get("read_inbox_max_id") is not None:
                return _UnreadState(
                    found=True,
                    read_inbox_max_id=int(topic["read_inbox_max_id"]),
                    unread_count=topic.get("unread_count"),
                )
        await ctx.floodgate.acquire(label, "topics", peer_key=str(cid))
        try:
            result = await client(functions.messages.GetForumTopicsByIDRequest(input_peer, [topic_id]))
            for topic in result.topics:
                if (
                    isinstance(topic, types.ForumTopic)
                    and topic.id == topic_id
                    and entity_id(topic.peer) == cid
                ):
                    return _UnreadState(
                        found=True, read_inbox_max_id=topic.read_inbox_max_id, unread_count=topic.unread_count
                    )
        except Exception as exc:
            _rethrow_if_rate_limit(exc, account=label, category="topics", floodgate=ctx.floodgate)
        # Whole-dialog read positions can skip unread messages in this thread.
        return _UnreadState()
    await ctx.floodgate.acquire(label, "peer_dialogs", peer_key=str(cid))
    peer_res = await _fetch_peer_dialogs(client, [input_peer], account=label, floodgate=ctx.floodgate)
    if peer_res is not None:
        dlgs = list(getattr(peer_res, "dialogs", None) or [])
        tl_dlg: Any = None
        for d in dlgs:
            if cid is not None and entity_id(getattr(d, "peer", None)) == cid:
                tl_dlg = d
                break
        if tl_dlg is not None:
            raw_read = getattr(tl_dlg, "read_inbox_max_id", None)
            raw_unread = getattr(tl_dlg, "unread_count", None)
            return _UnreadState(
                found=True,
                read_inbox_max_id=int(raw_read) if raw_read is not None else None,
                unread_count=int(raw_unread) if raw_unread is not None else None,
                unread_mark=bool(getattr(tl_dlg, "unread_mark", False)),
            )

    if ctx.mirror is not None and cid is not None:
        mirror_db = getattr(ctx.mirror, "db_path", None)
        if mirror_db is not None:
            st = await asyncio.to_thread(_read_mirror_chat_unread_sync, Path(mirror_db), label, cid)
            if st.found:
                return st
        if hasattr(ctx.mirror, "get_chat_sync_meta"):
            meta = await asyncio.to_thread(safe_mirror_call, ctx.mirror, "get_chat_sync_meta", label, cid)
            if isinstance(meta, dict):
                raw_read = meta.get("read_inbox_max_id")
                raw_unread = meta.get("unread_count")
                if raw_read is not None or raw_unread is not None or "unread_mark" in meta:
                    return _UnreadState(
                        found=True,
                        read_inbox_max_id=int(raw_read) if raw_read is not None else None,
                        unread_count=int(raw_unread) if raw_unread is not None else None,
                        unread_mark=bool(meta.get("unread_mark", False)),
                    )

    return _UnreadState()


@dataclass(slots=True)
class _SingleChatResult:
    account: str
    chat_id: int | None
    chat_title: str
    messages: list[dict[str, Any]]
    scanned: int
    truncated: bool
    rate_limit: RateLimitSnapshot | None
    extra_meta: dict[str, Any]
    read_inbox_max_id: int | None = None
    unread_mark: bool = False


def _lookup_after_map(
    after_map: Mapping[str, int] | None,
    *,
    raw_ref: Any = None,
    chat_id: int | None = None,
    username: str | None = None,
    account: str | None = None,
) -> int | None:
    if not after_map:
        return None
    candidates: list[str] = []
    if raw_ref is not None:
        s_raw = str(raw_ref).strip()
        candidates.append(s_raw)
        if account:
            candidates.append(f"{account}:{s_raw}")
    if chat_id is not None:
        s_cid = str(chat_id)
        candidates.append(s_cid)
        if account:
            candidates.append(f"{account}:{s_cid}")
    if username:
        clean_u = username.lstrip("@")
        candidates.extend([f"@{clean_u}", clean_u])
        if account:
            candidates.extend([f"{account}:@{clean_u}", f"{account}:{clean_u}"])
    for key in candidates:
        if key in after_map and after_map[key] is not None:
            return int(after_map[key])
    return None


async def _fetch_single_chat_messages(
    ctx: AppContext,
    *,
    label: str,
    client: Any,
    chat: int | str,
    topic_id: int | None,
    ids: list[int] | None,
    after_id: int | None,
    before_id: int | None,
    around_id: int | None,
    context_size: int,
    query: str | None,
    from_user: int | str | None,
    from_dt: datetime | None,
    to_dt: datetime | None,
    kind_norm: str,
    includes: set[str],
    reverse: bool | None,
    limit: int,
    sync_to_db: bool,
    unread_only: bool,
    after_map_fallback: Mapping[str, int] | None = None,
    raw_ref: Any = None,
) -> _SingleChatResult:
    try:
        entity = await resolve_chat_peer(ctx, client, label, chat)
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="resolve", floodgate=ctx.floodgate) from exc

    cid = entity_id(entity)
    uname = entity_username(entity)
    ctitle = entity_title(entity)
    is_forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))
    ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
    scoped_topics = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)

    eff_after_id = after_id
    if eff_after_id is None and after_map_fallback is not None:
        eff_after_id = _lookup_after_map(
            after_map_fallback,
            raw_ref=raw_ref if raw_ref is not None else chat,
            chat_id=cid,
            username=uname,
            account=label,
        )
    caller_after_id = eff_after_id

    from_entity: Any = None
    from_uid: int | None = None
    if from_user is not None and (not isinstance(from_user, str) or from_user.strip()):
        try:
            from_entity = await resolve_chat_peer(ctx, client, label, from_user)
        except Exception as exc:
            raise unwrap_error(exc, account=label, category="resolve", floodgate=ctx.floodgate) from exc
        from_uid = entity_id(from_entity)

    rl = await ctx.floodgate.acquire(label, "history", peer_key=str(cid))

    extra_meta: dict[str, Any] = {}
    unread_state = _UnreadState()
    effective_limit = limit
    short_circuit_empty = False
    unread_mark_fallback = False

    if unread_only and ids is None and around_id is None:
        unread_state = await _get_unread_state(
            ctx,
            label=label,
            client=client,
            entity=entity,
            cid=cid,
            topic_id=topic_id,
            is_forum=is_forum,
        )
        if unread_state.found:
            if unread_state.read_inbox_max_id is not None:
                extra_meta["read_inbox_max_id"] = unread_state.read_inbox_max_id
            if unread_state.unread_mark:
                extra_meta["unread_mark"] = True
            if unread_state.unread_mark and (
                unread_state.unread_count is None or unread_state.unread_count == 0
            ):
                unread_mark_fallback = True
            elif unread_state.read_inbox_max_id is not None and unread_state.read_inbox_max_id > 0:
                eff_after_id = (
                    max(int(eff_after_id), unread_state.read_inbox_max_id)
                    if eff_after_id is not None
                    else unread_state.read_inbox_max_id
                )
            elif unread_state.unread_count == 0 and not unread_state.unread_mark:
                short_circuit_empty = True
            elif unread_state.unread_count is not None and unread_state.unread_count > 0:
                effective_limit = min(limit, unread_state.unread_count)
        else:
            extra_meta["unread_state_unavailable"] = True

    is_general_forum_topic = bool(is_forum and topic_id is not None and int(topic_id) == 1)
    raw_messages: list[Any] = []
    sender_map: dict[int, Any] = {}
    scanned = 0
    truncated = False

    async def _run_history_query(
        run_after_id: int | None,
        run_limit: int,
        run_reverse: bool,
    ) -> tuple[list[Any], int, bool, dict[int, Any], str]:
        q_raw: list[Any] = []
        q_senders: dict[int, Any] = {}
        q_scanned = 0
        q_truncated = False
        q_order = "asc" if run_reverse else "desc"

        needs_topic_search = (
            topic_id is not None
            and not is_general_forum_topic
            and kind_norm != "scheduled"
            and (bool(query) or kind_norm in {"pinned", "photos", "files", "voice", "links"})
        )
        use_iter_fallback = not needs_topic_search
        if is_general_forum_topic:
            fetch_cap = max(run_limit * 8, 200)
        elif (
            from_dt or to_dt or kind_norm == "scheduled" or scoped_topics is not None or from_uid is not None
        ):
            fetch_cap = max(run_limit * 4, 100)
        else:
            fetch_cap = run_limit + 1

        if needs_topic_search:
            filter_cls = _MESSAGE_KIND_FILTERS[kind_norm]
            tl_filter = (
                filter_cls()
                if isinstance(filter_cls, type)
                else (filter_cls if filter_cls is not None else types.InputMessagesFilterEmpty())
            )
            input_peer = await _resolve_input_peer(client, entity)
            from_input_peer = (
                await _resolve_input_peer(client, from_entity) if from_entity is not None else None
            )
            cur_offset_id = int(before_id) if before_id is not None else 0
            hit_from_bound = False

            if not callable(client):
                use_iter_fallback = True
            else:
                page_idx = 0
                while len(q_raw) < run_limit and q_scanned < fetch_cap:
                    page_size = min(fetch_cap - q_scanned, 100)
                    if page_size <= 0:
                        break
                    req = functions.messages.SearchRequest(
                        peer=input_peer,
                        q=query or "",
                        filter=tl_filter,
                        min_date=from_dt,
                        max_date=(to_dt + timedelta(seconds=1)) if to_dt is not None else None,
                        offset_id=cur_offset_id,
                        add_offset=0,
                        limit=page_size,
                        max_id=int(before_id) if before_id is not None else 0,
                        min_id=int(run_after_id) if run_after_id is not None else 0,
                        hash=0,
                        from_id=from_input_peer,
                        top_msg_id=int(topic_id),
                    )
                    if page_idx:
                        await ctx.floodgate.acquire(label, "history", peer_key=str(cid))
                    try:
                        res = await client(req)
                    except (AssertionError, NotImplementedError) as exc:
                        if page_idx == 0 and not isinstance(exc, (tl_errors.RPCError, TgMcpError)):
                            use_iter_fallback = True
                            q_raw.clear()
                            q_scanned = 0
                            q_truncated = False
                            break
                        raise

                    page_idx += 1
                    for obj in list(getattr(res, "users", None) or []) + list(
                        getattr(res, "chats", None) or []
                    ):
                        oid = entity_id(obj)
                        if oid is not None:
                            q_senders[oid] = obj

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
                        q_scanned += 1
                        if message_peer_id(m) != cid or not _msg_in_topics(
                            m, {int(topic_id)}, is_forum=is_forum
                        ):
                            continue
                        if not _matches_from_user(m, from_uid):
                            continue
                        if (
                            run_after_id is not None
                            and isinstance(mid_val, int)
                            and mid_val <= int(run_after_id)
                        ):
                            hit_from_bound = True
                            break
                        if before_id is not None and isinstance(mid_val, int) and mid_val >= int(before_id):
                            continue
                        mdt = _msg_dt_utc(m)
                        if to_dt is not None and mdt is not None and mdt > to_dt:
                            continue
                        if from_dt is not None and mdt is not None and mdt < from_dt:
                            hit_from_bound = True
                            break
                        if len(q_raw) < run_limit:
                            q_raw.append(m)
                        else:
                            q_truncated = True
                            break

                    if q_truncated or hit_from_bound:
                        break
                    if isinstance(res, types.messages.Messages) or len(batch) < page_size:
                        break
                    if next_offset_id == cur_offset_id or next_offset_id <= 1:
                        break
                    cur_offset_id = next_offset_id

                if not use_iter_fallback:
                    if not q_truncated and not hit_from_bound and q_scanned >= fetch_cap:
                        q_truncated = True
                    if run_reverse and not q_truncated:
                        q_raw.reverse()
                        q_order = "asc"
                    else:
                        q_order = "desc"

        if use_iter_fallback:
            kwargs: dict[str, Any] = {}
            if run_after_id is not None:
                kwargs["min_id"] = int(run_after_id)
            if before_id is not None:
                kwargs["max_id"] = int(before_id)
            if query and not needs_topic_search:
                kwargs["search"] = query
            if topic_id is not None and not is_general_forum_topic:
                kwargs["reply_to"] = int(topic_id)
            if from_entity is not None:
                kwargs["from_user"] = from_entity
            if kind_norm == "scheduled":
                kwargs["scheduled"] = True
            else:
                kwargs["reverse"] = run_reverse
                if _MESSAGE_KIND_FILTERS[kind_norm] is not None and not needs_topic_search:
                    kwargs["filter"] = _MESSAGE_KIND_FILTERS[kind_norm]
                if run_reverse:
                    if from_dt is not None:
                        kwargs["offset_date"] = from_dt - timedelta(seconds=1)
                elif to_dt is not None:
                    kwargs["offset_date"] = to_dt + timedelta(seconds=1)

            if needs_topic_search:
                fetch_cap = max(run_limit * 4, 100)
            hit_bound = False
            msg_iter, reverse_dropped = _open_messages_iter(client, entity, limit=fetch_cap, kwargs=kwargs)
            async for m in msg_iter:
                q_scanned += 1
                if isinstance(m, types.MessageEmpty) or message_peer_id(m) != cid:
                    continue
                if topic_id is not None and not _msg_in_topics(m, {int(topic_id)}, is_forum=is_forum):
                    continue
                if not _matches_from_user(m, from_uid):
                    continue
                if kind_norm == "scheduled":
                    mid_val = getattr(m, "id", None)
                    if run_after_id is not None and isinstance(mid_val, int) and mid_val <= int(run_after_id):
                        continue
                    if before_id is not None and isinstance(mid_val, int) and mid_val >= int(before_id):
                        continue
                    if query and not _matches_query_local(m, query):
                        continue
                if needs_topic_search:
                    if query and not _matches_query_local(m, query):
                        continue
                    if not _matches_kind_local(m, kind_norm):
                        continue
                mdt = _msg_dt_utc(m)
                if kind_norm == "scheduled":
                    if to_dt is not None and mdt is not None and mdt > to_dt:
                        continue
                    if from_dt is not None and mdt is not None and mdt < from_dt:
                        continue
                elif run_reverse and not reverse_dropped:
                    if from_dt is not None and mdt is not None and mdt < from_dt:
                        continue
                    if to_dt is not None and mdt is not None and mdt > to_dt:
                        hit_bound = True
                        break
                else:
                    if to_dt is not None and mdt is not None and mdt > to_dt:
                        continue
                    if from_dt is not None and mdt is not None and mdt < from_dt:
                        hit_bound = True
                        break
                if len(q_raw) < run_limit:
                    q_raw.append(m)
                else:
                    q_truncated = True
                    break

            if not q_truncated and not hit_bound and q_scanned >= fetch_cap:
                q_truncated = True
            if run_reverse and (kind_norm == "scheduled" or reverse_dropped):
                q_raw.sort(key=lambda m: int(getattr(m, "id", 0) or 0))
            q_order = "asc" if run_reverse else "desc"

        return q_raw, q_scanned, q_truncated, q_senders, q_order

    try:
        if ids is not None:
            fetched = await client.get_messages(entity, ids=[int(i) for i in ids])
            if fetched is None:
                fetched = []
            elif not isinstance(fetched, list):
                fetched = [fetched]
            requested = set(ids)
            for m in fetched:
                if (
                    m is None
                    or isinstance(m, types.MessageEmpty)
                    or message_peer_id(m) != cid
                    or m.id not in requested
                ):
                    continue
                scanned += 1
                if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                    continue
                if topic_id is not None and not _msg_in_topics(m, {int(topic_id)}, is_forum=is_forum):
                    continue
                if not _matches_from_user(m, from_uid):
                    continue
                raw_messages.append(m)

        elif around_id is not None:
            extra_meta["order"] = "asc"
            ctx_n = max(0, min(int(context_size), 50))
            by_id: dict[int, Any] = {}
            target_id = int(around_id)

            center = await client.get_messages(entity, ids=[target_id])
            center_list = center if isinstance(center, list) else ([center] if center is not None else [])
            target_msg: Any = None
            for m in center_list:
                if m is None or isinstance(m, types.MessageEmpty):
                    continue
                if message_peer_id(m) != cid or m.id != target_id:
                    raise TgMcpError("MESSAGE_NOT_FOUND", "The requested message was not found in this chat.")
                scanned += 1
                if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                    raise TgMcpError(
                        "TOPIC_ACCESS_DENIED",
                        f"Message {target_id} is outside allowed topics {sorted(scoped_topics)}.",
                        detail={"allowed_topics": sorted(scoped_topics)},
                    )
                if topic_id is not None and not _msg_in_topics(m, {int(topic_id)}, is_forum=is_forum):
                    continue
                target_msg = m
                by_id[int(m.id)] = m

            effective_topic: int | None
            if topic_id is not None:
                effective_topic = int(topic_id)
            elif is_forum and target_msg is not None:
                effective_topic = extract_topic_id(target_msg, is_forum=True)
            else:
                effective_topic = None

            eff_is_general = bool(is_forum and effective_topic == 1)
            iter_kwargs: dict[str, Any] = {}
            if effective_topic is not None and not eff_is_general:
                iter_kwargs["reply_to"] = effective_topic
            if from_entity is not None:
                iter_kwargs["from_user"] = from_entity

            if ctx_n > 0:
                if eff_is_general:
                    side_limit = max(ctx_n * 8, 50)
                elif scoped_topics is not None or effective_topic is not None or from_uid is not None:
                    side_limit = max(ctx_n * 4, 20)
                else:
                    side_limit = ctx_n

                before_collected = 0
                before_iter, _ = _open_messages_iter(
                    client, entity, limit=side_limit, kwargs={"max_id": target_id, **iter_kwargs}
                )
                async for m in before_iter:
                    scanned += 1
                    if isinstance(m, types.MessageEmpty) or message_peer_id(m) != cid:
                        continue
                    if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                        continue
                    if effective_topic is not None and not _msg_in_topics(
                        m, {effective_topic}, is_forum=is_forum
                    ):
                        continue
                    if not _matches_from_user(m, from_uid):
                        continue
                    by_id[int(m.id)] = m
                    before_collected += 1
                    if before_collected >= ctx_n:
                        break

                after_collected = 0
                after_iter, _ = _open_messages_iter(
                    client,
                    entity,
                    limit=side_limit,
                    kwargs={"min_id": target_id, "reverse": True, **iter_kwargs},
                )
                async for m in after_iter:
                    scanned += 1
                    if isinstance(m, types.MessageEmpty) or message_peer_id(m) != cid:
                        continue
                    if scoped_topics is not None and not _msg_in_topics(m, scoped_topics, is_forum=is_forum):
                        continue
                    if effective_topic is not None and not _msg_in_topics(
                        m, {effective_topic}, is_forum=is_forum
                    ):
                        continue
                    if not _matches_from_user(m, from_uid):
                        continue
                    by_id[int(m.id)] = m
                    after_collected += 1
                    if after_collected >= ctx_n:
                        break

            raw_messages = [by_id[mid] for mid in sorted(by_id)]

        elif short_circuit_empty:
            extra_meta["order"] = "asc" if bool(reverse) else "desc"

        else:
            eff_reverse = (
                bool(eff_after_id is not None and before_id is None) if reverse is None else bool(reverse)
            )
            raw_messages, scanned, truncated, sender_map, order_str = await _run_history_query(
                eff_after_id, effective_limit, eff_reverse
            )
            # If manually marked unread (`unread_mark=True`) and `id > read_inbox_max_id` yielded 0
            # messages (no explicit caller `after_id`), return the last N newest messages for context.
            if (
                unread_only
                and unread_state.unread_mark
                and not raw_messages
                and not unread_mark_fallback
                and caller_after_id is None
            ):
                fallback_reverse = False if reverse is None else bool(reverse)
                fb_raw, fb_scanned, fb_truncated, fb_senders, fb_order = await _run_history_query(
                    None, limit, fallback_reverse
                )
                raw_messages = fb_raw
                scanned += fb_scanned
                truncated = fb_truncated
                sender_map.update(fb_senders)
                order_str = fb_order
                extra_meta["unread_mark_fallback"] = True
            extra_meta["order"] = order_str

        inc_reactions = "reactions" in includes
        inc_buttons = "buttons" in includes
        serialized: list[dict[str, Any]] = []
        for m in raw_messages:
            sender_obj = getattr(m, "sender", None)
            if sender_obj is None and sender_map:
                from_eid = entity_id(getattr(m, "from_id", None))
                if from_eid is not None:
                    sender_obj = sender_map.get(from_eid)
            serialized.append(
                serialize_message(
                    m,
                    chat_id=cid,
                    chat_username=uname,
                    is_forum=is_forum,
                    sender=sender_obj,
                    include_reactions=inc_reactions or sync_to_db,
                    include_buttons=inc_buttons,
                    sender_map=sender_map or None,
                )
            )

        # Attach cached voice/audio/video_note transcripts from SQLite mirror (zero API cost).
        if (
            ctx.mirror is not None
            and hasattr(ctx.mirror, "get_transcript")
            and cid is not None
            and serialized
        ):
            audio_items = [
                (item, media_source_id(message))
                for item, message in zip(serialized, raw_messages, strict=True)
                if isinstance(item.get("media"), dict) and item["media"].get("type") in _AUDIO_MEDIA_TYPES
            ]
            if audio_items:

                def _load_cached_transcripts() -> dict[int, str]:
                    found: dict[int, str] = {}
                    for item, source in audio_items:
                        cached = safe_mirror_call(ctx.mirror, "get_transcript", label, cid, item["id"])
                        if (
                            isinstance(cached, dict)
                            and cached.get("text")
                            and cached.get("source_id") in (None, source)
                        ):
                            found[item["id"]] = str(cached["text"])
                    return found

                transcript_map = await asyncio.to_thread(_load_cached_transcripts)
                for item, _ in audio_items:
                    if item["id"] in transcript_map:
                        item["transcript"] = transcript_map[item["id"]]

        await add_details(ctx, label, client, entity, serialized, sender_map, includes, extra_meta)

    except Exception as exc:
        raise unwrap_error(exc, account=label, category="history", floodgate=ctx.floodgate) from exc

    if sync_to_db and kind_norm != "scheduled":
        if cid is not None and entity is not None:
            await _sync_chats_to_mirror(ctx.mirror, label, [serialize_chat(entity)])
        if serialized:
            await _sync_messages_to_mirror(
                ctx.mirror, label, serialized, force_pinned=(kind_norm == "pinned")
            )
        if cid is not None and ctx.mirror is not None and hasattr(ctx.mirror, "update_chat_coverage"):
            is_full_complete = (
                kind_norm == "normal"
                and not unread_only
                and ids is None
                and around_id is None
                and eff_after_id is None
                and before_id is None
                and not query
                and from_dt is None
                and to_dt is None
                and from_uid is None
                and topic_id is None
                and scoped_topics is None
                and not truncated
                and scanned == len(serialized)
            )
            await asyncio.to_thread(
                safe_mirror_call,
                ctx.mirror,
                "update_chat_coverage",
                label,
                cid,
                history_complete=True if is_full_complete else None,
                backfill_msg_id=max((m["id"] for m in serialized), default=None)
                if is_full_complete
                else None,
            )

    if not inc_reactions:
        for message in serialized:
            message.pop("reactions", None)
            message.pop("recent_reactions", None)
    return _SingleChatResult(
        account=label,
        chat_id=cid,
        chat_title=ctitle,
        messages=serialized,
        scanned=scanned,
        truncated=truncated,
        rate_limit=rl,
        extra_meta=extra_meta,
        read_inbox_max_id=unread_state.read_inbox_max_id,
        unread_mark=unread_state.unread_mark,
    )


@dataclass(slots=True)
class _BatchChatSpec:
    raw_ref: Any
    chat: int | str
    account: str | None
    after_id: int | None
    topic_id: int | None


def _known_account_labels(ctx: AppContext) -> set[str]:
    labels = {acc.label for acc in ctx.config.accounts if getattr(acc, "label", None)}
    iter_ready = getattr(ctx.pool, "iter_ready_runtimes", None)
    if callable(iter_ready):
        try:
            for rt in iter_ready():
                lbl = getattr(rt, "label", None)
                if lbl:
                    labels.add(str(lbl))
        except Exception:
            pass
    pool_label = getattr(ctx.pool, "label", None)
    if isinstance(pool_label, str) and pool_label:
        labels.add(pool_label)
    return labels


def _parse_chat_spec(
    entry: Any,
    *,
    default_account: str | None,
    default_after_id: int | None,
    default_topic_id: int | None,
    known_accounts: set[str],
) -> _BatchChatSpec:
    if isinstance(entry, dict):
        chat_val = entry.get("chat")
        if chat_val is None or (isinstance(chat_val, str) and not chat_val.strip()):
            chat_val = entry.get("chat_id") if entry.get("chat_id") is not None else entry.get("id")
        if chat_val is None or (isinstance(chat_val, str) and not chat_val.strip()):
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "Each dict entry in chats must include a non-empty 'chat' (or 'chat_id').",
            )
        if not isinstance(chat_val, (int, str)) or isinstance(chat_val, bool):
            raise TgMcpError("INVALID_ARGUMENT", f"Invalid chat target in chats entry: {chat_val!r}")
        acc_val = entry.get("account", default_account)
        if acc_val is not None and not isinstance(acc_val, str):
            raise TgMcpError("INVALID_ARGUMENT", f"Invalid account in chats entry: {acc_val!r}")
        aid_raw = entry.get("after_id", default_after_id)
        tid_raw = entry.get("topic_id", default_topic_id)
        return _BatchChatSpec(
            raw_ref=chat_val,
            chat=chat_val,
            account=acc_val,
            after_id=int(aid_raw) if aid_raw is not None else None,
            topic_id=int(tid_raw) if tid_raw is not None else None,
        )

    if isinstance(entry, int) and not isinstance(entry, bool):
        return _BatchChatSpec(
            raw_ref=entry,
            chat=entry,
            account=default_account,
            after_id=default_after_id,
            topic_id=default_topic_id,
        )

    if isinstance(entry, str):
        text = entry.strip()
        if not text:
            raise TgMcpError("INVALID_ARGUMENT", "Chat entry in chats must not be empty.")
        acc_val = default_account
        chat_part = text
        if ":" in text:
            prefix, rest = text.split(":", 1)
            if prefix in known_accounts and rest.strip():
                acc_val = prefix
                chat_part = rest.strip()
        parsed_chat: int | str = int(chat_part) if chat_part.lstrip("-").isdigit() else chat_part
        return _BatchChatSpec(
            raw_ref=entry,
            chat=parsed_chat,
            account=acc_val,
            after_id=default_after_id,
            topic_id=default_topic_id,
        )

    raise TgMcpError("INVALID_ARGUMENT", f"Unsupported entry in chats: {entry!r}")


def _build_batch_specs(
    ctx: AppContext,
    *,
    chats: Sequence[int | str | dict[str, Any]] | None,
    after_map: Mapping[str, int] | None,
    default_account: str | None,
    default_after_id: int | None,
    default_topic_id: int | None,
) -> list[_BatchChatSpec]:
    known_accounts = _known_account_labels(ctx)
    specs: list[_BatchChatSpec] = []

    if chats is not None:
        if isinstance(chats, (str, bytes)) or not isinstance(chats, Sequence):
            raise TgMcpError("INVALID_ARGUMENT", "'chats' must be a list of chat IDs, usernames, or dicts.")
        for entry in chats:
            spec = _parse_chat_spec(
                entry,
                default_account=default_account,
                default_after_id=default_after_id,
                default_topic_id=default_topic_id,
                known_accounts=known_accounts,
            )
            if spec.after_id is None and after_map:
                spec.after_id = _lookup_after_map(
                    after_map,
                    raw_ref=spec.raw_ref,
                    chat_id=spec.chat if isinstance(spec.chat, int) else None,
                    username=spec.chat if isinstance(spec.chat, str) else None,
                    account=spec.account,
                )
            specs.append(spec)
    elif after_map is not None:
        if not isinstance(after_map, Mapping):
            raise TgMcpError("INVALID_ARGUMENT", "'after_map' must be a mapping of chat -> after_id.")
        for raw_key, raw_aid in after_map.items():
            if raw_aid is None or isinstance(raw_aid, bool):
                raise TgMcpError("INVALID_ARGUMENT", f"Invalid after_id for '{raw_key}': {raw_aid!r}")
            spec = _parse_chat_spec(
                str(raw_key),
                default_account=default_account,
                default_after_id=int(raw_aid),
                default_topic_id=default_topic_id,
                known_accounts=known_accounts,
            )
            specs.append(spec)

    return specs


async def tg_messages_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    chat: int | str | None = None,
    chats: Sequence[int | str | dict[str, Any]] | None = None,
    after_map: Mapping[str, int] | None = None,
    unread_only: bool = False,
    account: str | None = None,
    topic_id: int | None = None,
    ids: list[int] | None = None,
    after_id: int | None = None,
    before_id: int | None = None,
    around_id: int | None = None,
    context_size: int = 5,
    query: str | None = None,
    from_user: int | str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    kind: str = "normal",
    comments_of: int | None = None,
    saved_peer: int | str | None = None,
    saved_tag: str | None = None,
    include: list[str] | None = None,
    reverse: bool | None = None,
    limit: int = 30,
    sync_to_db: bool = True,
) -> str:
    require_tool_enabled(ctx.config.security, "messages")
    kind_norm = (kind or "normal").strip().lower()
    if kind_norm not in _MESSAGE_KIND_FILTERS:
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Unsupported kind '{kind}'. Use one of: {', '.join(sorted(_MESSAGE_KIND_FILTERS))}.",
        )

    is_batch = chats is not None or after_map is not None
    if chat is not None and is_batch:
        raise TgMcpError("INVALID_ARGUMENT", "Pass either 'chat' or 'chats'/'after_map', not both.")
    if chat is None and not is_batch and kind_norm != "calls":
        raise TgMcpError("INVALID_ARGUMENT", "Provide 'chat', 'chats', or 'after_map'.")

    includes = _norm_include(include, valid=_VALID_MESSAGES_INCLUDES)
    from_dt = _parse_date_bound(from_date, end_of_day=False) if from_date else None
    to_dt = _parse_date_bound(to_date, end_of_day=True) if to_date else None
    limit = max(1, min(int(limit), 200))

    saved = saved_peer is not None or saved_tag is not None
    if kind_norm == "calls" or comments_of is not None or saved:
        if (
            is_batch
            or _is_all_accounts(account)
            or topic_id is not None
            or ids is not None
            or around_id is not None
            or unread_only
            or query
            or from_user is not None
            or reverse
            or (kind_norm != "normal" and (comments_of is not None or saved))
            or (comments_of is not None and saved)
            or (kind_norm == "calls" and includes)
        ):
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "Use one account and one history mode with limit, before_id, after_id or dates. Calls do not support include.",
            )
        return await special_history(
            ctx,
            timer=timer,
            account=account,
            chat=chat,
            calls=kind_norm == "calls",
            comments_of=comments_of,
            saved_peer=saved_peer,
            saved_tag=saved_tag,
            limit=limit,
            before_id=before_id,
            after_id=after_id,
            from_dt=from_dt,
            to_dt=to_dt,
            includes=includes,
            sync_to_db=sync_to_db,
        )

    # --- Batch mode (`chats` or `after_map`) ---
    if is_batch:
        specs = _build_batch_specs(
            ctx,
            chats=chats,
            after_map=after_map,
            default_account=account,
            default_after_id=after_id,
            default_topic_id=topic_id,
        )
        per_chat_limit = max(1, min(limit, _MAX_BATCH_PER_CHAT_LIMIT))
        batch_truncated = False
        extra_meta: dict[str, Any] = {}
        if len(specs) > _MAX_BATCH_CHATS:
            extra_meta["capped_from"] = len(specs)
            specs = specs[:_MAX_BATCH_CHATS]
            batch_truncated = True

        batch_chats: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        total_scanned = 0
        total_messages = 0
        last_rl: RateLimitSnapshot | None = None
        touched_accounts: set[str] = set()

        for idx, spec in enumerate(specs):
            if batch_chats and timer.timeout_sec is not None and timer.timeout_sec > 0:
                remaining_sec = timer.timeout_sec - (time.monotonic() - timer.started_monotonic)
                if remaining_sec < 2.0:
                    batch_truncated = True
                    extra_meta["stopped_reason"] = "timeout_budget"
                    extra_meta["skipped_timeout"] = [s.raw_ref for s in specs[idx:]]
                    break

            if _is_all_accounts(spec.account):
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "In batch mode with account='all', each entry in chats must specify a concrete 'account'.",
                )

            eff_label: str | None = spec.account
            try:
                eff_label, client, _ = await acquire_client(ctx, spec.account)
                touched_accounts.add(eff_label)
                res = await _fetch_single_chat_messages(
                    ctx,
                    label=eff_label,
                    client=client,
                    chat=spec.chat,
                    topic_id=spec.topic_id,
                    ids=ids,
                    after_id=spec.after_id,
                    before_id=before_id,
                    around_id=around_id,
                    context_size=context_size,
                    query=query,
                    from_user=from_user,
                    from_dt=from_dt,
                    to_dt=to_dt,
                    kind_norm=kind_norm,
                    includes=includes,
                    reverse=reverse,
                    limit=per_chat_limit,
                    sync_to_db=sync_to_db,
                    unread_only=unread_only,
                    after_map_fallback=after_map,
                    raw_ref=spec.raw_ref,
                )
            except TgMcpError as exc:
                if exc.code in _RATE_LIMIT_CODES:
                    batch_truncated = True
                    extra_meta["skipped_rate_limited"] = [s.raw_ref for s in specs[idx:]]
                    if exc.retry_after_sec is not None:
                        extra_meta["retry_after_sec"] = round(float(exc.retry_after_sec), 2)
                    break
                errors.append(
                    {
                        "chat": spec.raw_ref,
                        "account": eff_label,
                        "code": exc.code,
                        "message": exc.message,
                    }
                )
                continue
            except Exception as exc:
                wrapped = unwrap_error(exc, account=eff_label, category="history", floodgate=ctx.floodgate)
                if wrapped.code in _RATE_LIMIT_CODES:
                    batch_truncated = True
                    extra_meta["skipped_rate_limited"] = [s.raw_ref for s in specs[idx:]]
                    if wrapped.retry_after_sec is not None:
                        extra_meta["retry_after_sec"] = round(float(wrapped.retry_after_sec), 2)
                    break
                errors.append(
                    {
                        "chat": spec.raw_ref,
                        "account": eff_label,
                        "code": wrapped.code,
                        "message": wrapped.message,
                    }
                )
                continue

            entry_out: dict[str, Any] = {
                "account": res.account,
                "chat_id": res.chat_id,
                "chat_title": res.chat_title,
                "messages": res.messages,
                "count": len(res.messages),
            }
            if spec.topic_id is not None:
                entry_out["topic_id"] = spec.topic_id
            if res.truncated:
                entry_out["truncated"] = True
                batch_truncated = True
            if unread_only:
                if res.read_inbox_max_id is not None:
                    entry_out["read_inbox_max_id"] = res.read_inbox_max_id
                if res.unread_mark:
                    entry_out["unread_mark"] = True

            batch_chats.append(entry_out)
            total_scanned += res.scanned
            total_messages += len(res.messages)
            last_rl = res.rate_limit

        extra_meta["chats_returned"] = len(batch_chats)
        if len(touched_accounts) == 1:
            meta_account: str | None = next(iter(touched_accounts))
        elif len(touched_accounts) > 1:
            meta_account = "all"
        else:
            meta_account = account

        return ok_response(
            {"chats": batch_chats, "errors": errors},
            timer=timer,
            account=meta_account,
            returned=total_messages,
            scanned=total_scanned,
            truncated=batch_truncated,
            rate_limit=last_rl,
            extra_meta=extra_meta or None,
        )

    assert chat is not None

    # --- Multi-account single-chat mode (`account="all"` / `"*"`) ---
    if _is_all_accounts(account):
        runtimes = await _get_ready_runtimes(ctx)

        async def _run_one(acc_label: str, acc_client: Any) -> _SingleChatResult:
            return await _fetch_single_chat_messages(
                ctx,
                label=acc_label,
                client=acc_client,
                chat=chat,
                topic_id=topic_id,
                ids=ids,
                after_id=after_id,
                before_id=before_id,
                around_id=around_id,
                context_size=context_size,
                query=query,
                from_user=from_user,
                from_dt=from_dt,
                to_dt=to_dt,
                kind_norm=kind_norm,
                includes=includes,
                reverse=reverse,
                limit=limit,
                sync_to_db=sync_to_db,
                unread_only=unread_only,
            )

        outcomes = await asyncio.gather(
            *(_run_one(lbl, cl) for lbl, cl, _ in runtimes),
            return_exceptions=True,
        )

        merged_messages: list[dict[str, Any]] = []
        matched_accounts: list[dict[str, Any]] = []
        skipped_accounts: list[str] = []
        account_errors: dict[str, str] = {}
        first_error: Exception | None = None
        first_not_found: Exception | None = None
        retry_after_max: float | None = None
        total_scanned = 0
        any_truncated = False
        first_cid: int | None = None
        succeeded = 0

        for (acc_label, _, _), outcome in zip(runtimes, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                if isinstance(outcome, TgMcpError) and outcome.code in {
                    "CHAT_ACCESS_DENIED",
                    "TOPIC_ACCESS_DENIED",
                }:
                    raise outcome
                if isinstance(outcome, TgMcpError) and outcome.code in _NOT_FOUND_CODES:
                    skipped_accounts.append(acc_label)
                    if first_not_found is None:
                        first_not_found = outcome
                    continue
                if isinstance(outcome, TgMcpError) and outcome.code in _RATE_LIMIT_CODES:
                    any_truncated = True
                    if outcome.retry_after_sec is not None:
                        retry_after_max = max(retry_after_max or 0.0, float(outcome.retry_after_sec))
                if first_error is None:
                    first_error = outcome
                account_errors[acc_label] = (
                    outcome.code if isinstance(outcome, TgMcpError) else type(outcome).__name__
                )
                continue

            succeeded += 1
            if first_cid is None:
                first_cid = outcome.chat_id
            total_scanned += outcome.scanned
            if outcome.truncated:
                any_truncated = True
            matched_accounts.append(
                {
                    "account": acc_label,
                    "chat_id": outcome.chat_id,
                    "chat_title": outcome.chat_title,
                    "count": len(outcome.messages),
                }
            )
            for msg_dict in outcome.messages:
                tagged = dict(msg_dict)
                tagged["account"] = acc_label
                merged_messages.append(tagged)

        if succeeded == 0:
            if first_error is not None:
                raise first_error
            if first_not_found is not None:
                raise first_not_found
            raise TgMcpError("NOT_FOUND", f"Chat '{chat}' was not found on any ready account.")

        eff_asc = bool(around_id is not None) or (
            bool(after_id is not None and before_id is None) if reverse is None else bool(reverse)
        )
        merged_messages.sort(
            key=lambda m: (str(m.get("date") or ""), int(m.get("id") or 0)),
            reverse=not eff_asc,
        )
        if len(merged_messages) > limit:
            any_truncated = True
            merged_messages = merged_messages[:limit]

        extra_meta_all: dict[str, Any] = {"order": "asc" if eff_asc else "desc"}
        if skipped_accounts:
            extra_meta_all["skipped_accounts"] = skipped_accounts
        if account_errors:
            extra_meta_all["account_errors"] = account_errors
        if retry_after_max is not None:
            extra_meta_all["retry_after_sec"] = round(retry_after_max, 2)

        return ok_response(
            {"chat_id": first_cid, "accounts": matched_accounts, "messages": merged_messages},
            timer=timer,
            account="all",
            returned=len(merged_messages),
            scanned=total_scanned,
            truncated=any_truncated,
            extra_meta=extra_meta_all,
        )

    # --- Standard single-chat mode ---
    label, client, _ = await acquire_client(ctx, account)
    res = await _fetch_single_chat_messages(
        ctx,
        label=label,
        client=client,
        chat=chat,
        topic_id=topic_id,
        ids=ids,
        after_id=after_id,
        before_id=before_id,
        around_id=around_id,
        context_size=context_size,
        query=query,
        from_user=from_user,
        from_dt=from_dt,
        to_dt=to_dt,
        kind_norm=kind_norm,
        includes=includes,
        reverse=reverse,
        limit=limit,
        sync_to_db=sync_to_db,
        unread_only=unread_only,
    )
    return ok_response(
        {"chat_id": res.chat_id, "messages": res.messages},
        timer=timer,
        account=res.account,
        returned=len(res.messages),
        scanned=res.scanned,
        truncated=res.truncated,
        rate_limit=res.rate_limit,
        extra_meta=res.extra_meta or None,
    )
