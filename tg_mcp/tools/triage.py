"""Opt-in dialog and forum actions. Each call changes only the requested state."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from telethon import utils
from telethon.tl import functions, types

from tg_mcp.models import CallTimer, TgMcpError, ok_response, positive_id
from tg_mcp.security import sanitize_name
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.folder_actions import FOLDER_FIELDS, change_folder
from tg_mcp.tools.mutations import (
    Mutation,
    check_context_args,
    input_peer,
    mutation,
    verified_messages,
)
from tg_mcp.tools.serializers import chat_type_of, entity_id, entity_username, safe_mirror_call, unwrap_error

_FIELDS = {
    "mark_read": {"topic_id", "max_id", "what"},
    "unread_mark": {"enabled"},
    "mute": {"topic_id", "enabled", "until"},
    "archive": {"enabled"},
    "pin_dialog": {"enabled"},
    "leave": set(),
    "create_topic": {"title"},
    "rename_topic": {"topic_id", "title"},
    "close_topic": {"topic_id", "enabled"},
    "pin_topic": {"topic_id", "enabled"},
    "set_alias": {"alias"},
    "clear_alias": set(),
    **FOLDER_FIELDS,
}
_MAX_MUTE = datetime.fromtimestamp(2**31 - 1, UTC)


def _until(enabled: bool, until: str | None) -> datetime:
    if until is None:
        return _MAX_MUTE if enabled else datetime.fromtimestamp(0, UTC)
    try:
        dt = datetime.fromisoformat(until)
        if enabled and dt.tzinfo and datetime.now(UTC) < dt <= _MAX_MUTE:
            return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise TgMcpError("INVALID_ARGUMENT", "Use a future ISO timestamp with timezone for mute, up to 2038.")


async def _patch(op: Mutation, action: str, value: str | bool | int) -> None:
    await asyncio.to_thread(
        safe_mirror_call, op.ctx.mirror, "apply_triage", op.label, op.cid, op.topic_id, action, value
    )


async def _read_limit(op: Mutation, peer: Any, requested: int | None) -> int:
    if requested is not None:
        positive_id(requested, "max_id")
        await verified_messages(op.ctx, op.client, op.label, op.entity, [requested], op.topic_id)
        return requested
    if op.topic_id is None:
        result = await op.read(
            functions.messages.GetPeerDialogsRequest([types.InputDialogPeer(peer)]), "peer_dialogs"
        )
        sources = getattr(result, "dialogs", [])
    else:
        result = await op.read(functions.messages.GetForumTopicsByIDRequest(peer, [op.topic_id]), "topics")
        sources = [t for t in result.topics if isinstance(t, types.ForumTopic) and t.id == op.topic_id]
    for source in sources:
        if entity_id(getattr(source, "peer", None)) == op.cid and getattr(source, "top_message", None):
            return positive_id(source.top_message, "top_message")
    raise TgMcpError("MESSAGE_NOT_FOUND", "Could not verify the latest message. Specify max_id.")


async def _mark_read(op: Mutation, peer: Any, what: list[str] | None, max_id: int | None) -> dict[str, Any]:
    parts = ["history"] if what is None else what
    if not parts or len(set(parts)) != len(parts) or set(parts) - {"history", "mentions", "reactions"}:
        raise TgMcpError("INVALID_ARGUMENT", "Choose history, mentions and/or reactions once each.")
    if max_id is not None and "history" not in parts:
        raise TgMcpError("INVALID_ARGUMENT", "max_id applies to history only.")
    requests: dict[str, Any] = {}
    if "history" in parts:
        max_id = await _read_limit(op, peer, max_id)
        if op.topic_id is not None:
            requests["history"] = functions.messages.ReadDiscussionRequest(peer, op.topic_id, max_id)
        elif isinstance(peer, (types.InputPeerChannel, types.InputPeerChannelFromMessage)):
            requests["history"] = functions.channels.ReadHistoryRequest(utils.get_input_channel(peer), max_id)
        else:
            requests["history"] = functions.messages.ReadHistoryRequest(peer, max_id)
    if "mentions" in parts:
        requests["mentions"] = functions.messages.ReadMentionsRequest(peer, top_msg_id=op.topic_id)
    if "reactions" in parts:
        requests["reactions"] = functions.messages.ReadReactionsRequest(peer, top_msg_id=op.topic_id)
    completed: list[str] = []
    op.detail.update(what=parts, max_id=max_id, completed=completed)
    for part in parts:
        try:
            # messages.affectedHistory can require several calls. Charge every page.
            for _ in range(8):
                result = await op.apply(requests[part])
                if not getattr(result, "offset", 0):
                    break
            else:
                raise TgMcpError("READ_INCOMPLETE", "More Telegram pages remain.")
        except Exception as exc:
            err = unwrap_error(exc, account=op.label, category="write", floodgate=op.ctx.floodgate)
            err.detail.update(completed=completed, pending=parts[len(completed) :])
            if err is exc:
                raise
            raise err from exc
        completed.append(part)
        if part == "history":
            if op.topic_id is not None:
                await asyncio.to_thread(
                    safe_mirror_call, op.ctx.mirror, "mark_topic_read", op.label, op.cid, op.topic_id, max_id
                )
            else:
                await asyncio.to_thread(
                    safe_mirror_call, op.ctx.mirror, "mark_chat_read", op.label, op.cid, max_id
                )
        else:
            await _patch(op, part, 0)
    return {"completed": completed, "max_id": max_id}


async def _leave(op: Mutation, peer: Any) -> dict[str, Any]:
    if isinstance(peer, (types.InputPeerChannel, types.InputPeerChannelFromMessage)):
        request: Any = functions.channels.LeaveChannelRequest(utils.get_input_channel(peer))
    elif isinstance(peer, types.InputPeerChat):
        if getattr(op.entity, "deactivated", False) or getattr(op.entity, "migrated_to", None):
            raise TgMcpError("INVALID_ARGUMENT", "Cannot leave a deactivated or migrated group.")
        request = functions.messages.DeleteChatUserRequest(peer.chat_id, types.InputUserSelf())
    else:
        raise TgMcpError("INVALID_ARGUMENT", "leave only applies to groups, supergroups and channels.")
    op.detail["chat_type"] = chat_type_of(op.entity)
    await op.apply(request)
    await _patch(op, "leave", True)
    return {"left": True}


async def _topic(op: Mutation, peer: Any, enabled: bool, title: str | None) -> dict[str, Any]:
    if not (getattr(op.entity, "forum", False) or getattr(op.entity, "is_forum", False)):
        raise TgMcpError("INVALID_ARGUMENT", "This action requires a forum.")
    if op.action == "create_topic":
        request = functions.messages.CreateForumTopicRequest(peer, title or "")
        result = await op.apply(request)
        new_id = None
        for update in getattr(result, "updates", []):
            if isinstance(update, types.UpdateMessageID) and update.random_id == request.random_id:
                new_id = update.id
                break
            msg = getattr(update, "message", None)
            if (
                msg is not None
                and isinstance(getattr(msg, "action", None), types.MessageActionTopicCreate)
                and entity_id(msg.peer_id) == op.cid
            ):
                new_id = msg.id
        await _patch(op, op.action, True)
        return {"topic_id": new_id}
    tid = positive_id(op.topic_id, "topic_id")
    if op.action == "pin_topic":
        await op.apply(functions.messages.UpdatePinnedForumTopicRequest(peer, tid, pinned=enabled))
    elif op.action == "close_topic":
        await op.apply(functions.messages.EditForumTopicRequest(peer, tid, closed=enabled))
    else:
        await op.apply(functions.messages.EditForumTopicRequest(peer, tid, title=title))
    await _patch(op, op.action, title if title is not None else enabled)
    return {}


async def _alias(op: Mutation, alias: str | None) -> dict[str, Any]:
    if op.ctx.mirror is None:
        raise TgMcpError("MIRROR_UNAVAILABLE", "Aliases require the local mirror.")
    if op.action == "clear_alias":
        await op.begin()
        cleared = await asyncio.to_thread(op.ctx.mirror.delete_alias, op.label, user_id=op.cid)
        return {"cleared": bool(cleared)}
    if (
        not alias
        or alias != sanitize_name(alias)
        or not alias.isprintable()
        or alias.casefold() in {"me", "self"}
        or alias.startswith(("@", "+"))
        or "/" in alias
        or alias.lstrip("-").isdigit()
    ):
        raise TgMcpError(
            "INVALID_ARGUMENT", "Use a plain alias of 1-200 characters, distinct from IDs and links."
        )
    await op.begin()
    try:
        await asyncio.to_thread(
            op.ctx.mirror.set_alias,
            op.label,
            op.cid,
            alias,
            username=entity_username(op.entity),
            first_name=getattr(op.entity, "first_name", None) or getattr(op.entity, "title", None),
            last_name=getattr(op.entity, "last_name", None),
            replace_existing=False,
        )
    except ValueError as exc:
        raise TgMcpError("ALIAS_CONFLICT", "This alias is already in use for the account.") from exc
    return {"alias": alias}


async def tg_triage_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    action: str,
    chat: int | str | None = None,
    account: str | None = None,
    topic_id: int | None = None,
    max_id: int | None = None,
    what: list[str] | None = None,
    enabled: bool | None = None,
    until: str | None = None,
    folder_id: int | None = None,
    title: str | None = None,
    alias: str | None = None,
) -> str:
    async with mutation(ctx, "triage", action, account, chat, topic_id) as op:
        check_context_args(
            action,
            _FIELDS,
            topic_id=topic_id,
            max_id=max_id,
            what=what,
            enabled=enabled,
            until=until,
            folder_id=folder_id,
            title=title,
            alias=alias,
        )
        if action in {"rename_folder", "delete_folder"}:
            if chat is not None:
                raise TgMcpError("INVALID_ARGUMENT", "Use folder_id without chat for this action.")
        elif op.cid is None:
            raise TgMcpError("INVALID_ARGUMENT", "This action requires chat.")
        if "title" in _FIELDS[action]:
            limit = 12 if action.endswith("_folder") else 128
            if not title or title != sanitize_name(title) or len(title) > limit:
                raise TgMcpError("INVALID_ARGUMENT", f"Use a nonempty title of up to {limit} characters.")
        data: dict[str, Any] = {"action": action}
        if op.cid is not None:
            data["chat_id"] = op.cid
        if topic_id is not None:
            data["topic_id"] = topic_id
        on = True if enabled is None else enabled
        if "enabled" in _FIELDS[action]:
            if type(on) is not bool:
                raise TgMcpError("INVALID_ARGUMENT", "enabled must be a boolean.")
            op.detail["enabled"] = data["enabled"] = on
        if action in {"set_alias", "clear_alias"}:
            data.update(await _alias(op, alias))
        elif action in FOLDER_FIELDS:
            async with ctx.folder_lock:
                data.update(await change_folder(op, folder_id, title))
        else:
            peer = await input_peer(op.client, op.entity)
            if action == "mark_read":
                data.update(await _mark_read(op, peer, what, max_id))
            elif action == "leave":
                data.update(await _leave(op, peer))
            elif action.endswith("_topic"):
                data.update(await _topic(op, peer, on, title))
            else:
                if action == "mute":
                    target = (
                        types.InputNotifyForumTopic(peer, topic_id)
                        if topic_id is not None
                        else types.InputNotifyPeer(peer)
                    )
                    dt = _until(on, until)
                    data["until"] = dt.isoformat() if on else None
                    await op.apply(
                        functions.account.UpdateNotifySettingsRequest(
                            target, types.InputPeerNotifySettings(mute_until=dt)
                        )
                    )
                elif action == "archive":
                    await op.apply(
                        functions.folders.EditPeerFoldersRequest([types.InputFolderPeer(peer, int(on))])
                    )
                elif action == "pin_dialog":
                    await op.apply(
                        functions.messages.ToggleDialogPinRequest(types.InputDialogPeer(peer), pinned=on)
                    )
                elif action == "unread_mark":
                    await op.apply(
                        functions.messages.MarkDialogUnreadRequest(types.InputDialogPeer(peer), unread=on)
                    )
                await _patch(op, action, on)
        return ok_response(data, timer=timer, account=op.label, rate_limit=op.rate)
