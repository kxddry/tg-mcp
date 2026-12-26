"""Realtime event-bus waiting tool implementation: wait."""

from __future__ import annotations

from collections.abc import Collection

from gramgrep.models import CallTimer, normalize_event_kinds, ok_response
from gramgrep.security import require_tool_enabled
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import (
    acquire_client,
    entity_id,
    entity_username,
    resolve_chat_peer,
    unwrap_error,
)


async def tg_wait_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    account: str | None = None,
    chat: int | str | None = None,
    kinds: Collection[str] | None = None,
    after_seq: int = -1,
    boot_id: str | None = None,
    settle_sec: float = 0.0,
    timeout: float = 30.0,
    limit: int = 50,
    include_text: bool = True,
) -> str:
    require_tool_enabled(ctx.config.security, "wait")
    resolved_kinds = normalize_event_kinds(kinds)
    allowed_kinds = frozenset(resolved_kinds)
    max_timeout = min(90.0, max(1.0, ctx.config.tool_timeout_sec - 5.0))
    clamped_timeout = max(0.1, min(float(timeout), max_timeout))
    clamped_settle = max(0.0, min(float(settle_sec), clamped_timeout))
    limit = max(1, min(int(limit), 200))

    resolved_account: str | None = None
    if account is not None:
        resolver = getattr(ctx.pool, "resolve_account_label", None)
        resolved_account = resolver(account) if callable(resolver) else account

    chat_id: int | None = None
    if chat is not None:
        is_numeric_chat = (isinstance(chat, int) and not isinstance(chat, bool)) or (
            isinstance(chat, str) and chat.strip().lstrip("-").isdigit()
        )
        if is_numeric_chat:
            chat_id = int(chat)
            if ctx.policy.enabled and not ctx.policy.is_chat_allowed(chat_id=chat_id):
                uname: str | None = None
                try:
                    label, client, _ = await acquire_client(ctx, account)
                    entity = await resolve_chat_peer(ctx, client, label, chat_id)
                    uname = entity_username(entity)
                except Exception:
                    uname = None
                if not ctx.policy.is_chat_allowed(chat_id=chat_id, username=uname):
                    ctx.policy.check_access(chat_id=chat_id, username=uname)
        else:
            label, client, _ = await acquire_client(ctx, account)
            resolved_account = resolved_account or label
            try:
                entity = await resolve_chat_peer(ctx, client, label, chat)
            except Exception as exc:
                raise unwrap_error(exc, account=label, category="resolve", floodgate=ctx.floodgate) from exc
            chat_id = entity_id(entity)
            uname = entity_username(entity)
            if not ctx.policy.is_chat_allowed(chat_id=chat_id, username=uname):
                ctx.policy.check_access(chat_id=chat_id, username=uname)

    try:
        res = await ctx.bus.wait(
            account=resolved_account,
            chat_id=chat_id,
            kinds=resolved_kinds,
            after_seq=int(after_seq),
            boot_id=boot_id,
            settle_sec=clamped_settle,
            timeout_sec=clamped_timeout,
            limit=limit,
            include_text=include_text,
        )
    except TypeError:
        res = await ctx.bus.wait(
            account=resolved_account,
            chat_id=chat_id,
            after_seq=int(after_seq),
            boot_id=boot_id,
            settle_sec=clamped_settle,
            timeout_sec=clamped_timeout,
            limit=limit,
        )

    events = []
    for ev in res.get("events", []):
        ev_dict = dict(ev) if isinstance(ev, dict) else ev.to_dict(include_text=include_text)
        ev_kind = str(ev_dict.get("kind") or "")
        if ev_kind and ev_kind not in allowed_kinds:
            continue
        ev_cid = ev_dict.get("chat_id")
        ev_uname = ev_dict.get("chat_username")
        if ctx.policy.enabled:
            if not ctx.policy.is_chat_allowed(chat_id=ev_cid, username=ev_uname):
                continue
            scoped = ctx.policy.allowed_topics_for(chat_id=ev_cid, username=ev_uname)
            if scoped is not None and ev_dict.get("topic_id") not in scoped:
                continue
        if not include_text:
            ev_dict.pop("text", None)
        events.append(ev_dict)

    out = dict(res)
    out["events"] = events
    return ok_response(
        out,
        timer=timer,
        account=resolved_account,
        returned=len(events),
    )
