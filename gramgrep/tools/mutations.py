"""Common, fail-closed authorization and audit path for Telegram mutations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from telethon import utils
from telethon.tl import types

from gramgrep.models import GramgrepError, RateLimitSnapshot, positive_id
from gramgrep.security import require_tool_enabled
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import (
    acquire_client,
    entity_id,
    entity_username,
    extract_topic_id,
    message_peer_id,
    resolve_chat_peer,
    unwrap_error,
)


def check_peer(ctx: AppContext, entity: Any, topic_id: int | None) -> int:
    cid = entity_id(entity)
    if not cid:
        raise GramgrepError("CHAT_NOT_FOUND", "Unable to verify the target peer.")
    ctx.policy.check_access(chat_id=cid, username=entity_username(entity), topic_id=topic_id)
    if topic_id is not None:
        positive_id(topic_id, "topic_id")
        if not (getattr(entity, "forum", False) or getattr(entity, "is_forum", False)):
            raise GramgrepError("INVALID_ARGUMENT", "topic_id requires a forum.")
    return cid


async def input_peer(client: Any, entity: Any) -> Any:
    resolve = getattr(client, "get_input_entity", None)
    resolved = await resolve(entity) if callable(resolve) else entity
    try:
        peer = utils.get_input_peer(resolved, check_hash=False)
    except TypeError as exc:
        raise GramgrepError("PEER_MISMATCH", "Cannot verify the input peer.") from exc
    if isinstance(peer, types.InputPeerSelf):
        if not getattr(entity, "is_self", False):
            raise GramgrepError("PEER_MISMATCH", "Unexpected self peer.")
    elif entity_id(peer) != entity_id(entity):
        raise GramgrepError("PEER_MISMATCH", "Resolved target does not match the authorized peer.")
    return peer


async def verified_messages(
    ctx: AppContext, client: Any, label: str, entity: Any, ids: list[int], topic_id: int | None
) -> list[Any]:
    """Non-channel message IDs share a namespace. Check the returned peer on every row,
    including the topic root, *before* dispatching a request with any side effects."""
    cid = check_peer(ctx, entity, topic_id)
    if not 1 <= len(ids) <= 100:
        raise GramgrepError("INVALID_ARGUMENT", "Supply between 1 and 100 message IDs.")
    for mid in ids:
        positive_id(mid, "msg_id")
    if len(set(ids)) != len(ids):
        raise GramgrepError("INVALID_ARGUMENT", "Duplicate message IDs are not allowed.")
    await ctx.floodgate.acquire(label, "history", peer_key=str(cid))
    try:
        result = await client.get_messages(entity, ids=ids if len(ids) > 1 else ids[0])
    except Exception as exc:
        raise unwrap_error(exc, account=label, category="history", floodgate=ctx.floodgate) from exc
    messages = result if isinstance(result, (tuple, list)) else [result]
    matched = {}
    forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))
    for msg in messages:
        if msg is None or isinstance(msg, types.MessageEmpty):
            continue
        mid = getattr(msg, "id", None)
        actual = message_peer_id(msg)
        if actual != cid or mid not in ids or mid in matched:
            raise GramgrepError("PEER_MISMATCH", "Could not verify every message in the requested chat.")
        topic = extract_topic_id(msg, is_forum=forum)
        ctx.policy.check_access(chat_id=cid, username=entity_username(entity), topic_id=topic)
        if topic_id is not None and topic_id != topic:
            raise GramgrepError("TOPIC_ACCESS_DENIED", "The message belongs to another topic.")
        matched[mid] = msg
    if len(matched) != len(ids):
        code = "TOPIC_ACCESS_DENIED" if topic_id else "MESSAGE_NOT_FOUND"
        raise GramgrepError(code, "Some target messages are missing or inaccessible.")
    return [matched[mid] for mid in ids]


def check_context_args(action: str, allowed: dict[str, set[str]], **values: Any) -> None:
    if action not in allowed:
        raise GramgrepError("INVALID_ARGUMENT", "Unsupported action.")
    unexpected = sorted(key for key, val in values.items() if val is not None and key not in allowed[action])
    if unexpected:
        raise GramgrepError("INVALID_ARGUMENT", f"{action} does not accept {', '.join(unexpected)}.")


@dataclass
class Mutation:
    ctx: AppContext
    tool: str
    action: str
    label: str
    client: Any
    entity: Any
    cid: int | None
    topic_id: int | None
    self_id: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    rate: RateLimitSnapshot | None = None
    started: bool = False

    async def begin(self, *, other: int | None = None) -> None:
        target = str(self.cid) if self.cid is not None else None
        self.rate = await self.ctx.floodgate.acquire(self.label, "write", peer_key=target)
        if other is not None and other != self.cid:
            self.rate = await self.ctx.floodgate.acquire(self.label, "write", peer_key=str(other))
        if not self.started:
            await self.ctx.audit.record(
                tool=self.tool,
                action=self.action,
                account=self.label,
                chat_id=self.cid,
                ok=None,
                detail=self.detail,
            )
            self.started = True

    async def apply(self, request: Any, *, other: int | None = None) -> Any:
        await self.begin(other=other)
        response = await self.client(request)
        if response is False:
            raise GramgrepError("WRITE_REJECTED", "Telegram rejected the request.")
        return response

    async def read(self, request: Any, category: str = "details") -> Any:
        target = str(self.cid) if self.cid is not None else None
        await self.ctx.floodgate.acquire(self.label, category, peer_key=target)
        try:
            return await self.client(request)
        except Exception as exc:
            raise unwrap_error(
                exc, account=self.label, category=category, floodgate=self.ctx.floodgate
            ) from exc


@asynccontextmanager
async def mutation(
    ctx: AppContext, tool: str, action: str, account: str | None, chat: int | str | None, topic_id: int | None
) -> AsyncGenerator[Mutation]:
    require_tool_enabled(ctx.config.security, tool)
    label = account or ctx.config.default_account
    cid = None
    op: Mutation | None = None
    detail: dict[str, Any] = {"topic_id": topic_id}
    try:
        label, client, runtime = await acquire_client(ctx, account)
        entity = None
        if chat is not None:
            entity = await resolve_chat_peer(ctx, client, label, chat)
            cid = entity_id(entity)
            check_peer(ctx, entity, topic_id)
        self_id = getattr(runtime, "user_id", None) or getattr(getattr(client, "me", None), "id", None)
        op = Mutation(ctx, tool, action, label, client, entity, cid, topic_id, self_id, detail)
        yield op
    except (Exception, asyncio.CancelledError) as exc:
        err = (
            unwrap_error(exc, account=label, category="write", floodgate=ctx.floodgate)
            if isinstance(exc, Exception)
            else None
        )
        await ctx.audit.record(
            tool=tool,
            action=action,
            account=label,
            chat_id=op.cid if op is not None else cid,
            ok=False,
            detail={**detail, "error": err.code if err else "CANCELLED"},
        )
        if err is None or err is exc:
            raise
        raise err from exc
    else:
        await ctx.audit.record(
            tool=tool,
            action=action,
            account=label,
            chat_id=op.cid if op is not None else cid,
            ok=True,
            detail=detail,
        )
