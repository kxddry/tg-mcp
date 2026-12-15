"""MCP tool implementation for persistent Telegram webhook watches: watch."""

from __future__ import annotations

import asyncio
from typing import Any

from tg_mcp.models import CallTimer, TgMcpError, ok_response
from tg_mcp.security import require_tool_enabled
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.serializers import (
    acquire_client,
    entity_id,
    entity_username,
    resolve_chat_peer,
    unwrap_error,
)
from tg_mcp.webhooks import (
    WebhookDispatcher,
    public_watch_view,
    redact_webhook_url,
    validate_webhook_url,
)

_VALID_ACTIONS: frozenset[str] = frozenset({"list", "create", "delete", "test"})


def _is_numeric_peer(value: int | str) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    stripped = value.strip()
    if not stripped:
        return False
    if stripped.startswith("-"):
        return len(stripped) > 1 and stripped[1:].isdigit()
    return stripped.isdigit()


def _normalize_optional_peer(value: int | str | None) -> int | str | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _get_dispatcher(ctx: AppContext) -> WebhookDispatcher:
    dispatcher: Any = getattr(ctx, "webhooks", None)
    if dispatcher is None:
        raise TgMcpError("WEBHOOKS_DISABLED", "Webhook watches are not configured.")
    return dispatcher


async def _check_stored_watch(ctx: AppContext, row: dict[str, Any]) -> None:
    """Revalidate persisted selectors after a change to the server's allowlist."""
    cid = row["chat_id"]
    if cid is None or not ctx.policy.enabled:
        # A wildcard only receives events allowed by the dispatcher's current policy.
        return
    username = None
    if not ctx.policy.is_chat_allowed(cid) and ctx.policy.has_username_rules:
        account = row["account"]
        label, client, _ = await acquire_client(ctx, account if account != "*" else None)
        entity = await resolve_chat_peer(ctx, client, label, cid)
        if entity_id(entity) == cid:
            username = entity_username(entity)
    ctx.policy.check_access(chat_id=cid, username=username, topic_id=row["topic_id"])


async def tg_watch_impl(
    ctx: AppContext,
    *,
    timer: CallTimer | None = None,
    action: str = "list",
    watch_id: str | None = None,
    name: str | None = None,
    webhook_url: str | None = None,
    account: str | None = None,
    chat: int | str | None = None,
    topic_id: int | None = None,
    sender: int | str | None = None,
    direction: str = "incoming",
    contains: str | None = None,
    settle_sec: float = 8.0,
    one_shot: bool = True,
    ttl_sec: int | None = None,
    secret: str | None = None,
    include_disabled: bool = False,
) -> str:
    """Create, list, test, or delete persistent webhook watches for Telegram messages."""
    require_tool_enabled(ctx.config.security, "watch")
    dispatcher = _get_dispatcher(ctx)
    act = (action or "list").strip().lower()
    if act not in _VALID_ACTIONS:
        raise TgMcpError(
            "INVALID_ARGUMENT",
            f"Unsupported action '{action}'. Use list, create, delete, or test.",
        )

    if act == "list":
        rows = dispatcher.store.list_watches(include_disabled=bool(include_disabled))
        label = (account or "all").strip().lower()
        if label not in {"", "*", "all"}:
            resolver = getattr(ctx.pool, "resolve_account_label", None)
            if callable(resolver):
                label = resolver(label)
            rows = [row for row in rows if row.get("account") in {label, "*"}]
        watches = []
        for row in rows:
            try:
                await _check_stored_watch(ctx, row)
            except TgMcpError as exc:
                if exc.code not in {"CHAT_ACCESS_DENIED", "TOPIC_ACCESS_DENIED"}:
                    raise
                continue
            watches.append(public_watch_view(row))
        return ok_response(
            {
                "watches": watches,
                "allowed_hosts": list(dispatcher.config.allowed_hosts),
                "allow_http_loopback": dispatcher.config.allow_http_loopback,
                "max_watches": dispatcher.config.max_watches,
            },
            timer=timer,
            account=label,
            returned=len(watches),
        )

    if act == "create":
        if not webhook_url or not str(webhook_url).strip():
            raise TgMcpError("INVALID_ARGUMENT", "webhook_url is required for action='create'.")

        resolver = getattr(dispatcher, "_resolver", None)
        if resolver is not None:
            validated_url = validate_webhook_url(webhook_url, dispatcher.config, resolver=resolver)
        else:
            validated_url = await asyncio.to_thread(
                validate_webhook_url,
                webhook_url,
                dispatcher.config,
            )

        watch_account = "*"
        peer_account: str | None = None
        if account is not None and account.strip() and account.strip().lower() not in {"*", "all"}:
            resolve_label = getattr(ctx.pool, "resolve_account_label", None) if ctx.pool is not None else None
            if callable(resolve_label):
                watch_account = str(resolve_label(account))
            else:
                watch_account = account.strip().lower()
            peer_account = watch_account

        resolved_topic_id: int | None = None
        if topic_id is not None:
            if isinstance(topic_id, bool):
                raise TgMcpError("INVALID_ARGUMENT", "topic_id must be an integer.")
            resolved_topic_id = int(topic_id)

        chat_input = _normalize_optional_peer(chat)
        sender_input = _normalize_optional_peer(sender)

        cached_client: tuple[str, Any] | None = None

        async def _ensure_client() -> tuple[str, Any]:
            nonlocal cached_client
            if cached_client is None:
                label, client, _ = await acquire_client(ctx, peer_account)
                cached_client = (label, client)
            return cached_client

        resolved_chat_id: int | None = None
        resolved_chat_username: str | None = None
        if chat_input is not None:
            if _is_numeric_peer(chat_input):
                resolved_chat_id = int(chat_input)
                if ctx.policy.has_username_rules and not ctx.policy.is_chat_allowed(chat_id=resolved_chat_id):
                    if ctx.pool is not None:
                        try:
                            lbl, cli = await _ensure_client()
                            ent = await resolve_chat_peer(ctx, cli, lbl, resolved_chat_id)
                            if entity_id(ent) == resolved_chat_id:
                                resolved_chat_username = entity_username(ent)
                        except Exception:
                            resolved_chat_username = None
                ctx.policy.check_access(
                    chat_id=resolved_chat_id,
                    username=resolved_chat_username,
                    topic_id=resolved_topic_id,
                )
            else:
                lbl, cli = await _ensure_client()
                try:
                    ent = await resolve_chat_peer(ctx, cli, lbl, chat_input)
                except Exception as exc:
                    raise unwrap_error(
                        exc,
                        account=lbl,
                        category="resolve",
                        floodgate=ctx.floodgate,
                    ) from exc
                resolved_chat_id = entity_id(ent)
                resolved_chat_username = entity_username(ent)
                if resolved_chat_id is None:
                    raise TgMcpError("NOT_FOUND", f"Could not resolve chat '{chat_input}'.")
                ctx.policy.check_access(
                    chat_id=resolved_chat_id,
                    username=resolved_chat_username,
                    topic_id=resolved_topic_id,
                )

        resolved_sender_id: int | None = None
        if sender_input is not None:
            if _is_numeric_peer(sender_input):
                resolved_sender_id = int(sender_input)
            else:
                lbl, cli = await _ensure_client()
                try:
                    sender_ent = await resolve_chat_peer(ctx, cli, lbl, sender_input)
                except Exception as exc:
                    raise unwrap_error(
                        exc,
                        account=lbl,
                        category="resolve",
                        floodgate=ctx.floodgate,
                    ) from exc
                resolved_sender_id = entity_id(sender_ent)
                if resolved_sender_id is None:
                    raise TgMcpError("NOT_FOUND", f"Could not resolve sender '{sender_input}'.")

        await ctx.floodgate.acquire(watch_account, "write", peer_key=str(resolved_chat_id))
        await ctx.audit.record(
            tool="watch",
            action="create",
            account=watch_account,
            chat_id=resolved_chat_id,
            ok=None,
            detail={"topic_id": resolved_topic_id, "has_secret": bool(secret)},
        )
        row = dispatcher.store.create_watch(
            webhook_url=validated_url,
            name=name or "",
            account=watch_account,
            chat_id=resolved_chat_id,
            topic_id=resolved_topic_id,
            sender_id=resolved_sender_id,
            direction=direction,
            contains=contains or "",
            settle_sec=settle_sec,
            one_shot=bool(one_shot),
            ttl_sec=ttl_sec,
            hmac_secret=secret or "",
            max_watches=dispatcher.config.max_watches,
        )
        view = public_watch_view(row)

        await ctx.audit.record(
            tool="watch",
            action="create",
            account=watch_account,
            chat_id=resolved_chat_id,
            ok=True,
            detail={
                "watch_id": view["id"],
                "direction": view["direction"],
                "settle_sec": view["settle_sec"],
                "one_shot": view["one_shot"],
                "has_secret": view["has_secret"],
                "webhook_url_redacted": view["webhook_url_redacted"],
            },
        )

        acc_part = watch_account if watch_account != "*" else "<account>"
        chat_part = str(resolved_chat_id) if resolved_chat_id is not None else "<chat_id>"
        coalesce_key_template = f"tg:{view['id']}:{acc_part}:{chat_part}"

        return ok_response(
            {
                "watch": view,
                "coalesce_key_template": coalesce_key_template,
            },
            timer=timer,
            account=None if watch_account == "*" else watch_account,
        )

    clean_id = (watch_id or "").strip()
    if not clean_id:
        raise TgMcpError("INVALID_ARGUMENT", f"watch_id is required for {act}.")
    existing = dispatcher.store.get_watch(clean_id)
    if existing is None:
        raise TgMcpError("WATCH_NOT_FOUND", "This watch does not exist.")
    label = str(existing["account"])
    cid = existing["chat_id"]
    if account and account.lower() not in {"all", "*", label}:
        raise TgMcpError("WATCH_NOT_FOUND", "The watch does not belong to this account.")
    await _check_stored_watch(ctx, existing)
    await ctx.floodgate.acquire(label, "write", peer_key=str(cid))
    if act == "test":
        return ok_response(await dispatcher.send_test(clean_id), timer=timer)

    detail = {"watch_id": clean_id, "webhook_url_redacted": redact_webhook_url(str(existing["webhook_url"]))}
    await ctx.audit.record(tool="watch", action=act, account=label, chat_id=cid, ok=None, detail=detail)
    dispatcher.cancel_watch(clean_id)
    deleted = dispatcher.store.delete_watch(clean_id)
    await ctx.audit.record(tool="watch", action=act, account=label, chat_id=cid, ok=deleted, detail=detail)
    if not deleted:
        raise TgMcpError("WATCH_NOT_FOUND", "This watch does not exist.")
    return ok_response({"deleted": True, "watch_id": clean_id}, timer=timer)
