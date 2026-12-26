"""Operations on existing messages. All targets are re-read just before dispatch."""

from __future__ import annotations

import asyncio
import logging
from copy import copy
from typing import Any

from telethon import utils
from telethon.tl import functions, types

from gramgrep.models import CallTimer, GramgrepError, ok_response
from gramgrep.security import require_tool_enabled, sanitize_text
from gramgrep.tools.context import AppContext
from gramgrep.tools.mutations import (
    Mutation,
    check_context_args,
    check_peer,
    input_peer,
    mutation,
    verified_messages,
)
from gramgrep.tools.serializers import (
    extract_topic_id,
    message_to_mirror_row,
    poll_option_token,
    resolve_chat_peer,
    safe_mirror_call,
    serialize_message,
)
from gramgrep.tools.write_tools import _build_draft_reply, _normalize_parse_mode, _parse_draft_text, sent_ids

logger = logging.getLogger(__name__)

_FIELDS = {
    "edit": {"text", "parse_mode", "link_preview"},
    "delete": {"revoke"},
    "forward": {"to_chat", "to_topic_id", "silent"},
    "pin": {"silent"},
    "unpin": set(),
    "click_button": {"button", "callback_data", "callback_hex"},
    "vote_poll": {"options"},
}


async def _click(
    op: Mutation,
    peer: Any,
    msg: Any,
    button: str | None,
    callback_data: str | None,
    callback_hex: str | None,
) -> dict[str, Any]:
    if sum(value is not None for value in (button, callback_data, callback_hex)) != 1:
        raise GramgrepError("INVALID_ARGUMENT", "Choose one button label, callback_data or callback_hex.")
    payload = None
    if callback_data is not None:
        payload = callback_data.encode()
    elif callback_hex is not None:
        try:
            payload = bytes.fromhex(callback_hex)
        except ValueError as exc:
            raise GramgrepError("INVALID_ARGUMENT", "Invalid callback_hex.") from exc
    markup = getattr(msg, "reply_markup", None)
    if not isinstance(markup, (types.ReplyInlineMarkup, types.ReplyKeyboardMarkup)):
        raise GramgrepError("BUTTON_NOT_FOUND", "No active keyboard on this message.")
    matches = [
        b
        for row in markup.rows
        for b in row.buttons
        if (button is not None and b.text == button)
        or (
            payload is not None
            and isinstance(b.type, types.InlineButtonTypeCallback)
            and b.type.data == payload
        )
    ]
    if len(matches) != 1:
        raise GramgrepError("BUTTON_NOT_FOUND", "The button is missing or ambiguous on this keyboard.")
    selected = matches[0]
    kind = selected.type
    if isinstance(markup, types.ReplyInlineMarkup) and isinstance(kind, types.InlineButtonTypeCallback):
        if kind.requires_password:
            raise GramgrepError("UNSUPPORTED_BUTTON", "This button requires a password.")
        answer = await op.apply(
            functions.messages.GetBotCallbackAnswerRequest(peer=peer, msg_id=msg.id, data=kind.data)
        )
        return {
            "keyboard": "inline",
            "message": sanitize_text(getattr(answer, "message", None)),
            "alert": bool(getattr(answer, "alert", False)),
        }
    if isinstance(markup, types.ReplyKeyboardMarkup) and isinstance(kind, types.ButtonTypeDefault):
        require_tool_enabled(op.ctx.config.security, "send")
        forum = bool(getattr(op.entity, "forum", False))
        topic = extract_topic_id(msg, is_forum=forum) if forum else None
        reply = _build_draft_reply(None, topic, is_forum=forum)
        await op.apply(
            functions.messages.SendMessageRequest(
                peer=peer, message=selected.text, no_webpage=True, reply_to=reply
            )
        )
        return {"keyboard": "reply", "sent": True}
    raise GramgrepError(
        "UNSUPPORTED_BUTTON", "Only inline callbacks and plain-text reply buttons are supported."
    )


def _votes(msg: Any, options: list[str] | None) -> list[bytes]:
    media = getattr(msg, "media", None)
    if not isinstance(media, types.MessageMediaPoll):
        raise GramgrepError("NO_POLL", "The target message has no poll.")
    poll = media.poll
    if poll.closed:
        raise GramgrepError("POLL_CLOSED", "This poll is closed.")
    if (
        not isinstance(options, list)
        or not all(isinstance(item, str) for item in options)
        or len(set(options)) != len(options)
    ):
        raise GramgrepError("INVALID_ARGUMENT", "Provide distinct option tokens from media.answers.")
    if len(options) > 1 and not poll.multiple_choice:
        raise GramgrepError("INVALID_ARGUMENT", "This poll accepts only one answer.")
    if (poll.quiz or poll.revoting_disabled) and (
        not options or any(item.chosen for item in media.results.results or ())
    ):
        raise GramgrepError("INVALID_ARGUMENT", "This poll does not permit retracting or changing votes.")
    by_token = {poll_option_token(answer.option): answer.option for answer in poll.answers}
    if len(by_token) != len(poll.answers) or any(value not in by_token for value in options):
        raise GramgrepError("INVALID_ARGUMENT", "Every option must match a current poll answer.")
    return [by_token[value] for value in options]


async def _cache_message(op: Mutation, msg: Any, *, pinned: bool | None = None) -> None:
    # Telegram has already acknowledged the operation. A local projection
    # failure must never suggest that retrying a mutation is necessary.
    try:
        data = serialize_message(
            msg, chat_id=op.cid, is_forum=bool(getattr(op.entity, "forum", False)), include_reactions=True
        )
        row = message_to_mirror_row(op.label, data, is_pinned=pinned)
    except Exception as exc:
        logger.warning("Cannot project confirmed %s into mirror (%s)", op.action, type(exc).__name__)
        return
    await asyncio.to_thread(safe_mirror_call, op.ctx.mirror, "upsert_messages", op.label, [row])


async def tg_message_action_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    action: str,
    chat: int | str,
    account: str | None = None,
    topic_id: int | None = None,
    msg_id: int | None = None,
    msg_ids: list[int] | None = None,
    text: str | None = None,
    parse_mode: str | None = None,
    link_preview: bool | None = None,
    to_chat: int | str | None = None,
    to_topic_id: int | None = None,
    silent: bool | None = None,
    revoke: bool | None = None,
    button: str | None = None,
    callback_data: str | None = None,
    callback_hex: str | None = None,
    options: list[str] | None = None,
) -> str:
    async with mutation(ctx, "message_action", action, account, chat, topic_id) as op:
        check_context_args(
            action,
            _FIELDS,
            text=text,
            parse_mode=parse_mode,
            link_preview=link_preview,
            to_chat=to_chat,
            to_topic_id=to_topic_id,
            silent=silent,
            revoke=revoke,
            button=button,
            callback_data=callback_data,
            callback_hex=callback_hex,
            options=options,
        )
        if (msg_id is None) == (msg_ids is None) or (
            msg_ids is not None and action not in {"delete", "forward"}
        ):
            raise GramgrepError("INVALID_ARGUMENT", "Supply msg_id, or msg_ids for forward/delete.")
        ids = [msg_id] if msg_id is not None else (msg_ids or [])
        op.detail["msg_ids"] = ids
        destination = None
        dest_cid = None
        if action == "forward":
            if to_chat is None:
                raise GramgrepError("INVALID_ARGUMENT", "forward requires to_chat.")
            dest = await resolve_chat_peer(ctx, op.client, op.label, to_chat)
            dest_cid = check_peer(ctx, dest, to_topic_id)
            op.detail.update(to_chat=dest_cid, to_topic_id=to_topic_id)
            destination = await input_peer(op.client, dest)

        messages = await verified_messages(ctx, op.client, op.label, op.entity, ids, topic_id)
        msg = messages[0]
        peer = await input_peer(op.client, op.entity)
        data: dict[str, Any] = {"action": action, "chat_id": op.cid, "msg_ids": ids}
        if action == "click_button":
            data.update(await _click(op, peer, msg, button, callback_data, callback_hex))
        elif action == "vote_poll":
            votes = _votes(msg, options)
            result = await op.apply(
                functions.messages.SendVoteRequest(peer=peer, msg_id=msg.id, options=votes)
            )
            data["retracted"] = not votes
            for update in getattr(result, "updates", []):
                if isinstance(update, types.UpdateMessagePoll) and update.poll_id == msg.media.poll.id:
                    updated = copy(msg)
                    updated.media = types.MessageMediaPoll(update.poll or msg.media.poll, update.results)
                    await _cache_message(op, updated)
        elif action == "edit":
            parsed, entities = _parse_draft_text(text or "", _normalize_parse_mode(parse_mode))
            if not parsed:
                raise GramgrepError("INVALID_ARGUMENT", "edit requires non-empty text.")
            op.detail["chars"] = len(parsed)
            result = await op.apply(
                functions.messages.EditMessageRequest(
                    peer=peer,
                    id=msg.id,
                    message=parsed,
                    entities=entities or [],
                    no_webpage=link_preview is False,
                )
            )
            for update in getattr(result, "updates", []):
                if isinstance(update, (types.UpdateEditMessage, types.UpdateEditChannelMessage)):
                    edited = update.message
                    if edited.id == msg.id and utils.get_peer_id(edited.peer_id) == op.cid:
                        await _cache_message(op, edited)
        elif action == "delete":
            if isinstance(peer, (types.InputPeerChannel, types.InputPeerChannelFromMessage)):
                if revoke is False:
                    raise GramgrepError(
                        "INVALID_ARGUMENT", "Channel and supergroup deletions affect all members."
                    )
                request = functions.channels.DeleteMessagesRequest(
                    channel=utils.get_input_channel(peer), id=ids
                )
                data["revoked"] = True
            elif isinstance(
                peer,
                (
                    types.InputPeerUser,
                    types.InputPeerUserFromMessage,
                    types.InputPeerChat,
                    types.InputPeerSelf,
                ),
            ):
                request = functions.messages.DeleteMessagesRequest(id=ids, revoke=bool(revoke))
                data["revoked"] = bool(revoke)
            else:
                raise GramgrepError("PEER_MISMATCH", "Unknown message ID namespace.")
            op.detail["revoke"] = data["revoked"]
            await op.apply(request)
            await asyncio.to_thread(
                safe_mirror_call, ctx.mirror, "mark_messages_deleted", op.label, op.cid, ids
            )
        elif action == "forward":
            if destination is None:
                raise GramgrepError("CHAT_NOT_FOUND", "Destination was not resolved.")
            if getattr(op.entity, "noforwards", False) or any(
                getattr(m, "noforwards", False) for m in messages
            ):
                raise GramgrepError("FORWARD_RESTRICTED", "Forwarding is disabled for this content.")
            request = functions.messages.ForwardMessagesRequest(
                from_peer=peer,
                to_peer=destination,
                id=ids,
                top_msg_id=to_topic_id if to_topic_id != 1 else None,
                silent=silent,
            )
            result = await op.apply(request, other=dest_cid)
            data.update(
                to_chat=dest_cid, to_topic_id=to_topic_id, forwarded_ids=sent_ids(result, request.random_id)
            )
        else:
            pinned = action == "pin"
            await op.apply(
                functions.messages.UpdatePinnedMessageRequest(
                    peer=peer, id=msg.id, unpin=not pinned, silent=True if silent is None else silent
                )
            )
            data["pinned"] = pinned
            await _cache_message(op, msg, pinned=pinned)
        return ok_response(data, timer=timer, account=op.label, rate_limit=op.rate)
