"""Bound the optional per-message RPCs and resolve participant names in one batch."""

from __future__ import annotations

import asyncio
from typing import Any

from telethon import errors, utils
from telethon.tl import functions, types

from gramgrep.tools.chat_tools import _resolve_input_peer, _rethrow_if_rate_limit
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import entity_id, entity_title, safe_mirror_call, serialize_stats, utc_iso


async def _add_names(
    ctx: AppContext,
    label: str,
    client: Any,
    entity: Any,
    messages: list[dict[str, Any]],
    entities: dict[int, Any],
    includes: set[str],
) -> None:
    references: list[tuple[int, int, dict[str, Any]]] = []
    for msg in messages:
        for key, id_field in (("read_by", "user_id"), ("recent_reactions", "peer_id")):
            if key == "recent_reactions" and "reactions" not in includes:
                continue
            for entry in msg.get(key, ()):
                uid = entry.get(id_field)
                if uid and not entry.get("name"):
                    references.append((uid, msg["id"], entry))
    if not references:
        return

    names = {uid: entity_title(obj) for uid, obj in entities.items()}
    for msg in messages:
        if msg.get("sender_id") and msg.get("sender"):
            names[msg["sender_id"]] = msg["sender"]

    def cached_names() -> dict[int, str]:
        result = {}
        for uid in {u for u, _, _ in references} - names.keys():
            info = safe_mirror_call(ctx.mirror, "get_contact_info", label, uid)
            if info and info.get("name"):
                result[uid] = info["name"]
        return result

    names.update(await asyncio.to_thread(cached_names))
    missing = {uid: mid for uid, mid, _ in references if uid > 0 and not names.get(uid)}
    if missing:
        peer = await _resolve_input_peer(client, entity)
        inputs = []
        session: Any = getattr(client, "session", None)
        for uid, mid in list(missing.items())[:100]:
            try:
                user = utils.get_input_user(session.get_input_entity(types.PeerUser(uid)))
            except (AttributeError, ValueError, TypeError):
                user = types.InputUserFromMessage(peer=peer, msg_id=mid, user_id=uid)
            inputs.append(user)
        try:
            await ctx.floodgate.acquire(label, "default")
            users = await client(functions.users.GetUsersRequest(id=inputs))
            for obj in users:
                uid = entity_id(obj)
                if uid in missing and not isinstance(obj, types.UserEmpty):
                    names[uid] = entity_title(obj)
        except Exception as exc:
            _rethrow_if_rate_limit(exc, account=label, category="default", floodgate=ctx.floodgate)
    for uid, _, entry in references:
        if names.get(uid):
            entry["name"] = names[uid]


async def add_details(
    ctx: AppContext,
    label: str,
    client: Any,
    entity: Any,
    messages: list[dict[str, Any]],
    entities: dict[int, Any],
    includes: set[str],
    meta: dict[str, Any],
) -> None:
    for key in ("read_by", "stats"):
        if key not in includes:
            continue
        eligible = [m for m in messages if m["out"]] if key == "read_by" else messages
        if len(eligible) > 5:
            meta[f"{key}_capped_at"] = 5
        for item in eligible[:5]:
            try:
                await ctx.floodgate.acquire(label, "details", peer_key=str(item["chat_id"]))
                if key == "read_by":
                    readers = await client(
                        functions.messages.GetMessageReadParticipantsRequest(peer=entity, msg_id=item["id"])
                    )
                    item[key] = [
                        {"user_id": int(r.user_id), "date": utc_iso(getattr(r, "date", None))}
                        if not isinstance(r, int)
                        else {"user_id": r}
                        for r in readers or ()
                    ]
                else:
                    get_stats = getattr(client, "get_stats", None)
                    stats = (
                        await get_stats(entity, message=item["id"])
                        if callable(get_stats)
                        else await client(
                            functions.stats.GetMessageStatsRequest(channel=entity, msg_id=item["id"])
                        )
                    )
                    item[key] = serialize_stats(stats)
            except Exception as exc:
                _rethrow_if_rate_limit(exc, account=label, category="details", floodgate=ctx.floodgate)
                item[f"{key}_error"] = type(exc).__name__
                if isinstance(exc, errors.ChatAdminRequiredError):
                    meta[f"{key}_error"] = type(exc).__name__
                    break
    if includes.intersection({"read_by", "reactions"}):
        await _add_names(ctx, label, client, entity, messages, entities, includes)
