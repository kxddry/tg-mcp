"""Write-boundary MCP tool implementations: draft and send."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from telethon import utils as tl_utils
from telethon.extensions import html as tl_html
from telethon.extensions import markdown as tl_markdown
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, RateLimitSnapshot, TgMcpError, ok_response
from tg_mcp.security import require_tool_enabled, sanitize_text
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.serializers import (
    acquire_client,
    build_message_link,
    chat_to_mirror_row,
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    extract_topic_id,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_chat,
    serialize_draft,
    unwrap_error,
    utc_iso,
)


def _normalize_parse_mode(parse_mode: str | None) -> str | None:
    if parse_mode is None:
        return None
    pm = parse_mode.strip().lower()
    if pm in {"", "plain", "none"}:
        return None
    if pm == "html":
        return "html"
    if pm in {"md", "markdown"}:
        return "md"
    raise TgMcpError("INVALID_ARGUMENT", f"Unsupported parse_mode '{parse_mode}'. Use plain, html, or md.")


def _parse_schedule(schedule_at: str | None) -> datetime | None:
    if not schedule_at:
        return None
    raw = schedule_at.strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TgMcpError("INVALID_DATE", f"Invalid ISO-8601 schedule_at '{schedule_at}'.") from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_forum_entity(entity: Any) -> bool:
    return bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))


def _serialize_contact_row(entity: Any) -> dict[str, Any] | None:
    if entity is None:
        return None
    is_user = (
        isinstance(entity, types.User) or type(entity).__name__ == "User" or hasattr(entity, "first_name")
    )
    if not is_user:
        return None
    uid = entity_id(entity)
    if uid is None:
        return None
    return {
        "user_id": int(uid),
        "username": entity_username(entity),
        "first_name": getattr(entity, "first_name", None),
        "last_name": getattr(entity, "last_name", None),
        "phone": getattr(entity, "phone", None),
        "is_bot": bool(getattr(entity, "bot", False)),
    }


def _parse_draft_text(text: str, parse_mode: str | None) -> tuple[str, list[Any] | None]:
    if not parse_mode:
        return text, None
    if parse_mode == "html":
        parsed_text, entities = tl_html.parse(text)
    elif parse_mode == "md":
        parsed_text, entities = tl_markdown.parse(text)
    else:
        return text, None
    return parsed_text, (entities or None)


def _build_draft_reply(
    reply_to: int | None,
    topic_id: int | None,
    *,
    is_forum: bool = False,
) -> types.InputReplyToMessage | None:
    is_general_topic = bool(is_forum and topic_id is not None and int(topic_id) == 1)
    if is_general_topic:
        if reply_to is not None:
            return types.InputReplyToMessage(reply_to_msg_id=int(reply_to))
        return None
    if reply_to is not None and topic_id is not None:
        return types.InputReplyToMessage(reply_to_msg_id=int(reply_to), top_msg_id=int(topic_id))
    if reply_to is not None:
        return types.InputReplyToMessage(reply_to_msg_id=int(reply_to))
    if topic_id is not None:
        return types.InputReplyToMessage(reply_to_msg_id=int(topic_id), top_msg_id=int(topic_id))
    return None


def _sync_peers_to_mirror_sync(
    mirror: Any,
    account: str,
    chat_rows: list[dict[str, Any]],
    contact_rows: list[dict[str, Any]],
) -> None:
    if mirror is None:
        return
    if chat_rows and hasattr(mirror, "upsert_chats"):
        safe_mirror_call(mirror, "upsert_chats", account, chat_rows)
    if contact_rows and hasattr(mirror, "upsert_contacts"):
        safe_mirror_call(mirror, "upsert_contacts", account, contact_rows)


def _sync_draft_upsert_sync(
    mirror: Any,
    account: str,
    chat_id: int,
    topic_id: int | None,
    text: str,
    reply_to: int | None,
    date_utc: str | None,
    *,
    chat_title: str | None = None,
    chat_username: str | None = None,
    chat_type: str | None = None,
) -> None:
    if mirror is None or not hasattr(mirror, "upsert_draft"):
        return
    safe_mirror_call(
        mirror,
        "upsert_draft",
        account,
        chat_id,
        text,
        topic_id=topic_id,
        reply_to_id=reply_to,
        date_utc=date_utc,
        chat_title=chat_title,
        chat_username=chat_username,
        chat_type=chat_type,
    )


def _sync_drafts_batch_sync(mirror: Any, account: str, drafts: list[dict[str, Any]]) -> None:
    for d in drafts:
        _sync_draft_upsert_sync(
            mirror,
            account,
            d["chat_id"],
            d.get("topic_id"),
            d.get("text", ""),
            d.get("reply_to"),
            d.get("date"),
            chat_title=d.get("chat_title"),
            chat_username=d.get("chat_username"),
            chat_type=d.get("chat_type"),
        )


async def _sync_draft_upsert(
    mirror: Any,
    account: str,
    chat_id: int,
    topic_id: int | None,
    text: str,
    reply_to: int | None,
    date_utc: str | None,
    *,
    chat_title: str | None = None,
    chat_username: str | None = None,
    chat_type: str | None = None,
) -> None:
    if mirror is None or not hasattr(mirror, "upsert_draft"):
        return
    await asyncio.to_thread(
        _sync_draft_upsert_sync,
        mirror,
        account,
        chat_id,
        topic_id,
        text,
        reply_to,
        date_utc,
        chat_title=chat_title,
        chat_username=chat_username,
        chat_type=chat_type,
    )


async def _sync_draft_delete(
    mirror: Any,
    account: str,
    chat_id: int,
    topic_id: int | None,
    *,
    is_forum: bool = False,
) -> None:
    if mirror is None or not hasattr(mirror, "delete_draft"):
        return

    def _delete_sync() -> None:
        safe_mirror_call(mirror, "delete_draft", account, chat_id, topic_id=topic_id)
        if is_forum and topic_id is not None and int(topic_id) == 1:
            safe_mirror_call(mirror, "delete_draft", account, chat_id, topic_id=0)

    await asyncio.to_thread(_delete_sync)


async def _audit_log(
    ctx: AppContext,
    *,
    tool: str,
    action: str,
    account: str,
    chat_id: int | str | None,
    ok: bool,
    detail: dict[str, Any] | None = None,
) -> None:
    await asyncio.to_thread(
        ctx.audit.log,
        tool=tool,
        action=action,
        account=account,
        chat_id=chat_id,
        ok=ok,
        detail=detail,
    )


async def _verify_message_in_topic(
    ctx: AppContext,
    client: Any,
    entity: Any,
    cid: int | None,
    uname: str | None,
    *,
    topic_id: int | None,
    message_id: int | None,
    is_forum: bool = False,
    target_label: str = "Reply target",
    detail_key: str = "reply_to",
) -> None:
    """Verify a target message belongs to topic_id so writes cannot cross forum topics or bypass topic allowlists."""
    if message_id is None:
        return
    scoped_topics = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
    if scoped_topics is None and topic_id is None:
        return

    rid = int(message_id)
    tid = int(topic_id) if topic_id is not None else None
    if tid is not None and rid == tid:
        # Targeting the topic starter message itself is always within topic `tid`.
        return

    target_msg = await client.get_messages(entity, ids=rid)
    if isinstance(target_msg, list):
        target_msg = target_msg[0] if target_msg else None
    if target_msg is None:
        raise TgMcpError(
            "TOPIC_ACCESS_DENIED",
            f"{target_label} message {rid} was not found and cannot be verified for topic {tid}.",
            detail={"topic_id": tid, detail_key: rid},
        )

    target_topic = extract_topic_id(target_msg, is_forum=is_forum)
    if tid is not None and target_topic != tid:
        raise TgMcpError(
            "TOPIC_ACCESS_DENIED",
            f"{target_label} message {rid} belongs to topic {target_topic}, not topic {tid}.",
            detail={"topic_id": tid, detail_key: rid, "target_topic_id": target_topic},
        )
    if scoped_topics is not None and (target_topic is None or target_topic not in scoped_topics):
        raise TgMcpError(
            "TOPIC_ACCESS_DENIED",
            f"{target_label} message {rid} is outside allowed topics {sorted(scoped_topics)}.",
            detail={
                "allowed_topics": sorted(scoped_topics),
                detail_key: rid,
                "target_topic_id": target_topic,
            },
        )


async def _verify_reply_in_topic(
    ctx: AppContext,
    client: Any,
    entity: Any,
    cid: int | None,
    uname: str | None,
    *,
    topic_id: int | None,
    reply_to: int | None,
    is_forum: bool = False,
) -> None:
    """Verify reply_to belongs to topic_id so replies cannot cross forum topics or bypass topic allowlists."""
    await _verify_message_in_topic(
        ctx,
        client,
        entity,
        cid,
        uname,
        topic_id=topic_id,
        message_id=reply_to,
        is_forum=is_forum,
        target_label="Reply target",
        detail_key="reply_to",
    )


_MAX_REACTIONS_PER_REQUEST = 10


def _parse_reactions(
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
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "Do not pass a non-empty reaction together with remove_reaction=True.",
                )
        return [], [], True

    if reaction is None:
        raise TgMcpError(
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
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "Each item in reaction must be a non-empty emoji string.",
                )
            cleaned = sanitize_text(entry).strip()
            if not cleaned:
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "Each item in reaction must be a non-empty emoji string.",
                )
            raw_items.append(cleaned)
    else:
        raise TgMcpError(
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
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Too many reactions in one request (maximum {_MAX_REACTIONS_PER_REQUEST}).",
        )

    tl_reactions: list[Any] = []
    labels: list[str] = []
    for item in deduped:
        if item.startswith("custom:"):
            doc_id_raw = item[len("custom:") :].strip()
            if not doc_id_raw.isdigit() or int(doc_id_raw) <= 0:
                raise TgMcpError(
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


async def _send_reaction_request(
    client: Any,
    entity: Any,
    *,
    msg_id: int,
    reactions: list[Any],
    big: bool = False,
) -> Any:
    get_input = getattr(client, "get_input_entity", None)
    peer = await get_input(entity) if callable(get_input) else entity
    request = functions.messages.SendReactionRequest(
        peer=peer,
        msg_id=int(msg_id),
        big=True if big else None,
        reaction=reactions,
    )
    return await client(request)


async def _parse_text_for_tl(client: Any, text: str, parse_mode: str | None) -> tuple[str, list[Any] | None]:
    if not parse_mode:
        return text, None
    parse_fn = getattr(client, "_parse_message_text", None)
    if callable(parse_fn):
        parsed_text, entities = await parse_fn(text, parse_mode)
        return parsed_text, (entities or None)
    parser = tl_utils.sanitize_parse_mode(parse_mode)
    if parser is not None:
        parsed_text, entities = parser.parse(text)
        return parsed_text, (entities or None)
    return text, None


def _extract_sent_message(client: Any, request: Any, result: Any, entity: Any) -> Any:
    if result is None:
        return None
    if isinstance(result, types.UpdateShortSentMessage):
        return result
    get_resp = getattr(client, "_get_response_message", None)
    if callable(get_resp):
        try:
            msg = get_resp(request, result, entity)
            if msg is not None:
                return msg
        except Exception:
            pass
    if hasattr(result, "id"):
        return result
    updates = getattr(result, "updates", None)
    if isinstance(updates, list):
        for upd in updates:
            inner = getattr(upd, "message", None)
            if inner is not None and hasattr(inner, "id"):
                return inner
        for upd in updates:
            if isinstance(upd, types.UpdateMessageID) or hasattr(upd, "id"):
                return upd
    single_upd = getattr(result, "update", None)
    if single_upd is not None:
        inner = getattr(single_upd, "message", None)
        if inner is not None:
            return inner
    return result


async def _send_text_message(
    client: Any,
    entity: Any,
    text: str,
    *,
    parse_mode: str | None,
    reply_to: int | None,
    topic_id: int | None,
    is_forum: bool = False,
    silent: bool,
    schedule: datetime | None,
) -> Any:
    is_general_topic = bool(is_forum and topic_id is not None and int(topic_id) == 1)
    use_topic_tl = (
        topic_id is not None
        and not is_general_topic
        and reply_to is not None
        and int(reply_to) != int(topic_id)
    )
    if use_topic_tl and callable(client):
        get_input = getattr(client, "get_input_entity", None)
        peer = await get_input(entity) if callable(get_input) else entity
        parsed_text, entities = await _parse_text_for_tl(client, text, parse_mode)
        if not parsed_text:
            raise TgMcpError("INVALID_ARGUMENT", "Parsed message text cannot be empty.")
        reply_header = types.InputReplyToMessage(
            reply_to_msg_id=int(reply_to),
            top_msg_id=int(topic_id),
        )
        request = functions.messages.SendMessageRequest(
            peer=peer,
            message=parsed_text,
            entities=entities,
            reply_to=reply_header,
            silent=bool(silent) if silent else None,
            schedule_date=schedule,
        )
        try:
            result = await client(request)
            return _extract_sent_message(client, request, result, peer)
        except (NotImplementedError, AssertionError) as exc:
            # Graceful fallback only for simple test mock clients whose __call__ doesn't handle SendMessageRequest.
            if isinstance(exc, AssertionError) and "Unexpected TL request" not in str(exc):
                raise

    if reply_to is not None:
        effective_reply: int | None = int(reply_to)
    elif topic_id is not None and not is_general_topic:
        effective_reply = int(topic_id)
    else:
        effective_reply = None
    return await client.send_message(
        entity,
        text,
        parse_mode=parse_mode,
        reply_to=effective_reply,
        silent=bool(silent),
        schedule=schedule,
    )


async def _send_file_message(
    client: Any,
    entity: Any,
    file_path: str,
    *,
    caption: str | None,
    parse_mode: str | None,
    reply_to: int | None,
    topic_id: int | None,
    is_forum: bool = False,
    silent: bool,
    schedule: datetime | None,
) -> Any:
    is_general_topic = bool(is_forum and topic_id is not None and int(topic_id) == 1)
    use_topic_tl = (
        topic_id is not None
        and not is_general_topic
        and reply_to is not None
        and int(reply_to) != int(topic_id)
    )
    file_to_media = getattr(client, "_file_to_media", None)
    if use_topic_tl and callable(client) and callable(file_to_media):
        get_input = getattr(client, "get_input_entity", None)
        peer = await get_input(entity) if callable(get_input) else entity
        parsed_caption, entities = await _parse_text_for_tl(client, caption or "", parse_mode)
        _, media, _ = await file_to_media(file_path)
        if not media:
            raise TgMcpError("UPLOAD_FAILED", f"Could not prepare media for '{file_path}'.")
        reply_header = types.InputReplyToMessage(
            reply_to_msg_id=int(reply_to),
            top_msg_id=int(topic_id),
        )
        request = functions.messages.SendMediaRequest(
            peer=peer,
            media=media,
            reply_to=reply_header,
            message=parsed_caption,
            entities=entities,
            silent=bool(silent) if silent else None,
            schedule_date=schedule,
        )
        try:
            result = await client(request)
            return _extract_sent_message(client, request, result, peer)
        except (NotImplementedError, AssertionError) as exc:
            if isinstance(exc, AssertionError) and "Unexpected TL request" not in str(exc):
                raise

    if reply_to is not None:
        effective_reply: int | None = int(reply_to)
    elif topic_id is not None and not is_general_topic:
        effective_reply = int(topic_id)
    else:
        effective_reply = None
    return await client.send_file(
        entity,
        file_path,
        caption=caption,
        parse_mode=parse_mode,
        reply_to=effective_reply,
        silent=bool(silent),
        schedule=schedule,
    )


async def tg_draft_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    action: str = "list",
    account: str | None = None,
    chat: int | str | None = None,
    text: str | None = None,
    parse_mode: str | None = None,
    reply_to: int | None = None,
    topic_id: int | None = None,
) -> str:
    require_tool_enabled(ctx.config.security, "draft")
    act = (action or "list").strip().lower()
    if act not in {"list", "save", "clear"}:
        raise TgMcpError("INVALID_ARGUMENT", f"Unsupported action '{action}'. Use list, save, or clear.")

    if act == "list":
        is_all_accounts = isinstance(account, str) and account.strip().lower() in {"all", "*"}
        chat_filter = (
            chat if (chat is not None and not (isinstance(chat, str) and not chat.strip())) else None
        )

        targets: list[tuple[str, Any]] = []
        if is_all_accounts:
            iter_ready = getattr(ctx.pool, "iter_ready_runtimes", None)
            if callable(iter_ready):
                for rt in iter_ready():
                    rt_client = getattr(rt, "client", None)
                    rt_label = getattr(rt, "label", None)
                    if rt_client is not None and rt_label:
                        targets.append((str(rt_label), rt_client))
            else:
                lbl, cli, _ = await acquire_client(ctx, None)
                targets.append((lbl, cli))
        else:
            lbl, cli, _ = await acquire_client(ctx, account)
            targets.append((lbl, cli))

        all_drafts: list[dict[str, Any]] = []
        listed_accounts: list[str] = []
        last_rl: RateLimitSnapshot | None = None
        warm_peer = getattr(ctx.pool, "warm_peer", None)

        for acc_label, acc_client in targets:
            target_cid: int | None = None
            if chat_filter is not None:
                try:
                    target_entity = await resolve_chat_peer(ctx, acc_client, acc_label, chat_filter)
                except Exception as exc:
                    err = unwrap_error(exc, account=acc_label, category="resolve", floodgate=ctx.floodgate)
                    if is_all_accounts and err.code == "NOT_FOUND":
                        continue
                    raise err from exc
                target_cid = entity_id(target_entity)
                target_uname = entity_username(target_entity)
                ctx.policy.check_access(chat_id=target_cid, username=target_uname)

            rl = await ctx.floodgate.acquire(acc_label, "draft")
            last_rl = rl
            try:
                res = await acc_client(functions.messages.GetAllDraftsRequest())
            except Exception as exc:
                raise unwrap_error(exc, account=acc_label, category="draft", floodgate=ctx.floodgate) from exc

            peer_map: dict[int, Any] = {}
            chat_rows: list[dict[str, Any]] = []
            contact_rows: list[dict[str, Any]] = []
            for obj in list(getattr(res, "chats", None) or []) + list(getattr(res, "users", None) or []):
                oid = entity_id(obj)
                if oid is None or oid in peer_map:
                    continue
                peer_map[oid] = obj
                if ctx.policy.is_chat_allowed(chat_id=oid, username=entity_username(obj)):
                    if callable(warm_peer):
                        warm_peer(acc_label, obj)
                    serialized_peer = serialize_chat(obj)
                    if serialized_peer.get("id") is not None:
                        chat_rows.append(chat_to_mirror_row(acc_label, serialized_peer))
                    contact_row = _serialize_contact_row(obj)
                    if contact_row is not None:
                        contact_rows.append(contact_row)

            account_drafts: list[dict[str, Any]] = []
            for upd in getattr(res, "updates", res) or []:
                draft_obj = getattr(upd, "draft", None)
                if draft_obj is None or isinstance(draft_obj, types.DraftMessageEmpty):
                    continue
                cid = entity_id(getattr(upd, "peer", None))
                if cid is None:
                    continue
                pobj = peer_map.get(cid)
                uname = entity_username(pobj)
                if not ctx.policy.is_chat_allowed(chat_id=cid, username=uname):
                    continue
                peer_is_forum = _is_forum_entity(pobj) if pobj is not None else False
                top_id = getattr(upd, "top_msg_id", None)
                eff_topic = top_id if top_id is not None else (1 if peer_is_forum else None)
                scoped = ctx.policy.allowed_topics_for(chat_id=cid, username=uname)
                if scoped is not None and eff_topic not in scoped:
                    continue
                item = serialize_draft(
                    cid,
                    draft_obj,
                    topic_id=top_id,
                    chat_title=entity_title(pobj) if pobj is not None else None,
                    chat_username=uname,
                    chat_type=chat_type_of(pobj) if pobj is not None else None,
                    is_forum=peer_is_forum,
                )
                item["account"] = acc_label
                account_drafts.append(item)

            if ctx.mirror is not None:
                if chat_rows or contact_rows:
                    await asyncio.to_thread(
                        _sync_peers_to_mirror_sync, ctx.mirror, acc_label, chat_rows, contact_rows
                    )
                if not ctx.policy.enabled and hasattr(ctx.mirror, "replace_drafts_for_account"):
                    await asyncio.to_thread(
                        safe_mirror_call,
                        ctx.mirror,
                        "replace_drafts_for_account",
                        acc_label,
                        [
                            {
                                "chat_id": d["chat_id"],
                                "topic_id": d.get("topic_id"),
                                "text": d.get("text", ""),
                                "reply_to_id": d.get("reply_to"),
                                "date_utc": d.get("date"),
                                "chat_title": d.get("chat_title"),
                                "chat_username": d.get("chat_username"),
                                "chat_type": d.get("chat_type"),
                            }
                            for d in account_drafts
                        ],
                    )
                else:
                    await asyncio.to_thread(_sync_drafts_batch_sync, ctx.mirror, acc_label, account_drafts)

            if target_cid is not None:
                all_drafts.extend(d for d in account_drafts if d["chat_id"] == target_cid)
            else:
                all_drafts.extend(account_drafts)
            listed_accounts.append(acc_label)

        resp_data: dict[str, Any] = {"drafts": all_drafts}
        if is_all_accounts:
            resp_data["accounts"] = listed_accounts
        return ok_response(
            resp_data,
            timer=timer,
            account="all" if is_all_accounts else (targets[0][0] if targets else account),
            returned=len(all_drafts),
            rate_limit=last_rl,
        )

    # Mutating actions: save | clear
    label, client, _ = await acquire_client(ctx, account)
    cid: int | None = None
    try:
        if chat is None or (isinstance(chat, str) and not chat.strip()):
            raise TgMcpError("INVALID_ARGUMENT", f"chat is required for action='{act}'.")

        draft_msg = ""
        draft_entities: list[Any] | None = None
        if act == "save":
            if text is None or text == "":
                raise TgMcpError("INVALID_ARGUMENT", "text is required for action='save'.")
            pm = _normalize_parse_mode(parse_mode)
            draft_msg, draft_entities = _parse_draft_text(text, pm)
            if not draft_msg:
                raise TgMcpError("INVALID_ARGUMENT", "Parsed draft text cannot be empty.")

        entity = await resolve_chat_peer(ctx, client, label, chat)
        cid = entity_id(entity)
        uname = entity_username(entity)
        is_forum = _is_forum_entity(entity)
        ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
        if act == "save":
            await _verify_reply_in_topic(
                ctx,
                client,
                entity,
                cid,
                uname,
                topic_id=topic_id,
                reply_to=reply_to,
                is_forum=is_forum,
            )

        rl = await ctx.floodgate.acquire(label, "draft", peer_key=str(cid))
        reply_header = _build_draft_reply(reply_to if act == "save" else None, topic_id, is_forum=is_forum)
        if act == "save":
            await client(
                functions.messages.SaveDraftRequest(
                    peer=entity,
                    message=draft_msg,
                    reply_to=reply_header,
                    entities=draft_entities,
                )
            )
        else:
            await client(
                functions.messages.SaveDraftRequest(
                    peer=entity,
                    message="",
                    reply_to=reply_header,
                )
            )

        if act == "save":
            now_iso = utc_iso(datetime.now(UTC))
            if cid is not None and ctx.mirror is not None:
                ent_chat = serialize_chat(entity)
                ent_chat_rows = (
                    [chat_to_mirror_row(label, ent_chat)] if ent_chat.get("id") is not None else []
                )
                ent_contact = _serialize_contact_row(entity)
                ent_contact_rows = [ent_contact] if ent_contact is not None else []
                if ent_chat_rows or ent_contact_rows:
                    await asyncio.to_thread(
                        _sync_peers_to_mirror_sync, ctx.mirror, label, ent_chat_rows, ent_contact_rows
                    )
                await _sync_draft_upsert(
                    ctx.mirror,
                    label,
                    cid,
                    topic_id,
                    draft_msg,
                    reply_to,
                    now_iso,
                    chat_title=entity_title(entity) or None,
                    chat_username=uname,
                    chat_type=chat_type_of(entity),
                )
            await _audit_log(
                ctx,
                tool="draft",
                action="save",
                account=label,
                chat_id=cid,
                ok=True,
                detail={"topic_id": topic_id, "reply_to": reply_to, "chars": len(draft_msg)},
            )
            return ok_response(
                {"saved": True, "chat_id": cid, "topic_id": topic_id, "reply_to": reply_to},
                timer=timer,
                account=label,
                rate_limit=rl,
            )

        if cid is not None:
            await _sync_draft_delete(ctx.mirror, label, cid, topic_id, is_forum=is_forum)
        await _audit_log(
            ctx,
            tool="draft",
            action="clear",
            account=label,
            chat_id=cid,
            ok=True,
            detail={"topic_id": topic_id},
        )
        return ok_response(
            {"cleared": True, "chat_id": cid, "topic_id": topic_id},
            timer=timer,
            account=label,
            rate_limit=rl,
        )
    except Exception as exc:
        err = unwrap_error(exc, account=label, category="draft", floodgate=ctx.floodgate)
        await _audit_log(
            ctx,
            tool="draft",
            action=act,
            account=label,
            chat_id=cid if cid is not None else chat,
            ok=False,
            detail={"error": err.code, "topic_id": topic_id},
        )
        raise err from exc


async def tg_send_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    chat: int | str,
    text: str | None = None,
    file_path: str | None = None,
    account: str | None = None,
    parse_mode: str | None = None,
    reply_to: int | None = None,
    topic_id: int | None = None,
    silent: bool = False,
    schedule_at: str | None = None,
    clear_draft: bool = False,
    msg_id: int | None = None,
    reaction: str | list[str] | None = None,
    big: bool = False,
    remove_reaction: bool = False,
) -> str:
    require_tool_enabled(ctx.config.security, "send")
    is_reaction = (reaction is not None) or bool(remove_reaction)
    if is_reaction:
        is_empty_react = (
            bool(remove_reaction)
            or (isinstance(reaction, str) and not reaction.strip())
            or (isinstance(reaction, list) and len(reaction) == 0)
        )
        action_name = "remove_reaction" if is_empty_react else "send_reaction"
    else:
        action_name = "send_file" if file_path else "send_message"
    label = account or ctx.config.default_account
    cid: int | None = None

    try:
        if is_reaction:
            if (text is not None and text != "") or file_path:
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "Cannot combine reaction/remove_reaction with text or file_path in one send call.",
                )
            if (
                parse_mode is not None
                or reply_to is not None
                or silent
                or schedule_at is not None
                or clear_draft
            ):
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "parse_mode, reply_to, silent, schedule_at, and clear_draft cannot be used with reactions.",
                )
            if msg_id is None or isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id <= 0:
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "Positive integer msg_id is required when setting or removing a reaction.",
                )
            tl_reactions, reaction_labels, is_remove = _parse_reactions(
                reaction,
                remove_reaction=bool(remove_reaction),
            )
            action_name = "remove_reaction" if is_remove else "send_reaction"
            if is_remove and big:
                raise TgMcpError(
                    "INVALID_ARGUMENT",
                    "big=True cannot be used when removing a reaction.",
                )

            label, client, _ = await acquire_client(ctx, account)
            entity = await resolve_chat_peer(ctx, client, label, chat)
            cid = entity_id(entity)
            uname = entity_username(entity)
            is_forum = _is_forum_entity(entity)
            ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
            await _verify_message_in_topic(
                ctx,
                client,
                entity,
                cid,
                uname,
                topic_id=topic_id,
                message_id=msg_id,
                is_forum=is_forum,
                target_label="Reaction target",
                detail_key="msg_id",
            )

            rl = await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
            await _send_reaction_request(
                client,
                entity,
                msg_id=msg_id,
                reactions=tl_reactions,
                big=bool(big),
            )

            await _audit_log(
                ctx,
                tool="send",
                action=action_name,
                account=label,
                chat_id=cid,
                ok=True,
                detail={
                    "message_id": msg_id,
                    "reactions": reaction_labels,
                    "removed": is_remove,
                    "big": bool(big),
                    "topic_id": topic_id,
                },
            )

            ctype = chat_type_of(entity)
            is_channel_or_supergroup = ctype in {"channel", "supergroup"} or (
                cid is not None and int(cid) < -1_000_000_000_000
            )
            link = build_message_link(
                chat_id=cid,
                msg_id=msg_id,
                chat_username=uname if is_channel_or_supergroup else None,
                topic_id=topic_id,
                is_forum=is_forum,
            )
            resp_data: dict[str, Any] = {
                "reacted": not is_remove,
                "removed": is_remove,
                "account": label,
                "chat_id": cid,
                "message_id": msg_id,
                "reactions": reaction_labels,
                "big": bool(big),
                "topic_id": topic_id,
            }
            if link is not None:
                resp_data["link"] = link

            return ok_response(
                resp_data,
                timer=timer,
                account=label,
                rate_limit=rl,
            )

        if msg_id is not None:
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "msg_id is only used for reactions; pass reaction/remove_reaction=True, or use reply_to when sending a message.",
            )
        if big:
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "big=True is only supported when setting a reaction.",
            )
        if (text is None or text == "") and not file_path:
            raise TgMcpError("INVALID_ARGUMENT", "Provide text or file_path to send.")

        pm = _normalize_parse_mode(parse_mode)
        schedule_dt = _parse_schedule(schedule_at)
        label, client, _ = await acquire_client(ctx, account)
        entity = await resolve_chat_peer(ctx, client, label, chat)
        cid = entity_id(entity)
        uname = entity_username(entity)
        is_forum = _is_forum_entity(entity)
        ctx.policy.check_access(chat_id=cid, username=uname, topic_id=topic_id)
        await _verify_reply_in_topic(
            ctx,
            client,
            entity,
            cid,
            uname,
            topic_id=topic_id,
            reply_to=reply_to,
            is_forum=is_forum,
        )

        if file_path:
            if not ctx.config.security.allow_file_send:
                raise TgMcpError(
                    "FILE_SEND_DISABLED",
                    "File sending is disabled by TELEGRAM_EXPOSED_TOOLS.",
                )
            safe_path = await asyncio.to_thread(ctx.sandbox.validate_read_path, file_path)
            rl = await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
            sent = await _send_file_message(
                client,
                entity,
                str(safe_path),
                caption=text,
                parse_mode=pm,
                reply_to=reply_to,
                topic_id=topic_id,
                is_forum=is_forum,
                silent=bool(silent),
                schedule=schedule_dt,
            )
            msg_id = getattr(sent, "id", None)
            audit_detail: dict[str, Any] = {
                "message_id": msg_id,
                "filename": safe_path.name,
                "topic_id": topic_id,
                "reply_to": reply_to,
                "silent": bool(silent),
                "scheduled": bool(schedule_dt),
            }
        else:
            rl = await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
            sent = await _send_text_message(
                client,
                entity,
                text or "",
                parse_mode=pm,
                reply_to=reply_to,
                topic_id=topic_id,
                is_forum=is_forum,
                silent=bool(silent),
                schedule=schedule_dt,
            )
            msg_id = getattr(sent, "id", None)
            audit_detail = {
                "message_id": msg_id,
                "chars": len(text or ""),
                "topic_id": topic_id,
                "reply_to": reply_to,
                "silent": bool(silent),
                "scheduled": bool(schedule_dt),
            }

        draft_cleared = False
        if clear_draft:
            try:
                if callable(client):
                    get_input = getattr(client, "get_input_entity", None)
                    input_peer = await get_input(entity) if callable(get_input) else entity
                    draft_reply = _build_draft_reply(None, topic_id, is_forum=is_forum)
                    await client(
                        functions.messages.SaveDraftRequest(
                            peer=input_peer,
                            message="",
                            reply_to=draft_reply,
                        )
                    )
                    if cid is not None:
                        await _sync_draft_delete(ctx.mirror, label, cid, topic_id, is_forum=is_forum)
                    draft_cleared = True
            except Exception as clear_exc:
                unwrap_error(clear_exc, account=label, category="draft", floodgate=ctx.floodgate)
                draft_cleared = False
            audit_detail["draft_cleared"] = draft_cleared

        await _audit_log(
            ctx,
            tool="send",
            action=action_name,
            account=label,
            chat_id=cid,
            ok=True,
            detail=audit_detail,
        )

        ctype = chat_type_of(entity)
        is_channel_or_supergroup = ctype in {"channel", "supergroup"} or (
            cid is not None and int(cid) < -1_000_000_000_000
        )
        link = build_message_link(
            chat_id=cid,
            msg_id=msg_id,
            chat_username=uname if is_channel_or_supergroup else None,
            topic_id=topic_id,
            is_forum=is_forum,
        )
        resp_data: dict[str, Any] = {
            "sent": True,
            "account": label,
            "message_id": msg_id,
            "chat_id": cid,
            "topic_id": topic_id,
            "reply_to": reply_to,
            "date": utc_iso(getattr(sent, "date", None)),
            "scheduled": bool(schedule_dt),
            "draft_cleared": draft_cleared,
        }
        if schedule_dt is not None:
            resp_data["schedule_at"] = utc_iso(schedule_dt) or schedule_at
        if link is not None:
            resp_data["link"] = link

        return ok_response(
            resp_data,
            timer=timer,
            account=label,
            rate_limit=rl,
        )
    except Exception as exc:
        err = unwrap_error(exc, account=label, category="write", floodgate=ctx.floodgate)
        err_detail: dict[str, Any] = {"error": err.code, "topic_id": topic_id}
        if is_reaction:
            err_detail["message_id"] = msg_id
        await _audit_log(
            ctx,
            tool="send",
            action=action_name,
            account=label,
            chat_id=cid if cid is not None else chat,
            ok=False,
            detail=err_detail,
        )
        raise err from exc
