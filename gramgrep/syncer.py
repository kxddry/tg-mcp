"""Background bootstrap + periodic mirror syncer and live Telethon event bridge."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import telethon.errors as telethon_errors
from mcp.server.subscriptions import ResourceUpdated
from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl import functions, types

from gramgrep.config import MirrorConfig
from gramgrep.forum import load_forum
from gramgrep.mirror import MirrorStore
from gramgrep.models import GramgrepError
from gramgrep.security import ChatAccessPolicy, sanitize_name
from gramgrep.tools.serializers import (
    chat_to_mirror_row,
    chat_type_of,
    entity_id,
    entity_title,
    entity_username,
    extract_reactions,
    extract_recent_reactions,
    folder_matches_chat,
    folder_to_mirror_row,
    mark_channel_id,
    message_peer_id,
    message_to_mirror_row,
    notify_category_for_chat_type,
    notify_settings_to_dict,
    resolve_is_muted,
    response_entities,
    serialize_chat,
    serialize_draft,
    serialize_folder,
    serialize_message,
    topic_to_mirror_row,
)

if TYPE_CHECKING:
    from gramgrep.auto_stt import AutoTranscriber

logger = logging.getLogger(__name__)

_MAX_REACTION_STATE_CACHE = 4096

_RAW_UPDATE_TYPES: tuple[type, ...] = (
    types.UpdateReadHistoryInbox,
    types.UpdateReadChannelInbox,
    types.UpdateReadChannelDiscussionInbox,
    types.UpdateDialogUnreadMark,
    types.UpdateDraftMessage,
    types.UpdateNotifySettings,
    types.UpdateMessageReactions,
)


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_FLOOD_PREMIUM_WAIT_ERROR = getattr(telethon_errors, "FloodPremiumWaitError", None)
_FLOOD_WAIT_ERRORS: tuple[type[BaseException], ...] = (
    (FloodWaitError, _FLOOD_PREMIUM_WAIT_ERROR)
    if isinstance(_FLOOD_PREMIUM_WAIT_ERROR, type)
    else (FloodWaitError,)
)


def _flood_wait_seconds(exc: BaseException) -> float | None:
    if isinstance(exc, _FLOOD_WAIT_ERRORS):
        return float(getattr(exc, "seconds", 0) or 0)
    if type(exc).__name__ in {"FloodWaitError", "FloodPremiumWaitError"} and hasattr(exc, "seconds"):
        return float(getattr(exc, "seconds", 0) or 0)
    return None


async def _aiter_items(source: Any) -> AsyncIterator[Any]:
    if inspect.isawaitable(source):
        source = await source
    if source is None:
        return
    if hasattr(source, "__aiter__"):
        async for item in source:
            yield item
    else:
        for item in source:
            yield item


def _serialize_contact(entity: Any, *, last_interaction_at: str | None = None) -> dict[str, Any] | None:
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
        "last_interaction_at": last_interaction_at,
    }


def _msg_to_mirror_row(
    account: str,
    msg: Any,
    *,
    chat_id: int | None = None,
    chat_username: str | None = None,
    is_forum: bool = False,
    sender: Any = None,
) -> dict[str, Any] | None:
    msg_id = getattr(msg, "id", None)
    if msg_id is None:
        msg_id = getattr(msg, "msg_id", None)
    actual = message_peer_id(msg)
    if actual is not None and chat_id is not None and actual != chat_id:
        return None
    cid = chat_id if chat_id is not None else actual
    if isinstance(msg, types.MessageEmpty) or msg_id is None or cid is None:
        return None
    msg_dict = serialize_message(
        msg,
        chat_id=int(cid),
        chat_username=chat_username,
        is_forum=is_forum,
        sender=sender,
        include_reactions=True,
    )
    if getattr(msg, "is_deleted", False):
        msg_dict["is_deleted"] = True
    return message_to_mirror_row(account, msg_dict)


def _draft_dict_to_mirror_row(draft_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        "chat_id": int(draft_dict["chat_id"]),
        "topic_id": int(draft_dict.get("topic_id") or 0),
        "text": draft_dict.get("text", ""),
        "reply_to_id": draft_dict.get("reply_to"),
        "date_utc": draft_dict.get("date"),
        "chat_title": draft_dict.get("chat_title"),
        "chat_username": draft_dict.get("chat_username"),
        "chat_type": draft_dict.get("chat_type"),
    }


def _is_empty_draft_obj(draft_obj: Any) -> bool:
    return (
        draft_obj is None
        or isinstance(draft_obj, types.DraftMessageEmpty)
        or type(draft_obj).__name__ == "DraftMessageEmpty"
        or bool(getattr(draft_obj, "is_empty", False))
    )


@dataclass(slots=True)
class _Target:
    cid: int
    peer: Any
    username: str | None
    forum: bool
    top: int | None
    priority: int
    settings: Any


def _pin_targets(targets: list[_Target], stamps: dict[tuple[str, int], str], account: str) -> list[_Target]:
    """Rotate within each group. Reserve two of eight slots for other dialogs."""
    ordered = sorted(targets, key=lambda t: (stamps.get((account, t.cid), ""), t.priority))
    priority = [t for t in ordered if t.priority < 4]
    rest = [t for t in ordered if t.priority == 4]
    take = min(len(priority), max(6, 8 - len(rest)))
    return priority[:take] + rest[: 8 - take]


@dataclass(frozen=True, slots=True)
class _HistoryWindow:
    """One descending page, either newer than the last sync or older than a known gap."""

    after: int | None
    before: int | None
    previous: int | None
    pending: int | None
    complete: bool

    @classmethod
    def plan(cls, target: _Target, meta: dict[str, Any]) -> _HistoryWindow | None:
        previous = meta.get("backfill_msg_id")
        pending = meta.get("backfill_before_id")
        if previous is not None and target.top is not None:
            if target.top == previous:
                return cls(None, pending, previous, pending, False) if pending else None
            if target.top > previous:
                return cls(previous, None, previous, pending, bool(meta.get("history_complete")))
        return cls(None, None, None, None, False)

    def advance(
        self, target: _Target, rows: list[dict[str, Any]], *, full_page: bool, cutoff: str
    ) -> dict[str, Any]:
        newest = self.previous if self.before else max((m["msg_id"] for m in rows), default=None)
        if newest is None or (target.top is not None and newest < target.top):
            return {"history_complete": False}
        expired = any(m.get("date_utc") and m["date_utc"] < cutoff for m in rows)
        complete = not expired and not full_page and (self.after is None or self.complete)
        pending = None
        if not complete and not expired:
            if self.after is not None and not full_page and self.pending:
                # A short increment closes only the new interval. Resume the older gap later.
                pending = self.pending
            elif target.priority < 4 or self.previous is not None:
                # Continue a priority history or an interrupted incremental update.
                pending = min((m["msg_id"] for m in rows), default=None)
        return {"history_complete": complete, "backfill_msg_id": newest, "backfill_before_id": pending}


class MirrorSyncer:
    """Keeps MirrorStore synchronized with live Telethon updates and periodic gentle backfills."""

    def __init__(
        self,
        pool: Any,
        mirror: MirrorStore,
        bus: Any,
        floodgate: Any,
        policy: ChatAccessPolicy,
        config: MirrorConfig,
        subscriptions: Any = None,
        webhooks: Any = None,
    ) -> None:
        self._pool = pool
        self._mirror = mirror
        self._bus = bus
        self._floodgate = floodgate
        self._policy = policy
        self._config = config
        self._subscriptions = subscriptions
        self.auto_stt: AutoTranscriber | None = None
        self._webhooks = webhooks

        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._running: bool = False
        self._last_sync_utc: str | None = None
        self._last_error: str | None = None
        self._synced_chats: int = 0
        self._synced_messages: int = 0
        self._synced_topics: int = 0
        self._account_status: dict[str, dict[str, Any]] = {}
        self._chat_types: dict[tuple[str, int], str] = {}
        self._last_forum_scan: dict[tuple[str, int], str] = {}
        self._last_pin_scan: dict[tuple[str, int], str] = {}
        self._reaction_state: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()

        # Track (account, id(client)) -> registered (client, callback, event_builder)
        self._attached_clients: set[tuple[str, int]] = set()
        self._registered_handlers: list[tuple[Any, Any, Any]] = []
        self._pool_handler_callback: Any = None

    def _ensure_account_status(self, account: str) -> dict[str, Any]:
        entry = self._account_status.get(account)
        if entry is None:
            entry = {
                "last_sync_utc": None,
                "last_error": None,
                "last_cycle_chats": 0,
                "last_cycle_messages": 0,
                "last_cycle_topics": 0,
            }
            self._account_status[account] = entry
        return entry

    def _record_account_error(self, account: str, error: str) -> None:
        entry = self._ensure_account_status(account)
        entry["last_error"] = error

    async def start(self) -> None:
        """Attach live Telethon event handlers and launch the background sync loop if enabled."""
        register_handlers = getattr(self._pool, "register_event_handlers", None)
        if callable(register_handlers):
            self._pool_handler_callback = self._attach_runtime_handlers
            register_handlers(self._pool_handler_callback)
        else:
            self._attach_handlers_for_ready_runtimes()
        if not self._config.sync_enabled:
            return
        if self._task is not None and not self._task.done():
            return
        if self.auto_stt is not None:
            self.auto_stt.start()
        self._stop_event = asyncio.Event()
        self._running = True
        self._task = asyncio.create_task(self._sync_loop(), name="gramgrep-mirror-sync")

    async def stop(self) -> None:
        """Stop the background sync loop and detach Telethon event handlers."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._running = False

        if self._pool_handler_callback is not None:
            unregister_handlers = getattr(self._pool, "unregister_event_handlers", None)
            if callable(unregister_handlers):
                try:
                    unregister_handlers(self._pool_handler_callback)
                except Exception:
                    logger.debug("Failed unregistering pool event callback", exc_info=True)
            self._pool_handler_callback = None

        for client, callback, builder in self._registered_handlers:
            remove = getattr(client, "remove_event_handler", None)
            if callable(remove):
                try:
                    remove(callback, builder)
                except Exception:
                    logger.debug("Failed removing Telethon event handler", exc_info=True)
        self._registered_handlers.clear()
        self._attached_clients.clear()
        if self.auto_stt is not None:
            await self.auto_stt.stop()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._config.sync_enabled,
            "running": self._running,
            "auto_stt": self.auto_stt.status() if self.auto_stt is not None else {"running": False},
            "last_sync_utc": self._last_sync_utc,
            "last_error": self._last_error,
            "synced_chats": self._synced_chats,
            "synced_messages": self._synced_messages,
            "synced_topics": self._synced_topics,
            "accounts": {acc: dict(st) for acc, st in sorted(self._account_status.items())},
        }

    def _attach_handlers_for_ready_runtimes(self) -> None:
        iter_ready = getattr(self._pool, "iter_ready_runtimes", None)
        if not callable(iter_ready):
            return
        for runtime in iter_ready():
            self._attach_runtime_handlers(runtime)

    def _attach_runtime_handlers(self, runtime: Any) -> None:
        client = getattr(runtime, "client", None)
        add_handler = getattr(client, "add_event_handler", None)
        if client is None or not callable(add_handler):
            return
        account = runtime.config.label
        key = (account, id(client))
        if key in self._attached_clients:
            return

        async def _on_new(event: Any) -> None:
            await self._handle_message_event(runtime, event, kind="new")

        async def _on_edit(event: Any) -> None:
            await self._handle_message_event(runtime, event, kind="edit")

        async def _on_delete(event: Any) -> None:
            await self._handle_delete_event(runtime, event)

        async def _on_raw(event: Any) -> None:
            await self._handle_raw_event(runtime, event)

        bindings = (
            (_on_new, events.NewMessage()),
            (_on_edit, events.MessageEdited()),
            (_on_delete, events.MessageDeleted()),
            (_on_raw, events.Raw(types=_RAW_UPDATE_TYPES)),
        )
        for callback, builder in bindings:
            add_handler(callback, builder)
            self._registered_handlers.append((client, callback, builder))
        self._attached_clients.add(key)

    async def _publish_event(self, **kwargs: Any) -> None:
        record: Any = None
        if self._bus is not None:
            publish = getattr(self._bus, "publish", None)
            if callable(publish):
                res = publish(**kwargs)
                record = await res if inspect.isawaitable(res) else res
        if record is not None and self._webhooks is not None:
            on_event = getattr(self._webhooks, "on_event", None)
            if callable(on_event):
                try:
                    wres = on_event(record)
                    if inspect.isawaitable(wres):
                        await wres
                except Exception:
                    logger.debug("Failed dispatching webhook watch event", exc_info=True)

    async def _notify_resource_updated(self, uri: str) -> None:
        if self._subscriptions is None:
            return
        publish = getattr(self._subscriptions, "publish", None)
        if not callable(publish):
            return
        try:
            res = publish(ResourceUpdated(uri))
            if inspect.isawaitable(res):
                await res
        except Exception:
            logger.debug("Failed publishing subscription update for %s", uri, exc_info=True)

    def _get_notify_defaults(self, account: str) -> dict[str, dict[str, Any]] | None:
        get_defaults = getattr(self._pool, "get_notify_defaults", None)
        if callable(get_defaults):
            try:
                res = get_defaults(account)
                if isinstance(res, dict):
                    return res
            except Exception:
                logger.debug("Failed reading notify defaults for '%s'", account, exc_info=True)
        return None

    async def _handle_message_event(self, runtime: Any, event: Any, *, kind: str) -> None:
        account = runtime.config.label
        try:
            msg = getattr(event, "message", event)
            actual = message_peer_id(msg)
            chat_id = getattr(event, "chat_id", None) or actual
            if actual is not None and chat_id != actual:
                return
            if chat_id is None:
                return
            chat_id = int(chat_id)

            chat = getattr(event, "chat", None) or getattr(msg, "chat", None)
            if chat is None and callable(getattr(event, "get_chat", None)):
                try:
                    chat = await event.get_chat()
                except Exception:
                    chat = None

            sender = getattr(event, "sender", None) or getattr(msg, "sender", None)
            if sender is None and callable(getattr(event, "get_sender", None)):
                try:
                    sender = await event.get_sender()
                except Exception:
                    sender = None

            chat_username = (
                entity_username(chat) if chat is not None else getattr(event, "chat_username", None)
            )
            if not self._policy.is_chat_allowed(chat_id=chat_id, username=chat_username):
                return

            if chat is not None:
                is_forum = bool(getattr(chat, "forum", False) or getattr(chat, "is_forum", False))
            elif hasattr(self._mirror, "get_chat_sync_meta"):
                meta = await asyncio.to_thread(self._mirror.get_chat_sync_meta, account, chat_id)
                is_forum = bool(meta.get("is_forum")) if meta else False
            else:
                is_forum = False

            msg_row = _msg_to_mirror_row(
                account,
                msg,
                chat_id=chat_id,
                chat_username=chat_username,
                is_forum=is_forum,
                sender=sender,
            )
            if msg_row is None:
                return

            topic_id = msg_row["topic_id"]
            scoped_topics = self._policy.allowed_topics_for(chat_id=chat_id, username=chat_username)
            if scoped_topics is not None and topic_id not in scoped_topics:
                return

            date_utc = msg_row["date_utc"] or _utc_now()
            msg_row["date_utc"] = date_utc

            await asyncio.to_thread(self._mirror.upsert_messages, account, [msg_row])
            self._synced_messages += 1

            chat_type = chat_type_of(chat, event)
            if chat_type != "unknown":
                self._chat_types[(account, chat_id)] = chat_type
            chat_title = (
                entity_title(chat) if chat is not None else sanitize_name(getattr(event, "chat_title", None))
            )

            if kind == "edit" and getattr(msg, "edit_hide", False):
                return
            if kind == "new":
                if self.auto_stt is not None:
                    self.auto_stt.submit(account, msg_row, chat_username)
                await asyncio.to_thread(
                    self._mirror.touch_chat_last_message,
                    account,
                    chat_id,
                    msg_row["msg_id"],
                    date_utc,
                    msg_row["out"],
                    chat_type=chat_type,
                    title=chat_title,
                    username=chat_username,
                    is_forum=is_forum,
                    topic_id=topic_id if getattr(msg, "action", None) is None else None,
                    mentioned=bool(msg_row.get("mentioned")),
                )

            contact = _serialize_contact(sender, last_interaction_at=date_utc)
            if contact is not None:
                await asyncio.to_thread(self._mirror.upsert_contacts, account, [contact])

            out = bool(msg_row["out"])
            my_username = getattr(runtime, "username", None)
            if out:
                addressed = False
            elif chat_type in {"user", "bot"}:
                addressed = True
            else:
                addressed = bool(getattr(msg, "mentioned", False))
                if not addressed and my_username:
                    addressed = f"@{my_username.lstrip('@').lower()}" in msg_row["text"].lower()

            await self._publish_event(
                account=account,
                kind=kind,
                chat_id=chat_id,
                chat_type=chat_type,
                chat_title=chat_title,
                chat_username=chat_username,
                msg_id=msg_row["msg_id"],
                date_utc=date_utc,
                sender_id=msg_row["sender_id"],
                sender_name=msg_row["sender_name"],
                sender_username=msg_row["sender_username"],
                sender_bot=bool(getattr(sender, "bot", False)) if sender is not None else False,
                out=out,
                addressed=addressed,
                topic_id=topic_id,
                reply_to_id=msg_row["reply_to_id"],
                text=msg_row["text"],
                media_type=msg_row["media_type"],
            )
            if kind == "new":
                await self._notify_resource_updated("telegram://inbox")
        except Exception as exc:
            self._last_error = f"event_{kind}: {exc}"
            self._record_account_error(account, f"event_{kind}: {exc}")
            logger.exception("Error handling live %s event for account %s", kind, account)

    async def _handle_delete_event(self, runtime: Any, event: Any) -> None:
        account = runtime.config.label
        try:
            deleted_ids = [int(i) for i in (getattr(event, "deleted_ids", None) or ())]
            if not deleted_ids:
                return
            chat_id_raw = getattr(event, "chat_id", None)
            chat_id = int(chat_id_raw) if chat_id_raw is not None else None
            chat = getattr(event, "chat", None)
            if chat is None and chat_id is not None and callable(getattr(event, "get_chat", None)):
                try:
                    chat = await event.get_chat()
                except Exception:
                    chat = None
            chat_username = (
                entity_username(chat) if chat is not None else getattr(event, "chat_username", None)
            )
            if chat_id is not None and not self._policy.is_chat_allowed(
                chat_id=chat_id, username=chat_username
            ):
                return

            found_chats: dict[int, int] = {}
            if chat_id is None and hasattr(self._mirror, "find_message_chats"):
                found_chats = await asyncio.to_thread(self._mirror.find_message_chats, account, deleted_ids)

            await asyncio.to_thread(self._mirror.mark_messages_deleted, account, chat_id, deleted_ids)

            chat_type = chat_type_of(chat, event) if chat is not None else "unknown"
            chat_title = (
                entity_title(chat) if chat is not None else sanitize_name(getattr(event, "chat_title", None))
            )
            now = _utc_now()
            for msg_id in deleted_ids:
                if chat_id is not None:
                    emit_cid = chat_id
                else:
                    resolved_cid = found_chats.get(msg_id)
                    if resolved_cid is not None:
                        if not self._policy.is_chat_allowed(chat_id=resolved_cid):
                            continue
                        emit_cid = resolved_cid
                    else:
                        if self._policy.enabled:
                            continue
                        emit_cid = 0
                await self._publish_event(
                    account=account,
                    kind="delete",
                    chat_id=emit_cid,
                    chat_type=chat_type,
                    chat_title=chat_title,
                    chat_username=chat_username,
                    msg_id=msg_id,
                    date_utc=now,
                )
        except Exception as exc:
            self._last_error = f"event_delete: {exc}"
            self._record_account_error(account, f"event_delete: {exc}")
            logger.exception("Error handling live delete event for account %s", account)

    async def _handle_raw_event(self, runtime: Any, event: Any) -> None:
        account = runtime.config.label
        upd = getattr(event, "update", event)
        try:
            upd_name = type(upd).__name__

            if isinstance(upd, types.UpdateReadHistoryInbox) or upd_name == "UpdateReadHistoryInbox":
                cid = entity_id(getattr(upd, "peer", None))
                if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                    return
                max_id = int(getattr(upd, "max_id", 0) or 0)
                top_msg_id = getattr(upd, "top_msg_id", None)
                if top_msg_id is not None and hasattr(self._mirror, "mark_topic_read"):
                    scoped = self._policy.allowed_topics_for(chat_id=cid)
                    if scoped is not None and int(top_msg_id) not in scoped:
                        return
                    await asyncio.to_thread(
                        self._mirror.mark_topic_read, account, cid, int(top_msg_id), max_id
                    )
                elif hasattr(self._mirror, "mark_chat_read"):
                    await asyncio.to_thread(self._mirror.mark_chat_read, account, cid, max_id)
                await self._notify_resource_updated("telegram://inbox")
                return

            if isinstance(upd, types.UpdateReadChannelInbox) or upd_name == "UpdateReadChannelInbox":
                cid = mark_channel_id(getattr(upd, "channel_id", None))
                if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                    return
                max_id = int(getattr(upd, "max_id", 0) or 0)
                if hasattr(self._mirror, "mark_chat_read"):
                    await asyncio.to_thread(self._mirror.mark_chat_read, account, cid, max_id)
                await self._notify_resource_updated("telegram://inbox")
                return

            if (
                isinstance(upd, types.UpdateReadChannelDiscussionInbox)
                or upd_name == "UpdateReadChannelDiscussionInbox"
            ):
                cid = mark_channel_id(getattr(upd, "channel_id", None))
                if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                    return
                top_msg_id = int(getattr(upd, "top_msg_id", 0) or 0)
                scoped = self._policy.allowed_topics_for(chat_id=cid)
                if scoped is not None and top_msg_id not in scoped:
                    return
                read_max_id = int(getattr(upd, "read_max_id", 0) or 0)
                if hasattr(self._mirror, "mark_topic_read"):
                    await asyncio.to_thread(
                        self._mirror.mark_topic_read, account, cid, top_msg_id, read_max_id
                    )
                await self._notify_resource_updated("telegram://inbox")
                return

            if isinstance(upd, types.UpdateDialogUnreadMark) or upd_name == "UpdateDialogUnreadMark":
                dialog_peer = getattr(upd, "peer", None)
                if (
                    dialog_peer is None
                    or isinstance(dialog_peer, types.DialogPeerFolder)
                    or type(dialog_peer).__name__ == "DialogPeerFolder"
                ):
                    return
                inner_peer = getattr(dialog_peer, "peer", dialog_peer)
                cid = entity_id(inner_peer)
                if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                    return
                if hasattr(self._mirror, "set_chat_unread_mark"):
                    await asyncio.to_thread(
                        self._mirror.set_chat_unread_mark,
                        account,
                        cid,
                        bool(getattr(upd, "unread", False)),
                    )
                await self._notify_resource_updated("telegram://inbox")
                return

            if isinstance(upd, types.UpdateDraftMessage) or upd_name == "UpdateDraftMessage":
                cid = entity_id(getattr(upd, "peer", None))
                if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                    return
                raw_top = getattr(upd, "top_msg_id", None)
                scoped = self._policy.allowed_topics_for(chat_id=cid)
                if scoped is not None:
                    if raw_top is None or int(raw_top) not in scoped:
                        return
                draft_obj = getattr(upd, "draft", None)
                if _is_empty_draft_obj(draft_obj):
                    await asyncio.to_thread(self._mirror.delete_draft, account, cid, topic_id=raw_top)
                    await self._notify_resource_updated("telegram://inbox")
                    return
                d = serialize_draft(cid, draft_obj, topic_id=raw_top)
                if not d["text"]:
                    await asyncio.to_thread(self._mirror.delete_draft, account, cid, topic_id=d["topic_id"])
                    await self._notify_resource_updated("telegram://inbox")
                    return
                await asyncio.to_thread(
                    self._mirror.upsert_draft,
                    account,
                    cid,
                    d["text"],
                    topic_id=d["topic_id"],
                    reply_to_id=d["reply_to"],
                    date_utc=d["date"],
                )
                await self._notify_resource_updated("telegram://inbox")
                return

            if isinstance(upd, types.UpdateNotifySettings) or upd_name == "UpdateNotifySettings":
                npeer = getattr(upd, "peer", None)
                settings = getattr(upd, "notify_settings", None)
                if npeer is None or settings is None:
                    return
                npeer_name = type(npeer).__name__
                category: str | None = None
                if isinstance(npeer, types.NotifyUsers) or npeer_name == "NotifyUsers":
                    category = "users"
                elif isinstance(npeer, types.NotifyChats) or npeer_name == "NotifyChats":
                    category = "chats"
                elif isinstance(npeer, types.NotifyBroadcasts) or npeer_name == "NotifyBroadcasts":
                    category = "broadcasts"

                if category is not None:
                    update_fn = getattr(self._pool, "update_notify_default", None)
                    if callable(update_fn):
                        ns = notify_settings_to_dict(settings)
                        update_fn(account, category, ns["silent"], ns["mute_until"])
                    return

                if isinstance(npeer, types.NotifyPeer) or npeer_name == "NotifyPeer":
                    inner_peer = getattr(npeer, "peer", None)
                    cid = entity_id(inner_peer)
                    if cid is None or not self._policy.is_chat_allowed(chat_id=cid):
                        return
                    defaults = self._get_notify_defaults(account) or {}
                    known_type = self._chat_types.get((account, cid))
                    if known_type:
                        cat = notify_category_for_chat_type(known_type)
                    elif isinstance(inner_peer, types.PeerUser) or type(inner_peer).__name__ == "PeerUser":
                        cat = "users"
                    elif isinstance(inner_peer, types.PeerChat) or type(inner_peer).__name__ == "PeerChat":
                        cat = "chats"
                    else:
                        meta = (
                            await asyncio.to_thread(self._mirror.get_chat_sync_meta, account, cid)
                            if hasattr(self._mirror, "get_chat_sync_meta")
                            else None
                        )
                        cat = "chats" if (meta and meta.get("is_forum")) else "broadcasts"
                    muted = resolve_is_muted(settings, defaults.get(cat))
                    if hasattr(self._mirror, "update_chat_mute"):
                        await asyncio.to_thread(self._mirror.update_chat_mute, account, cid, muted)
                    return

            if isinstance(upd, types.UpdateMessageReactions) or upd_name == "UpdateMessageReactions":
                await self._handle_reaction_event(runtime, upd)
                return
        except Exception as exc:
            self._last_error = f"event_raw: {exc}"
            self._record_account_error(account, f"event_raw: {exc}")
            logger.exception("Error handling live raw update for account %s", account)

    async def _handle_reaction_event(self, runtime: Any, upd: Any) -> None:
        account = runtime.config.label
        peer = getattr(upd, "peer", None)
        cid = entity_id(peer)
        raw_msg_id = getattr(upd, "msg_id", None)
        if cid is None or raw_msg_id is None:
            return
        cid = int(cid)
        msg_id = int(raw_msg_id)

        chat_info: dict[str, Any] | None = None
        if hasattr(self._mirror, "get_chat_info"):
            chat_info = await asyncio.to_thread(self._mirror.get_chat_info, account, cid)
        elif hasattr(self._mirror, "get_chat_sync_meta"):
            meta = await asyncio.to_thread(self._mirror.get_chat_sync_meta, account, cid)
            if meta is not None:
                chat_info = {"is_forum": bool(meta.get("is_forum"))}

        chat_username = chat_info.get("username") if chat_info else None
        if not self._policy.is_chat_allowed(chat_id=cid, username=chat_username):
            return

        chat_title = str(chat_info.get("title") or "") if chat_info else ""
        chat_type = (
            (chat_info.get("chat_type") if chat_info else None)
            or self._chat_types.get((account, cid))
            or (
                "user"
                if isinstance(peer, types.PeerUser) or type(peer).__name__ == "PeerUser"
                else "group"
                if isinstance(peer, types.PeerChat) or type(peer).__name__ == "PeerChat"
                else "channel"
                if isinstance(peer, types.PeerChannel) or type(peer).__name__ == "PeerChannel"
                else "unknown"
            )
        )
        is_forum = bool(chat_info.get("is_forum")) if chat_info else False

        raw_top = getattr(upd, "top_msg_id", None)
        topic_id: int | None
        if raw_top is not None and (is_forum or chat_info is None):
            topic_id = int(raw_top)
        elif is_forum:
            mirrored_topic = (
                await asyncio.to_thread(self._mirror.get_message_topic_id, account, cid, msg_id)
                if hasattr(self._mirror, "get_message_topic_id")
                else None
            )
            topic_id = mirrored_topic if mirrored_topic is not None else 1
        else:
            topic_id = None

        scoped_topics = self._policy.allowed_topics_for(chat_id=cid, username=chat_username)
        if scoped_topics is not None and topic_id not in scoped_topics:
            return

        reactions_list = extract_reactions(upd)
        recent_list = extract_recent_reactions(upd)
        await asyncio.to_thread(
            self._mirror.update_reactions,
            account,
            cid,
            msg_id,
            reactions_list,
            recent_list,
            as_tags=bool(getattr(getattr(upd, "reactions", None), "reactions_as_tags", False)),
        )
        my_uid_raw = getattr(runtime, "user_id", None)
        my_uid = int(my_uid_raw) if isinstance(my_uid_raw, int) and not isinstance(my_uid_raw, bool) else None

        cur_recent: list[tuple[int | None, str, bool]] = []
        for entry in recent_list:
            pid_raw = entry.get("peer_id")
            pid = int(pid_raw) if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None
            emo = str(entry.get("emoji") or "")
            is_mine = bool(entry.get("my")) or (my_uid is not None and pid is not None and pid == my_uid)
            cur_recent.append((pid, emo, is_mine))

        cur_counts: dict[str, tuple[int, bool]] = {
            str(r.get("emoji") or ""): (int(r.get("count") or 0), bool(r.get("chosen")))
            for r in reactions_list
        }

        state_key = (account, cid, msg_id)
        prev = self._reaction_state.get(state_key)
        self._reaction_state[state_key] = {"recent": cur_recent, "counts": cur_counts}
        self._reaction_state.move_to_end(state_key)
        while len(self._reaction_state) > _MAX_REACTION_STATE_CACHE:
            self._reaction_state.popitem(last=False)

        if prev is not None and prev["recent"] == cur_recent and prev["counts"] == cur_counts:
            return

        out = False
        sender_id: int | None = None
        summary_emojis: list[str] = []
        removed_only = False
        event_date: str | None = None

        if prev is not None:
            prev_recent: list[tuple[int | None, str, bool]] = prev["recent"]
            prev_recent_set = {(p, e) for p, e, _ in prev_recent}
            cur_recent_set = {(p, e) for p, e, _ in cur_recent}
            added_recent = [it for it in cur_recent if (it[0], it[1]) not in prev_recent_set]
            removed_recent = [it for it in prev_recent if (it[0], it[1]) not in cur_recent_set]

            if added_recent:
                non_mine = [it for it in added_recent if not it[2]]
                chosen = non_mine if non_mine else added_recent
                out = not bool(non_mine)
                sender_id = chosen[0][0] if chosen[0][0] is not None else (my_uid if out else None)
                summary_emojis = [it[1] for it in chosen if it[1]]
            elif removed_recent:
                non_mine = [it for it in removed_recent if not it[2]]
                chosen = non_mine if non_mine else removed_recent
                out = not bool(non_mine)
                sender_id = chosen[0][0] if chosen[0][0] is not None else (my_uid if out else None)
                summary_emojis = [it[1] for it in chosen if it[1]]
                removed_only = True
            else:
                prev_counts: dict[str, tuple[int, bool]] = prev["counts"]
                all_emojis = set(prev_counts) | set(cur_counts)
                added_emojis: list[str] = []
                removed_emojis: list[str] = []
                my_changed = False
                other_changed = False
                for emo in sorted(all_emojis):
                    pc, p_chosen = prev_counts.get(emo, (0, False))
                    cc, c_chosen = cur_counts.get(emo, (0, False))
                    delta = cc - pc
                    if delta > 0:
                        added_emojis.append(emo)
                    elif delta < 0:
                        removed_emojis.append(emo)
                    expected_my_delta = (1 if c_chosen else 0) - (1 if p_chosen else 0)
                    if expected_my_delta != 0:
                        my_changed = True
                    if delta != expected_my_delta:
                        other_changed = True
                if my_changed and not other_changed:
                    out = True
                    sender_id = my_uid
                if added_emojis:
                    summary_emojis = added_emojis
                else:
                    summary_emojis = removed_emojis
                    removed_only = True
        else:
            if recent_list:
                dated = [r for r in recent_list if isinstance(r.get("date"), str) and r["date"]]
                newest = max(dated, key=lambda r: str(r["date"])) if dated else recent_list[0]
                pid_raw = newest.get("peer_id")
                pid = int(pid_raw) if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None
                is_mine = bool(newest.get("my")) or (my_uid is not None and pid is not None and pid == my_uid)
                out = is_mine
                sender_id = pid if pid is not None else (my_uid if is_mine else None)
                if newest.get("emoji"):
                    summary_emojis = [str(newest["emoji"])]
                if isinstance(newest.get("date"), str) and newest["date"]:
                    event_date = newest["date"]
            elif reactions_list:
                only_mine = all(
                    bool(r.get("chosen")) and int(r.get("count") or 0) == 1 for r in reactions_list
                )
                out = only_mine
                sender_id = my_uid if only_mine else None
                summary_emojis = [str(r["emoji"]) for r in reactions_list if r.get("emoji")]
            else:
                removed_only = True

        if event_date is None and recent_list and not removed_only:
            for r in recent_list:
                if sender_id is not None and r.get("peer_id") == sender_id and r.get("date"):
                    event_date = str(r["date"])
                    break
        date_utc = event_date or _utc_now()

        sender_name = ""
        sender_username: str | None = None
        sender_bot = False
        if sender_id is not None:
            if sender_id == cid and chat_type in {"user", "bot"}:
                sender_name = chat_title
                sender_username = chat_username
                sender_bot = chat_type == "bot"
            elif hasattr(self._mirror, "get_contact_info"):
                cinfo = await asyncio.to_thread(self._mirror.get_contact_info, account, sender_id)
                if cinfo is not None:
                    sender_name = str(cinfo.get("name") or "")
                    sender_username = cinfo.get("username")
                    sender_bot = bool(cinfo.get("is_bot"))

        if removed_only:
            text = (
                f"[reaction removed {' '.join(summary_emojis)}]" if summary_emojis else "[reaction removed]"
            )
        else:
            text = f"[reaction {' '.join(summary_emojis)}]" if summary_emojis else "[reaction]"

        addressed = (not out) and (chat_type in {"user", "bot"})

        await self._publish_event(
            account=account,
            kind="reaction",
            chat_id=cid,
            chat_type=chat_type,
            chat_title=chat_title,
            chat_username=chat_username,
            msg_id=msg_id,
            date_utc=date_utc,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            sender_bot=sender_bot,
            out=out,
            addressed=addressed,
            topic_id=topic_id,
            text=text,
            reactions=reactions_list,
            recent_reactions=recent_list or None,
        )

    async def _acquire(self, account: str, category: str, *, peer_key: str | None = None) -> None:
        if self._floodgate is None:
            return
        acquire = getattr(self._floodgate, "acquire", None)
        if not callable(acquire):
            return
        res = acquire(account, category, peer_key=peer_key)
        if inspect.isawaitable(res):
            await res

    def _record_flood_wait(self, account: str, category: str, seconds: float) -> None:
        if self._floodgate is None:
            return
        recorder = getattr(self._floodgate, "record_flood_wait", None)
        if callable(recorder):
            recorder(account, category, seconds)

    async def _fetch_chat_messages(
        self,
        account: str,
        client: Any,
        entity: Any,
        *,
        chat_id: int,
        chat_username: str | None = None,
        is_forum: bool = False,
        limit: int,
        scoped_topics: set[int] | None,
        min_id: int | None = None,
        max_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        msgs: list[dict[str, Any]] = []
        contacts: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        raw_count = 0

        async def _collect(
            source: Any,
            *,
            required_topic: int | None = None,
            filter_min_id: int | None = None,
        ) -> None:
            nonlocal raw_count
            async for raw in _aiter_items(source):
                row = _msg_to_mirror_row(
                    account,
                    raw,
                    chat_id=chat_id,
                    chat_username=chat_username,
                    is_forum=is_forum,
                )
                if row is None:
                    # An unverifiable peer or empty placeholder cannot certify history.
                    raw_count = max(raw_count, limit)
                    continue
                mid = row["msg_id"]
                if filter_min_id is not None and mid <= filter_min_id:
                    continue
                if max_id is not None and mid >= max_id:
                    raise GramgrepError(
                        "INVALID_HISTORY_PAGE", "History did not advance beyond the requested cursor."
                    )
                raw_count += 1
                if required_topic is not None:
                    tid = row["topic_id"]
                    if tid != required_topic:
                        continue
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                msgs.append(row)
                contact = _serialize_contact(
                    getattr(raw, "sender", None),
                    last_interaction_at=row["date_utc"],
                )
                if contact is not None:
                    contacts.append(contact)

        iter_messages = getattr(client, "iter_messages", None)
        get_messages = getattr(client, "get_messages", None)
        fetch_fn = (
            iter_messages if callable(iter_messages) else (get_messages if callable(get_messages) else None)
        )
        if fetch_fn is None:
            return msgs, contacts, 0

        def _invoke(reply_to: int | None = None) -> tuple[Any, int | None]:
            kwargs: dict[str, Any] = {"limit": limit}
            if reply_to is not None:
                kwargs["reply_to"] = reply_to
            if max_id is not None:
                kwargs["max_id"] = max_id
            if min_id is not None:
                try:
                    return fetch_fn(entity, min_id=min_id, **kwargs), None
                except TypeError:
                    return fetch_fn(entity, **kwargs), min_id
            return fetch_fn(entity, **kwargs), None

        if scoped_topics is not None:
            for i, tid in enumerate(sorted(scoped_topics)):
                if i:
                    await self._acquire(account, "history", peer_key=str(chat_id))
                src, client_min_id = _invoke(reply_to=tid if tid != 1 else None)
                await _collect(src, required_topic=tid, filter_min_id=client_min_id)
        else:
            src, client_min_id = _invoke()
            await _collect(src, filter_min_id=client_min_id)

        return msgs, contacts, raw_count

    async def _scan_dialogs(
        self,
        account: str,
        client: Any,
        consume: Any,
        *,
        archived: bool,
    ) -> tuple[bool, bool]:
        """Charge one slot per Telegram page and release each Dialog after serialization."""
        fn = getattr(client, "iter_dialogs", None) or getattr(client, "get_dialogs", None)
        if not callable(fn):
            return False, False
        limit = self._config.dialog_limit
        supports_archived = True
        await self._acquire(account, "sync_dialogs")
        try:
            src = fn(limit=limit, archived=archived)
        except TypeError:
            if archived:
                return False, False
            src = fn(limit=limit)
            supports_archived = False
        count = 0
        async for dialog in _aiter_items(src):
            consume(dialog, force_archived=archived)
            count += 1
            if count >= limit:
                break
            if count % 100 == 0:
                await self._acquire(account, "sync_dialogs")
                await asyncio.sleep(0)
        return count < limit, supports_archived

    def _watched_chats(self, account: str) -> set[int]:
        store = getattr(self._webhooks, "store", None)
        if store is None:
            return set()
        return {
            watch["chat_id"]
            for watch in store.active_watches()
            if watch["account"] in ("*", account) and watch.get("chat_id") is not None
        }

    async def _sync_pins(self, account: str, client: Any, target: _Target) -> list[dict[str, Any]]:
        """One bounded page per peer. Never clear old pins on partial or filtered results."""
        await self._acquire(account, "sync_pins", peer_key=str(target.cid))
        peer = target.peer
        if not isinstance(
            peer, (types.InputPeerChannel, types.InputPeerUser, types.InputPeerSelf, types.InputPeerChat)
        ) and hasattr(client, "get_input_entity"):
            peer = await client.get_input_entity(peer)
        req = functions.messages.SearchRequest(
            peer=peer,
            q="",
            filter=types.InputMessagesFilterPinned(),
            min_date=None,
            max_date=None,
            offset_id=0,
            add_offset=0,
            limit=100,
            max_id=0,
            min_id=0,
            hash=0,
        )
        result = await client(req)
        batch = getattr(result, "messages", None)
        if batch is None:
            return []
        rows = []
        entities = response_entities(result)
        scoped = self._policy.allowed_topics_for(chat_id=target.cid, username=target.username)
        for msg in batch:
            if isinstance(msg, types.MessageEmpty) or entity_id(getattr(msg, "peer_id", None)) != target.cid:
                continue
            data = serialize_message(
                msg,
                chat_id=target.cid,
                chat_username=target.username,
                is_forum=target.forum,
                sender_map=entities,
                include_reactions=True,
            )
            if scoped is None or data["topic_id"] in scoped:
                rows.append(message_to_mirror_row(account, data, is_pinned=True))
        total = getattr(result, "count", None)
        complete = len(batch) == total if isinstance(total, int) else len(batch) < req.limit
        await asyncio.to_thread(
            self._mirror.upsert_messages,
            account,
            rows,
            chat_id=target.cid,
            complete_pins=complete and scoped is None and len(rows) == len(batch),
        )
        return rows

    async def sync_account_once(self, runtime: Any) -> dict[str, int]:
        """Run one bounded, rate-limit-aware sync pass for a single connected AccountRuntime."""
        account = runtime.config.label
        client = runtime.client

        await asyncio.to_thread(
            self._mirror.upsert_account,
            account,
            user_id=getattr(runtime, "user_id", None),
            username=getattr(runtime, "username", None),
            name=getattr(runtime, "name", None),
            is_premium=bool(getattr(runtime, "is_premium", False)),
        )

        synced_chats = 0
        synced_messages = 0
        synced_topics = 0
        synced_drafts = 0
        rate_limited = False
        seen_msg_keys: set[tuple[int, int]] = set()
        active_chats: list[_Target] = []
        forum_chats: list[_Target] = []
        pin_chats: list[_Target] = []
        watched = await asyncio.to_thread(self._watched_chats, account)
        prev_meta_by_chat: dict[int, dict[str, Any]] = {}
        snapshot_fn = getattr(self._floodgate, "snapshot", None)

        # 1. Refresh global notify defaults (users / chats / broadcasts)
        notify_defaults: dict[str, dict[str, Any]] | None = None
        refresh_defaults = getattr(self._pool, "refresh_notify_defaults", None)
        if callable(refresh_defaults):
            try:
                res = refresh_defaults(account)
                notify_defaults = await res if inspect.isawaitable(res) else res
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Failed refreshing notify defaults for '%s'", account, exc_info=True)
        if notify_defaults is None:
            notify_defaults = self._get_notify_defaults(account)

        # 2. Sync dialog folders (DialogFilter / DialogFilterChatlist)
        synced_folders: list[dict[str, Any]] = []
        folders_synced = False
        if self._config.boot_chats > 0 and callable(client):
            try:
                await self._acquire(account, "sync_dialogs")
                raw_res = client(functions.messages.GetDialogFiltersRequest())
                resp = await raw_res if inspect.isawaitable(raw_res) else raw_res
                raw_filters = getattr(resp, "filters", resp) if resp is not None else ()
                self_uid = getattr(runtime, "user_id", None)
                folder_rows: list[dict[str, Any]] = []
                for f in raw_filters or ():
                    if isinstance(f, types.DialogFilterDefault) or type(f).__name__ == "DialogFilterDefault":
                        continue
                    if getattr(f, "id", None) is None:
                        continue
                    fd = serialize_folder(f, self_user_id=self_uid)
                    if self._policy.enabled:
                        fd["include_peer_ids"] = [
                            pid for pid in fd["include_peer_ids"] if self._policy.is_chat_allowed(chat_id=pid)
                        ]
                        fd["exclude_peer_ids"] = [
                            pid for pid in fd["exclude_peer_ids"] if self._policy.is_chat_allowed(chat_id=pid)
                        ]
                        fd["pinned_peer_ids"] = [
                            pid for pid in fd["pinned_peer_ids"] if self._policy.is_chat_allowed(chat_id=pid)
                        ]
                    synced_folders.append(fd)
                    folder_rows.append(folder_to_mirror_row(account, fd))
                if hasattr(self._mirror, "replace_folders_for_account"):
                    await asyncio.to_thread(self._mirror.replace_folders_for_account, account, folder_rows)
                folders_synced = True
            except (TypeError, NotImplementedError):
                pass
            except GramgrepError as exc:
                if exc.code == "RATE_LIMITED":
                    rate_limited = True
                else:
                    raise
            except Exception as exc:
                fw_sec = _flood_wait_seconds(exc)
                if fw_sec is not None:
                    self._record_flood_wait(account, "sync_dialogs", fw_sec)
                    rate_limited = True
                else:
                    logger.warning("Skipping folder sync for account '%s': %s", account, exc)

        # Scan membership independently of the ordinary history budget. An incomplete
        # scan can add known members but can never infer that another dialog disappeared.
        if not rate_limited and self._config.boot_chats > 0:
            try:
                chat_rows: list[dict[str, Any]] = []
                contact_rows: list[dict[str, Any]] = []
                dialog_msgs: list[dict[str, Any]] = []
                seen_chat_ids: set[int] = set()

                def _process_dialog(dialog: Any, *, force_archived: bool = False) -> None:
                    raw_entity = getattr(dialog, "entity", None)
                    chat_dict = serialize_chat(
                        dialog,
                        is_dialog=True,
                        notify_defaults=notify_defaults,
                    )
                    if force_archived:
                        chat_dict["is_archived"] = True
                    cid = chat_dict.get("id")
                    if cid is None:
                        return
                    cid = int(cid)
                    if cid in seen_chat_ids:
                        return
                    uname = chat_dict.get("username")
                    if not self._policy.is_chat_allowed(chat_id=cid, username=uname):
                        return
                    seen_chat_ids.add(cid)
                    chat_dict["in_dialogs"] = True
                    if cid == getattr(runtime, "user_id", None):
                        chat_dict["is_saved_messages"] = True
                    if chat_dict.get("is_forum"):
                        chat_dict["raw_dialog_unread_count"] = chat_dict.get("unread_count")

                    if folders_synced:
                        is_contact_val = (
                            getattr(raw_entity, "contact", None) if raw_entity is not None else None
                        )
                        chat_dict["folder_ids"] = [
                            int(f["id"])
                            for f in synced_folders
                            if folder_matches_chat(f, chat_dict, is_contact=is_contact_val)
                        ]

                    self._chat_types[(account, cid)] = chat_dict.get("type", "unknown")

                    if raw_entity is not None:
                        warm_peer = getattr(self._pool, "warm_peer", None)
                        if callable(warm_peer):
                            warm_peer(account, raw_entity)

                    chat_row = chat_to_mirror_row(account, chat_dict)
                    chat_rows.append(chat_row)
                    if not chat_row["in_dialogs"]:
                        return
                    contact_dict = _serialize_contact(
                        raw_entity, last_interaction_at=chat_dict.get("last_msg_at")
                    )
                    if contact_dict is not None:
                        contact_rows.append(contact_dict)

                    is_forum = bool(chat_dict.get("is_forum"))
                    flags = (chat_dict["is_saved_messages"], cid in watched, chat_dict["is_pinned"], is_forum)
                    priority = next((i for i, value in enumerate(flags) if value), len(flags))
                    inner = getattr(dialog, "dialog", None) or dialog
                    target = _Target(
                        cid,
                        getattr(dialog, "input_entity", None) or raw_entity or cid,
                        uname,
                        is_forum,
                        chat_dict.get("last_msg_id"),
                        priority,
                        getattr(inner, "notify_settings", None),
                    )
                    pin_chats.append(target)
                    if is_forum:
                        forum_chats.append(target)
                    if priority < len(flags) or (not chat_dict["is_muted"] and not chat_dict["is_archived"]):
                        active_chats.append(target)
                    top_msg = getattr(dialog, "message", None)
                    if top_msg is not None and (not force_archived or priority < len(flags)):
                        scoped = self._policy.allowed_topics_for(chat_id=cid, username=uname)
                        row = _msg_to_mirror_row(
                            account,
                            top_msg,
                            chat_id=cid,
                            chat_username=uname,
                            is_forum=is_forum,
                        )
                        if row is not None and (scoped is None or row["topic_id"] in scoped):
                            seen_msg_keys.add((cid, row["msg_id"]))
                            dialog_msgs.append(row)

                complete, supports_archived = await self._scan_dialogs(
                    account, client, _process_dialog, archived=False
                )
                if supports_archived:
                    archived_complete, _ = await self._scan_dialogs(
                        account, client, _process_dialog, archived=True
                    )
                    complete = complete and archived_complete

                # Rotate peers within a priority class. A hot dialog cannot starve the
                # first backfill of quiet peers, even if a previous cycle hit its quota.
                prev_meta_by_chat = await asyncio.to_thread(
                    self._mirror.history_windows, account, [t.cid for t in active_chats]
                )
                active_chats.sort(
                    key=lambda t: (
                        t.priority,
                        (prev_meta_by_chat.get(t.cid) or {}).get("last_backfill_at") or "",
                    )
                )
                forum_chats.sort(key=lambda t: (self._last_forum_scan.get((account, t.cid), ""), t.priority))
                pin_chats = _pin_targets(pin_chats, self._last_pin_scan, account)
                if complete:
                    for stamps in (self._last_forum_scan, self._last_pin_scan):
                        for key in list(stamps):
                            if key[0] == account and key[1] not in seen_chat_ids:
                                del stamps[key]
                synced_chats = await asyncio.to_thread(
                    self._mirror.upsert_chats,
                    account,
                    chat_rows,
                    complete_dialogs=complete and not self._policy.enabled,
                )
                if contact_rows:
                    await asyncio.to_thread(self._mirror.upsert_contacts, account, contact_rows)
                if dialog_msgs:
                    await asyncio.to_thread(self._mirror.upsert_messages, account, dialog_msgs)
                    synced_messages += len(dialog_msgs)
            except GramgrepError as exc:
                if exc.code == "RATE_LIMITED":
                    rate_limited = True
                else:
                    raise
            except Exception as exc:
                fw_sec = _flood_wait_seconds(exc)
                if fw_sec is not None:
                    self._record_flood_wait(account, "sync_dialogs", fw_sec)
                    rate_limited = True
                else:
                    raise

        # Read every accessible topic, including archived and muted forums. Keep
        # the latest message per topic even when it is outside the chat history window.
        if not rate_limited and callable(client):
            for target in forum_chats:
                cid = target.cid
                try:
                    scoped = self._policy.allowed_topics_for(chat_id=cid, username=target.username)
                    snap = await load_forum(
                        client,
                        target.peer,
                        account=account,
                        chat_id=cid,
                        acquire=self._acquire,
                        defaults=notify_defaults,
                        settings=target.settings,
                        allowed=scoped,
                        background=True,
                    )
                    complete = snap.complete and scoped is None
                    rows = [topic_to_mirror_row(account, cid, t) for t in snap.topics]
                    synced_topics += await asyncio.to_thread(
                        self._mirror.upsert_topics, account, rows, chat_id=cid, complete=complete
                    )
                    if complete:
                        await asyncio.to_thread(self._mirror.reconcile_forum_unread, account, cid)
                    if snap.latest:
                        latest = [message_to_mirror_row(account, m) for m in snap.latest]
                        await asyncio.to_thread(self._mirror.upsert_messages, account, latest)
                        seen_msg_keys.update((cid, m["msg_id"]) for m in latest)
                    self._last_forum_scan[account, cid] = _utc_now()
                except GramgrepError as exc:
                    if exc.code == "RATE_LIMITED":
                        break
                    raise
                except Exception as exc:
                    if (wait := _flood_wait_seconds(exc)) is not None:
                        self._record_flood_wait(account, "sync_topics", wait)
                        rate_limited = True
                        break
                    self._last_forum_scan[account, cid] = _utc_now()
                    logger.warning("Skipping topics in %s/%s (%s)", account, cid, type(exc).__name__)

        # 6. Sync drafts via GetAllDraftsRequest (+ upsert peer metadata into chats/contacts)
        get_drafts = getattr(client, "get_drafts", None)
        if not rate_limited and (callable(client) or callable(get_drafts)):
            try:
                await self._acquire(account, "draft")
                draft_rows: list[dict[str, Any]] = []
                draft_chat_rows: list[dict[str, Any]] = []
                draft_contact_rows: list[dict[str, Any]] = []
                seen_draft_peers: set[int] = set()
                used_raw_request = False

                def _record_draft_peer(cid: int, ent: Any) -> None:
                    if ent is None or cid in seen_draft_peers:
                        return
                    seen_draft_peers.add(cid)
                    warm_peer = getattr(self._pool, "warm_peer", None)
                    if callable(warm_peer):
                        warm_peer(account, ent)
                    ent_chat = serialize_chat(ent)
                    if ent_chat.get("id") is not None:
                        draft_chat_rows.append(chat_to_mirror_row(account, ent_chat))
                        self._chat_types[(account, cid)] = ent_chat.get("type", "unknown")
                    contact_row = _serialize_contact(ent)
                    if contact_row is not None:
                        draft_contact_rows.append(contact_row)

                def _accept_draft(draft_dict: dict[str, Any] | None, ent: Any = None) -> None:
                    if draft_dict is None or not draft_dict.get("text"):
                        return
                    cid = int(draft_dict["chat_id"])
                    uname = draft_dict.get("chat_username") or (
                        entity_username(ent) if ent is not None else None
                    )
                    if not self._policy.is_chat_allowed(chat_id=cid, username=uname):
                        return
                    scoped = self._policy.allowed_topics_for(chat_id=cid, username=uname)
                    if scoped is not None:
                        eff_topic = draft_dict.get("topic_id") or None
                        if eff_topic is None or eff_topic not in scoped:
                            return
                    draft_rows.append(_draft_dict_to_mirror_row(draft_dict))
                    _record_draft_peer(cid, ent)

                if callable(client):
                    resp: Any = None
                    try:
                        raw_res = client(functions.messages.GetAllDraftsRequest())
                        resp = await raw_res if inspect.isawaitable(raw_res) else raw_res
                        used_raw_request = True
                    except (TypeError, NotImplementedError):
                        if not callable(get_drafts):
                            raise
                    if used_raw_request and resp is not None:
                        entity_map: dict[int, Any] = {}
                        for ent in (
                            *(getattr(resp, "users", None) or ()),
                            *(getattr(resp, "chats", None) or ()),
                        ):
                            pid = entity_id(ent)
                            if pid is not None:
                                entity_map[pid] = ent
                        for upd in getattr(resp, "updates", None) or ():
                            if not (
                                isinstance(upd, types.UpdateDraftMessage)
                                or type(upd).__name__ == "UpdateDraftMessage"
                                or (hasattr(upd, "peer") and hasattr(upd, "draft"))
                            ):
                                continue
                            draft_obj = getattr(upd, "draft", None)
                            if _is_empty_draft_obj(draft_obj):
                                continue
                            cid = entity_id(getattr(upd, "peer", None))
                            if cid is None:
                                continue
                            ent = entity_map.get(cid)
                            raw_top = getattr(upd, "top_msg_id", None)
                            draft_dict = serialize_draft(
                                cid,
                                draft_obj,
                                topic_id=raw_top,
                                chat_title=entity_title(ent) if ent is not None else None,
                                chat_username=entity_username(ent) if ent is not None else None,
                                chat_type=chat_type_of(ent) if ent is not None else None,
                                is_forum=bool(getattr(ent, "forum", False)) if ent is not None else False,
                            )
                            _accept_draft(draft_dict, ent)

                if not used_raw_request and callable(get_drafts):
                    raw_drafts = (
                        await get_drafts() if inspect.iscoroutinefunction(get_drafts) else get_drafts()
                    )
                    async for raw_draft in _aiter_items(raw_drafts):
                        if _is_empty_draft_obj(raw_draft):
                            continue
                        ent = getattr(raw_draft, "entity", None)
                        cid = getattr(raw_draft, "chat_id", None)
                        if cid is None and ent is not None:
                            cid = entity_id(ent)
                        if cid is None:
                            cid = entity_id(getattr(raw_draft, "_peer", None))
                        if cid is None:
                            continue
                        raw_top = getattr(raw_draft, "topic_id", None)
                        if raw_top is None:
                            raw_top = getattr(raw_draft, "top_msg_id", None)
                        draft_dict = serialize_draft(
                            int(cid),
                            raw_draft,
                            topic_id=raw_top,
                            chat_title=entity_title(ent) if ent is not None else None,
                            chat_username=(
                                entity_username(ent)
                                if ent is not None
                                else getattr(raw_draft, "username", None)
                            ),
                            chat_type=chat_type_of(ent) if ent is not None else None,
                            is_forum=bool(getattr(ent, "forum", False)) if ent is not None else False,
                        )
                        _accept_draft(draft_dict, ent)

                if draft_chat_rows:
                    await asyncio.to_thread(self._mirror.upsert_chats, account, draft_chat_rows)
                if draft_contact_rows:
                    await asyncio.to_thread(self._mirror.upsert_contacts, account, draft_contact_rows)
                synced_drafts = await asyncio.to_thread(
                    self._mirror.replace_drafts_for_account, account, draft_rows
                )
            except GramgrepError as exc:
                if exc.code == "RATE_LIMITED":
                    rate_limited = True
                else:
                    raise
            except Exception as exc:
                fw_sec = _flood_wait_seconds(exc)
                if fw_sec is not None:
                    self._record_flood_wait(account, "draft", fw_sec)
                    rate_limited = True
                else:
                    raise

        # Only a successful history read advances the watermark. A top message
        # learned from a dialog, an event or a pin cannot certify the intervening gap.
        if not rate_limited and self._config.boot_messages_per_chat > 0 and active_chats:
            ordinary = older_pages = 0
            cutoff = (datetime.now(UTC) - timedelta(days=self._config.retention_days)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            for target in active_chats:
                cid, entity, uname, is_forum = target.cid, target.peer, target.username, target.forum
                meta = prev_meta_by_chat.get(cid) or {}
                window = _HistoryWindow.plan(target, meta)
                if window is None:
                    continue
                if window.before:
                    if older_pages >= 4:
                        continue
                    older_pages += 1
                if target.priority == 4:
                    if ordinary >= self._config.boot_chats:
                        break
                    ordinary += 1
                if callable(snapshot_fn):
                    snap = snapshot_fn(account, "history")
                    reserve = min(22, snap.max_calls // 2) if snap.max_calls >= 15 else 0
                    if reserve > 0 and snap.remaining <= reserve:
                        break
                try:
                    await self._acquire(account, "history", peer_key=str(cid))
                    scoped = self._policy.allowed_topics_for(chat_id=cid, username=uname)
                    msgs, contacts, raw_count = await self._fetch_chat_messages(
                        account,
                        client,
                        entity,
                        chat_id=cid,
                        chat_username=uname,
                        is_forum=is_forum,
                        limit=self._config.boot_messages_per_chat,
                        scoped_topics=scoped,
                        min_id=window.after,
                        max_id=window.before,
                    )
                    if msgs:
                        await asyncio.to_thread(self._mirror.upsert_messages, account, msgs)
                        for m in msgs:
                            key = (m["chat_id"], m["msg_id"])
                            if key not in seen_msg_keys:
                                seen_msg_keys.add(key)
                                synced_messages += 1
                    if contacts:
                        await asyncio.to_thread(self._mirror.upsert_contacts, account, contacts)

                    progress = (
                        window.advance(
                            target,
                            msgs,
                            full_page=raw_count >= self._config.boot_messages_per_chat,
                            cutoff=cutoff,
                        )
                        if scoped is None
                        else {"history_complete": False}
                    )
                    await asyncio.to_thread(
                        self._mirror.update_chat_coverage,
                        account,
                        cid,
                        last_backfill_at=_utc_now(),
                        **progress,
                    )
                    # Yield cooperatively so concurrent tool requests stay responsive
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    raise
                except GramgrepError as exc:
                    if exc.code == "RATE_LIMITED":
                        rate_limited = True
                        break
                    logger.warning(
                        "Skipping backfill for chat %s on account '%s': %s",
                        cid,
                        account,
                        exc,
                    )
                    continue
                except Exception as exc:
                    fw_sec = _flood_wait_seconds(exc)
                    if fw_sec is not None:
                        self._record_flood_wait(account, "history", fw_sec)
                        rate_limited = True
                        break
                    logger.warning(
                        "Skipping inaccessible chat %s during backfill on account '%s': %s: %s",
                        cid,
                        account,
                        type(exc).__name__,
                        exc,
                    )
                    continue

        if not rate_limited and callable(client) and self._config.boot_messages_per_chat > 0:
            for target in pin_chats:
                try:
                    pinned = await self._sync_pins(account, client, target)
                    seen_msg_keys.update((target.cid, m["msg_id"]) for m in pinned)
                except GramgrepError as exc:
                    if exc.code == "RATE_LIMITED":
                        break
                    raise
                except Exception as exc:
                    if (wait := _flood_wait_seconds(exc)) is not None:
                        self._record_flood_wait(account, "sync_pins", wait)
                        rate_limited = True
                        break
                    logger.debug("Skipping pins in %s/%s (%s)", account, target.cid, type(exc).__name__)
                self._last_pin_scan[account, target.cid] = _utc_now()

        synced_messages = len(seen_msg_keys)
        pruned = await asyncio.to_thread(self._mirror.prune_old)
        now = _utc_now()
        await asyncio.to_thread(self._mirror.set_sync_state, f"last_sync:{account}", now)
        self._last_sync_utc = now
        self._synced_chats += synced_chats
        self._synced_messages += synced_messages
        self._synced_topics += synced_topics

        acc_st = self._ensure_account_status(account)
        acc_st["last_sync_utc"] = now
        acc_st["last_cycle_chats"] = synced_chats
        acc_st["last_cycle_messages"] = synced_messages
        acc_st["last_cycle_topics"] = synced_topics
        if not rate_limited:
            self._last_error = None
            acc_st["last_error"] = None

        await self._notify_resource_updated("telegram://inbox")

        return {
            "chats": synced_chats,
            "messages": synced_messages,
            "topics": synced_topics,
            "drafts": synced_drafts,
            "pruned": pruned,
        }

    async def _resolve_account_client(self, account: str) -> tuple[str, Any]:
        ensure_connected = getattr(self._pool, "ensure_connected", None)
        if callable(ensure_connected):
            res = ensure_connected(account)
            resolved = await res if inspect.isawaitable(res) else res
            return str(resolved[0]), resolved[1]

        get_client = getattr(self._pool, "get_client", None)
        if callable(get_client):
            res = get_client(account)
            resolved = await res if inspect.isawaitable(res) else res
            return str(resolved[0]), resolved[1]

        iter_ready = getattr(self._pool, "iter_ready_runtimes", None)
        if callable(iter_ready):
            for rt in iter_ready():
                if rt.config.label == account:
                    return rt.config.label, rt.client

        raise GramgrepError("ACCOUNT_NOT_READY", f"Account '{account}' is not available.")

    async def sync_chat(self, account: str, chat_id: int, limit: int = 50) -> int:
        """On-demand sync of recent messages for a single chat."""
        cid = int(chat_id)
        if not self._policy.is_chat_allowed(chat_id=cid) and not self._policy.has_username_rules:
            raise GramgrepError(
                "CHAT_ACCESS_DENIED",
                f"Chat {cid} is not in TELEGRAM_ALLOWED_CHAT_IDS.",
            )

        resolved_account, client = await self._resolve_account_client(account)

        entity: Any = cid
        resolve_peer = getattr(self._pool, "resolve_peer", None)
        if callable(resolve_peer):
            resolved = resolve_peer(client, resolved_account, cid)
            entity = await resolved if inspect.isawaitable(resolved) else resolved

        chat_username = entity_username(entity) if not isinstance(entity, int) else None
        if entity_id(entity) != cid or not self._policy.is_chat_allowed(cid, chat_username):
            raise GramgrepError("CHAT_ACCESS_DENIED", "The resolved chat is not allowed.")
        if not isinstance(entity, int):
            is_forum = bool(getattr(entity, "forum", False) or getattr(entity, "is_forum", False))
        elif hasattr(self._mirror, "get_chat_sync_meta"):
            meta = await asyncio.to_thread(self._mirror.get_chat_sync_meta, resolved_account, cid)
            is_forum = bool(meta.get("is_forum")) if meta else False
        else:
            is_forum = False

        scoped = self._policy.allowed_topics_for(chat_id=cid, username=chat_username)
        if isinstance(entity, int) and scoped:
            is_forum = True
        await self._acquire(resolved_account, "history", peer_key=str(cid))
        effective_limit = max(1, int(limit))
        try:
            msgs, contacts, raw_count = await self._fetch_chat_messages(
                resolved_account,
                client,
                entity,
                chat_id=cid,
                chat_username=chat_username,
                is_forum=is_forum,
                limit=effective_limit,
                scoped_topics=scoped,
            )
        except Exception as exc:
            fw_sec = _flood_wait_seconds(exc)
            if fw_sec is not None:
                self._record_flood_wait(resolved_account, "history", fw_sec)
                raise GramgrepError(
                    "RATE_LIMITED",
                    f"Telegram FloodWait ({int(fw_sec)}s) while syncing chat {cid}.",
                    retry_after_sec=fw_sec,
                ) from exc
            raise

        chat_row = (
            {"chat_id": cid, "is_forum": is_forum}
            if isinstance(entity, int)
            else chat_to_mirror_row(resolved_account, serialize_chat(entity))
        )
        await asyncio.to_thread(self._mirror.upsert_chats, resolved_account, [chat_row])
        if msgs:
            await asyncio.to_thread(self._mirror.upsert_messages, resolved_account, msgs)
            self._synced_messages += len(msgs)
        if contacts:
            await asyncio.to_thread(self._mirror.upsert_contacts, resolved_account, contacts)

        now = _utc_now()
        if hasattr(self._mirror, "update_chat_coverage"):
            await asyncio.to_thread(
                self._mirror.update_chat_coverage,
                resolved_account,
                cid,
                history_complete=(raw_count < effective_limit and scoped is None),
                backfill_msg_id=max((m["msg_id"] for m in msgs), default=None) if scoped is None else None,
                last_backfill_at=now,
            )

        self._last_sync_utc = now
        return len(msgs)

    async def _sync_loop(self) -> None:
        assert self._stop_event is not None
        try:
            while not self._stop_event.is_set():
                self._attach_handlers_for_ready_runtimes()
                iter_ready = getattr(self._pool, "iter_ready_runtimes", None)
                runtimes = list(iter_ready()) if callable(iter_ready) else []
                for runtime in runtimes:
                    if self._stop_event.is_set():
                        break
                    try:
                        await self.sync_account_once(runtime)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        err_msg = f"sync_{runtime.config.label}: {exc}"
                        self._last_error = err_msg
                        self._record_account_error(runtime.config.label, err_msg)
                        logger.exception("Mirror sync failed for account %s", runtime.config.label)
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=float(self._config.periodic_refresh_sec),
                    )
                except TimeoutError:
                    continue
        finally:
            self._running = False
