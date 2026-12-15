"""Write-boundary MCP tool implementations: draft and send."""

from __future__ import annotations

import asyncio
import math
import os
import struct
import subprocess
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Any, BinaryIO

from telethon import utils as tl_utils
from telethon.extensions import html as tl_html
from telethon.extensions import markdown as tl_markdown
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, RateLimitSnapshot, TgMcpError, ok_response
from tg_mcp.security import require_tool_enabled
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.mutations import check_peer, input_peer, verified_messages
from tg_mcp.tools.serializers import (
    acquire_client,
    build_message_link,
    chat_to_mirror_row,
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    parse_reactions,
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


def _quote_reply(
    reply: types.InputReplyToMessage | None,
    target: Any,
    quote: str | None,
    quote_offset: int | None,
) -> types.InputReplyToMessage | None:
    if quote is None:
        if quote_offset is not None:
            raise TgMcpError("INVALID_ARGUMENT", "quote_offset requires quote.")
        return reply
    if reply is None or target is None or not quote:
        raise TgMcpError("INVALID_ARGUMENT", "A non-empty quote requires reply_to.")
    original = getattr(target, "raw_text", None) or getattr(target, "message", None) or ""
    if quote_offset is None:
        start = original.find(quote)
        if start < 0:
            raise TgMcpError("QUOTE_MISMATCH", "Quote not found in the reply target.")
        quote_offset = len(original[:start].encode("utf-16-le")) // 2
    if (
        type(quote_offset) is not int
        or quote_offset < 0
        or not original.encode("utf-16-le").startswith(quote.encode("utf-16-le"), quote_offset * 2)
    ):
        raise TgMcpError("QUOTE_MISMATCH", "Quote does not match the UTF-16 offset.")
    reply.quote_text = quote
    reply.quote_offset = quote_offset
    return reply


async def _send_reaction_request(
    client: Any,
    entity: Any,
    *,
    msg_id: int,
    reactions: list[Any],
    big: bool = False,
) -> Any:
    request = functions.messages.SendReactionRequest(
        peer=await input_peer(client, entity),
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
    reply: types.InputReplyToMessage | None,
    silent: bool,
    schedule: datetime | None,
    link_preview: bool,
) -> Any:
    # Telethon's high-level reply_to only carries an ID, so use the raw request
    # when Telegram needs an explicit thread or quote header.
    if not link_preview or (
        reply and (reply.quote_text or reply.top_msg_id != reply.reply_to_msg_id and reply.top_msg_id)
    ):
        peer = await input_peer(client, entity)
        parsed, entities = await _parse_text_for_tl(client, text, parse_mode)
        if not parsed:
            raise TgMcpError("INVALID_ARGUMENT", "Parsed message text cannot be empty.")
        req = functions.messages.SendMessageRequest(
            peer=peer,
            message=parsed,
            entities=entities,
            reply_to=reply,
            no_webpage=not link_preview,
            silent=silent,
            schedule_date=schedule,
        )
        return _extract_sent_message(client, req, await client(req), peer)
    return await client.send_message(
        entity,
        text,
        parse_mode=parse_mode,
        reply_to=reply.reply_to_msg_id if reply else None,
        silent=silent,
        schedule=schedule,
    )


def sent_ids(response: Any, random_ids: list[int]) -> list[int]:
    """Recover IDs in input order without relying on update order or unrelated events."""
    found = {
        u.random_id: u.id for u in getattr(response, "updates", []) if isinstance(u, types.UpdateMessageID)
    }
    return [found[i] for i in random_ids if i in found]


def _probe_voice_attributes_sync(file_obj: BinaryIO) -> list[Any] | None:
    """Extract duration and a 5-bit Telegram waveform for a voice note via ffprobe/ffmpeg."""
    path = getattr(file_obj, "name", None)
    if not isinstance(path, (str, bytes, os.PathLike)):
        return None
    path_str = os.fspath(path)
    if not path_str or not os.path.isfile(path_str):
        return None

    try:
        dur_proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path_str,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        duration = max(1, int(round(float(dur_proc.stdout.strip()))))
    except Exception:
        return None

    waveform: bytes | None = None
    try:
        pcm_proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                path_str,
                "-ac",
                "1",
                "-ar",
                "8000",
                "-f",
                "s16le",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15,
            check=True,
        )
        raw = pcm_proc.stdout
        sample_count = len(raw) // 2
        if sample_count >= 100:
            samples = struct.unpack(f"<{sample_count}h", raw[: sample_count * 2])
            bars = 100
            step = max(1, sample_count // bars)
            peaks = []
            for i in range(bars):
                chunk = samples[i * step : (i + 1) * step]
                if not chunk:
                    peaks.append(0.0)
                    continue
                rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
                peaks.append(rms)
            max_peak = max(peaks) or 1.0
            bins = bytes(min(31, int(round((p / max_peak) * 31))) for p in peaks)
            encode_wf = getattr(tl_utils, "encode_waveform", None)
            if callable(encode_wf):
                waveform = encode_wf(bins)
    except Exception:
        waveform = None

    return [types.DocumentAttributeAudio(duration=duration, voice=True, waveform=waveform)]


async def _send_files(
    ctx: AppContext,
    client: Any,
    label: str,
    entity: Any,
    files: list[BinaryIO],
    *,
    caption: str,
    parse_mode: str | None,
    reply: types.InputReplyToMessage | None,
    silent: bool,
    schedule: datetime | None,
    voice_note: bool = False,
) -> tuple[Any, list[int]]:
    voice_attrs: list[Any] | None = None
    if voice_note and len(files) == 1:
        voice_attrs = await asyncio.to_thread(_probe_voice_attributes_sync, files[0])

    if len(files) == 1 and not (
        reply and (reply.quote_text or reply.top_msg_id and reply.top_msg_id != reply.reply_to_msg_id)
    ):
        send_kwargs: dict[str, Any] = {
            "caption": caption,
            "parse_mode": parse_mode,
            "reply_to": reply.reply_to_msg_id if reply else None,
            "silent": silent,
            "schedule": schedule,
        }
        if voice_note:
            send_kwargs["voice_note"] = True
            if voice_attrs:
                send_kwargs["attributes"] = voice_attrs
        sent = await client.send_file(
            entity,
            files[0],
            **send_kwargs,
        )
        return sent, [sent.id]
    peer = await input_peer(client, entity)
    parsed, entities = await _parse_text_for_tl(client, caption, parse_mode)
    if len(files) == 1:
        media_kwargs: dict[str, Any] = {}
        if voice_note:
            media_kwargs["voice_note"] = True
            if voice_attrs:
                media_kwargs["attributes"] = voice_attrs
        _, media, _ = await client._file_to_media(files[0], **media_kwargs)
        if not media:
            raise TgMcpError("UPLOAD_FAILED", "Could not prepare the media.")
        req = functions.messages.SendMediaRequest(
            peer=peer,
            media=media,
            reply_to=reply,
            message=parsed,
            entities=entities,
            silent=silent,
            schedule_date=schedule,
        )
        sent = _extract_sent_message(client, req, await client(req), peer)
        return sent, [sent.id] if getattr(sent, "id", None) else []

    # Upload each item once. Uploaded documents/photos must be converted to
    # references before a single sendMultiMedia can preserve grouping and quotes.
    group = []
    for index, fp in enumerate(files):
        await ctx.floodgate.acquire(label, "upload", peer_key=str(entity_id(entity)))
        _, media, _ = await client._file_to_media(fp, nosound_video=True)
        if not isinstance(media, (types.InputMediaUploadedDocument, types.InputMediaUploadedPhoto)):
            raise TgMcpError("UPLOAD_FAILED", "Unsupported album item.")
        uploaded = await client(functions.messages.UploadMediaRequest(peer=peer, media=media))
        reference = tl_utils.get_input_media(
            getattr(uploaded, "document", None) or getattr(uploaded, "photo", None)
        )
        group.append(
            types.InputSingleMedia(
                media=reference,
                message=parsed if index == 0 else "",
                entities=entities if index == 0 else None,
            )
        )
    request = functions.messages.SendMultiMediaRequest(
        peer=peer, multi_media=group, reply_to=reply, silent=silent, schedule_date=schedule
    )
    result = await client(request)
    ids = sent_ids(result, [m.random_id for m in group])
    return _extract_sent_message(client, request, result, peer), ids


async def _save_draft(
    client: Any,
    entity: Any,
    reply: types.InputReplyToMessage | None,
    message: str = "",
    entities: list[Any] | None = None,
) -> None:
    request = functions.messages.SaveDraftRequest(
        peer=await input_peer(client, entity),
        message=message,
        reply_to=reply,
        entities=entities,
    )
    if await client(request) is not True:
        raise TgMcpError("WRITE_REJECTED", "Telegram did not confirm the draft update.")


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
        cid = check_peer(ctx, entity, topic_id)
        if act == "save" and reply_to is not None:
            await verified_messages(ctx, client, label, entity, [reply_to], topic_id)

        rl = await ctx.floodgate.acquire(label, "draft", peer_key=str(cid))
        await ctx.audit.record(
            tool="draft", action=act, account=label, chat_id=cid, ok=None, detail={"topic_id": topic_id}
        )
        reply_header = _build_draft_reply(reply_to if act == "save" else None, topic_id, is_forum=is_forum)
        await _save_draft(client, entity, reply_header, draft_msg, draft_entities)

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
            await ctx.audit.record(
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
        await ctx.audit.record(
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
        await ctx.audit.record(
            tool="draft",
            action=act,
            account=label,
            chat_id=cid,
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
    file_paths: list[str] | None = None,
    voice_note: bool = False,
    quote: str | None = None,
    quote_offset: int | None = None,
    link_preview: bool = True,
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
        action_name = "send_album" if file_paths is not None else "send_file" if file_path else "send_message"
    label = account or ctx.config.default_account
    cid: int | None = None

    try:
        if is_reaction:
            if (
                (text is not None and text != "")
                or file_path
                or file_paths is not None
                or voice_note
                or quote is not None
                or quote_offset is not None
                or not link_preview
            ):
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
            tl_reactions, reaction_labels, is_remove = parse_reactions(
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
            cid = check_peer(ctx, entity, topic_id)
            await verified_messages(ctx, client, label, entity, [msg_id], topic_id)
            rl = await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
            await ctx.audit.record(
                tool="send",
                action=action_name,
                account=label,
                chat_id=cid,
                ok=None,
                detail={"message_id": msg_id, "topic_id": topic_id},
            )
            await _send_reaction_request(
                client,
                entity,
                msg_id=msg_id,
                reactions=tl_reactions,
                big=bool(big),
            )

            await ctx.audit.record(
                tool="send",
                action=action_name,
                account=label,
                chat_id=cid,
                ok=True,
                detail={
                    "message_id": msg_id,
                    "reaction_count": len(reaction_labels),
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
        if file_paths is not None and (
            file_path is not None or not isinstance(file_paths, list) or not 2 <= len(file_paths) <= 10
        ):
            raise TgMcpError("INVALID_ARGUMENT", "An album requires 2-10 file_paths, without file_path.")
        if voice_note and (not file_path or file_paths is not None):
            raise TgMcpError(
                "INVALID_ARGUMENT",
                "voice_note=True requires a single file_path (OGG/Opus audio) without file_paths.",
            )
        paths = file_paths or ([file_path] if file_path else [])
        if paths and not ctx.config.security.allow_file_send:
            raise TgMcpError("FILE_SEND_DISABLED", "File sending is disabled by TELEGRAM_EXPOSED_TOOLS.")
        if clear_draft:
            require_tool_enabled(ctx.config.security, "draft")
        if (text is None or text == "") and not paths:
            raise TgMcpError("INVALID_ARGUMENT", "Provide text or file_path to send.")

        pm = _normalize_parse_mode(parse_mode)
        schedule_dt = _parse_schedule(schedule_at)
        label, client, _ = await acquire_client(ctx, account)
        entity = await resolve_chat_peer(ctx, client, label, chat)
        cid = entity_id(entity)
        uname = entity_username(entity)
        is_forum = _is_forum_entity(entity)
        cid = check_peer(ctx, entity, topic_id)
        target = None
        if reply_to is not None:
            target = (await verified_messages(ctx, client, label, entity, [reply_to], topic_id))[0]
        reply = _quote_reply(
            _build_draft_reply(reply_to, topic_id, is_forum=is_forum), target, quote, quote_offset
        )
        audit_detail: dict[str, Any] = {
            "topic_id": topic_id,
            "reply_to": reply_to,
            "silent": bool(silent),
            "scheduled": bool(schedule_dt),
            "chars": len(text or ""),
            "files": len(paths),
            "voice_note": bool(voice_note),
        }
        with ExitStack() as stack:
            files = [
                stack.enter_context(await asyncio.to_thread(ctx.sandbox.open_upload, path)) for path in paths
            ]
            rl = await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
            await ctx.audit.record(
                tool="send", action=action_name, account=label, chat_id=cid, ok=None, detail=audit_detail
            )
            if files:
                sent, ids = await _send_files(
                    ctx,
                    client,
                    label,
                    entity,
                    files,
                    caption=text or "",
                    parse_mode=pm,
                    reply=reply,
                    silent=silent,
                    schedule=schedule_dt,
                    voice_note=bool(voice_note),
                )
            else:
                sent = await _send_text_message(
                    client,
                    entity,
                    text or "",
                    parse_mode=pm,
                    reply=reply,
                    silent=silent,
                    schedule=schedule_dt,
                    link_preview=link_preview,
                )
                ids = [sent.id] if getattr(sent, "id", None) else []
        msg_id = ids[0] if ids else getattr(sent, "id", None)
        audit_detail["message_id"] = msg_id
        if file_paths:
            audit_detail["message_ids"] = ids

        draft_cleared = False
        if clear_draft:
            try:
                await ctx.floodgate.acquire(label, "draft", peer_key=str(cid))
                if callable(client):
                    draft_reply = _build_draft_reply(None, topic_id, is_forum=is_forum)
                    await _save_draft(client, entity, draft_reply)
                    if cid is not None:
                        await _sync_draft_delete(ctx.mirror, label, cid, topic_id, is_forum=is_forum)
                    draft_cleared = True
            except Exception as clear_exc:
                unwrap_error(clear_exc, account=label, category="draft", floodgate=ctx.floodgate)
                draft_cleared = False
            audit_detail["draft_cleared"] = draft_cleared

        await ctx.audit.record(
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
        if file_paths:
            resp_data.update(message_ids=ids, album_size=len(paths))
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
        await ctx.audit.record(
            tool="send",
            action=action_name,
            account=label,
            chat_id=cid,
            ok=False,
            detail=err_detail,
        )
        raise err from exc
