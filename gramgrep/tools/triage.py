"""Opt-in dialog and forum actions. Each call changes only the requested state."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from telethon import errors, utils
from telethon.tl import functions, types

from gramgrep.models import CallTimer, GramgrepError, ok_response, positive_id
from gramgrep.security import sanitize_name
from gramgrep.tools.context import AppContext
from gramgrep.tools.folder_actions import FOLDER_FIELDS, change_folder
from gramgrep.tools.mutations import (
    Mutation,
    check_context_args,
    input_peer,
    mutation,
    verified_messages,
)
from gramgrep.tools.serializers import (
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    safe_mirror_call,
    unwrap_error,
)

_FIELDS = {
    "mark_read": {"topic_id", "max_id", "what"},
    "unread_mark": {"enabled"},
    "mute": {"topic_id", "enabled", "until"},
    "archive": {"enabled"},
    "pin_dialog": {"enabled"},
    "join": set(),
    "leave": set(),
    "block": set(),
    "unblock": set(),
    "create_topic": {"title"},
    "rename_topic": {"topic_id", "title"},
    "close_topic": {"topic_id", "enabled"},
    "pin_topic": {"topic_id", "enabled"},
    "set_alias": {"alias"},
    "clear_alias": set(),
    **FOLDER_FIELDS,
}
_MAX_MUTE = datetime.fromtimestamp(2**31 - 1, UTC)
_INVITE_PREFIX_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/(?:\+|joinchat(?:/|$)|addlist(?:/|$))|tg://join(?:\?|$))",
    re.IGNORECASE,
)
_INVITE_TME_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/(?:\+|joinchat/)([A-Za-z0-9_-]+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_INVITE_TG_RE = re.compile(
    r"^tg://join\?(?:[^#]*&)?invite=([A-Za-z0-9_-]+)(?:&[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)


def _until(enabled: bool, until: str | None) -> datetime:
    if until is None:
        return _MAX_MUTE if enabled else datetime.fromtimestamp(0, UTC)
    try:
        dt = datetime.fromisoformat(until)
        if enabled and dt.tzinfo and datetime.now(UTC) < dt <= _MAX_MUTE:
            return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise GramgrepError("INVALID_ARGUMENT", "Use a future ISO timestamp with timezone for mute, up to 2038.")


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
    raise GramgrepError("MESSAGE_NOT_FOUND", "Could not verify the latest message. Specify max_id.")


async def _mark_read(op: Mutation, peer: Any, what: list[str] | None, max_id: int | None) -> dict[str, Any]:
    parts = ["history"] if what is None else what
    if not parts or len(set(parts)) != len(parts) or set(parts) - {"history", "mentions", "reactions"}:
        raise GramgrepError("INVALID_ARGUMENT", "Choose history, mentions and/or reactions once each.")
    if max_id is not None and "history" not in parts:
        raise GramgrepError("INVALID_ARGUMENT", "max_id applies to history only.")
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
                raise GramgrepError("READ_INCOMPLETE", "More Telegram pages remain.")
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


def _parse_invite_link(chat: int | str | None) -> str:
    raw = chat.strip() if isinstance(chat, str) else ""
    match = _INVITE_TME_RE.match(raw) or _INVITE_TG_RE.match(raw)
    if match:
        return match.group(1)
    raise GramgrepError("INVALID_ARGUMENT", "Invalid Telegram invite link.")


def _joined_chat(result: Any, expected_id: int | None = None) -> Any | None:
    raw_chats = [
        obj for obj in (getattr(result, "chats", None) or ()) if isinstance(obj, (types.Channel, types.Chat))
    ]
    full = [obj for obj in raw_chats if not getattr(obj, "min", False)]
    if expected_id is not None:
        for pool in (full, raw_chats):
            for obj in pool:
                if entity_id(obj) == expected_id:
                    return obj
        return None
    for pool in (full, raw_chats):
        active = [
            obj for obj in pool if not getattr(obj, "left", False) and not getattr(obj, "deactivated", False)
        ]
        if active:
            return active[0]
        if pool:
            return pool[0]
    return None


def _join_summary(entity: Any | None, cid: int | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if cid is not None:
        out["chat_id"] = cid
    if entity is not None:
        out["chat_type"] = chat_type_of(entity)
        title = entity_title(entity)
        if title:
            out["title"] = title
        uname = entity_username(entity)
        if uname:
            out["username"] = uname
    return out


async def _record_joined(op: Mutation, joined: Any | None) -> None:
    if joined is not None:
        cid = entity_id(joined)
        if cid is not None:
            op.cid = cid
            op.entity = joined
            op.detail["chat_type"] = chat_type_of(joined)
            warm = getattr(op.ctx.pool, "warm_peer", None)
            if callable(warm):
                warm(op.label, joined)
            row = {
                "chat_id": cid,
                "chat_type": chat_type_of(joined),
                "title": entity_title(joined),
                "username": entity_username(joined),
                "is_forum": bool(getattr(joined, "forum", False) or getattr(joined, "is_forum", False)),
                "in_dialogs": True,
            }
            await asyncio.to_thread(safe_mirror_call, op.ctx.mirror, "upsert_chats", op.label, [row])
            return
    if op.cid is not None:
        await _patch(op, "join", True)


async def _join_invite(op: Mutation, invite_hash: str) -> dict[str, Any]:
    if op.ctx.policy.enabled:
        raise GramgrepError("CHAT_ACCESS_DENIED", "Joining by invite link requires unrestricted chat access.")
    op.detail["via"] = "invite"
    try:
        result = await op.apply(functions.messages.ImportChatInviteRequest(invite_hash))
    except errors.InviteRequestSentError:
        op.detail["pending_approval"] = True
        return {"joined": False, "pending_approval": True}
    except errors.UserAlreadyParticipantError:
        op.detail["already_member"] = True
        joined = None
        try:
            info = await op.read(functions.messages.CheckChatInviteRequest(invite_hash), "resolve")
            if isinstance(info, (types.ChatInviteAlready, types.ChatInvitePeek)):
                joined = info.chat
        except Exception:
            joined = None
        await _record_joined(op, joined)
        return {**_join_summary(joined, op.cid), "joined": True, "already_member": True}
    joined = _joined_chat(result)
    await _record_joined(op, joined)
    return {**_join_summary(joined, op.cid), "joined": True}


async def _join_peer(op: Mutation, peer: Any) -> dict[str, Any]:
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChannelFromMessage)):
        raise GramgrepError("INVALID_ARGUMENT", "join requires a channel, supergroup or invite link.")
    op.detail["via"] = "peer"
    op.detail["chat_type"] = chat_type_of(op.entity)
    try:
        result = await op.apply(functions.channels.JoinChannelRequest(utils.get_input_channel(peer)))
    except errors.InviteRequestSentError:
        op.detail["pending_approval"] = True
        return {**_join_summary(op.entity, op.cid), "joined": False, "pending_approval": True}
    except errors.UserAlreadyParticipantError:
        op.detail["already_member"] = True
        await _record_joined(op, op.entity)
        return {**_join_summary(op.entity, op.cid), "joined": True, "already_member": True}
    joined = _joined_chat(result, op.cid) or op.entity
    await _record_joined(op, joined)
    return {**_join_summary(joined, op.cid), "joined": True}


async def _leave(op: Mutation, peer: Any) -> dict[str, Any]:
    if isinstance(peer, (types.InputPeerChannel, types.InputPeerChannelFromMessage)):
        request: Any = functions.channels.LeaveChannelRequest(utils.get_input_channel(peer))
    elif isinstance(peer, types.InputPeerChat):
        if getattr(op.entity, "deactivated", False) or getattr(op.entity, "migrated_to", None):
            raise GramgrepError("INVALID_ARGUMENT", "Cannot leave a deactivated or migrated group.")
        request = functions.messages.DeleteChatUserRequest(peer.chat_id, types.InputUserSelf())
    else:
        raise GramgrepError("INVALID_ARGUMENT", "leave only applies to groups, supergroups and channels.")
    op.detail["chat_type"] = chat_type_of(op.entity)
    await op.apply(request)
    await _patch(op, "leave", True)
    return {"left": True}


async def _block(op: Mutation) -> dict[str, Any]:
    if getattr(op.entity, "is_self", False) or (op.self_id is not None and op.cid == op.self_id):
        raise GramgrepError("INVALID_ARGUMENT", f"{op.action} cannot target the current account.")
    peer = await input_peer(op.client, op.entity)
    if isinstance(peer, types.InputPeerSelf):
        raise GramgrepError("INVALID_ARGUMENT", f"{op.action} cannot target the current account.")
    if not isinstance(peer, (types.InputPeerUser, types.InputPeerUserFromMessage)):
        raise GramgrepError("INVALID_ARGUMENT", f"{op.action} only applies to users and bots.")
    blocked = op.action == "block"
    op.detail["chat_type"] = chat_type_of(op.entity)
    op.detail["blocked"] = blocked
    request: Any = (
        functions.contacts.BlockRequest(peer) if blocked else functions.contacts.UnblockRequest(peer)
    )
    await op.apply(request)
    return {"blocked": blocked}


async def _topic(op: Mutation, peer: Any, enabled: bool, title: str | None) -> dict[str, Any]:
    if not (getattr(op.entity, "forum", False) or getattr(op.entity, "is_forum", False)):
        raise GramgrepError("INVALID_ARGUMENT", "This action requires a forum.")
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
        raise GramgrepError("MIRROR_UNAVAILABLE", "Aliases require the local mirror.")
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
        raise GramgrepError(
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
        raise GramgrepError("ALIAS_CONFLICT", "This alias is already in use for the account.") from exc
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
    is_invite = action == "join" and isinstance(chat, str) and bool(_INVITE_PREFIX_RE.match(chat.strip()))
    async with mutation(ctx, "triage", action, account, None if is_invite else chat, topic_id) as op:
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
        invite_hash: str | None = None
        if action in {"rename_folder", "delete_folder"}:
            if chat is not None:
                raise GramgrepError("INVALID_ARGUMENT", "Use folder_id without chat for this action.")
        elif is_invite:
            invite_hash = _parse_invite_link(chat)
        elif op.cid is None:
            raise GramgrepError("INVALID_ARGUMENT", "This action requires chat.")
        if "title" in _FIELDS[action]:
            limit = 12 if action.endswith("_folder") else 128
            if not title or title != sanitize_name(title) or len(title) > limit:
                raise GramgrepError("INVALID_ARGUMENT", f"Use a nonempty title of up to {limit} characters.")
        data: dict[str, Any] = {"action": action}
        if op.cid is not None:
            data["chat_id"] = op.cid
        if topic_id is not None:
            data["topic_id"] = topic_id
        on = True if enabled is None else enabled
        if "enabled" in _FIELDS[action]:
            if type(on) is not bool:
                raise GramgrepError("INVALID_ARGUMENT", "enabled must be a boolean.")
            op.detail["enabled"] = data["enabled"] = on
        if action == "join" and invite_hash is not None:
            data.update(await _join_invite(op, invite_hash))
        elif action in {"block", "unblock"}:
            data.update(await _block(op))
        elif action in {"set_alias", "clear_alias"}:
            data.update(await _alias(op, alias))
        elif action in FOLDER_FIELDS:
            async with ctx.folder_lock:
                data.update(await change_folder(op, folder_id, title))
        else:
            peer = await input_peer(op.client, op.entity)
            if action == "mark_read":
                data.update(await _mark_read(op, peer, what, max_id))
            elif action == "join":
                data.update(await _join_peer(op, peer))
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
