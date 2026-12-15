"""Opt-in transcription of new incoming voice and round-video messages."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from tg_mcp.models import TgMcpError
from tg_mcp.security import require_tool_enabled
from tg_mcp.tools.context import AppContext
from tg_mcp.tools.media_tools import _fetch_single_target, _get_cached_transcript, transcribe_media
from tg_mcp.tools.serializers import (
    acquire_client,
    entity_id,
    entity_username,
    extract_media_info,
    extract_topic_id,
    resolve_chat_peer,
    unwrap_error,
)

_Key = tuple[str, int, int]


class AutoTranscriber:
    """A single cancellable worker. Queue identifiers only, recheck access on consumption."""

    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.queue: asyncio.Queue[_Key] = asyncio.Queue(maxsize=16)
        self.pending: set[_Key] = set()
        self.task: asyncio.Task[None] | None = None
        self.completed = 0
        self.dropped = 0
        self.failed = 0
        self.last_error: str | None = None

    def _allowed(self, account: str, cid: int, topic: int | None) -> bool:
        scopes = self.ctx.config.transcribe.auto_chats
        return (account, cid, None) in scopes or (account, cid, topic) in scopes

    def submit(self, account: str, row: dict[str, Any], username: str | None) -> None:
        cid, mid = row["chat_id"], row["msg_id"]
        key = (account, cid, mid)
        if (
            self.task is None
            or self.task.done()
            or key in self.pending
            or row.get("out")
            or row.get("media_type") not in {"voice", "video_note"}
            or not self._allowed(account, cid, row.get("topic_id"))
        ):
            return
        try:
            self.ctx.policy.check_access(chat_id=cid, username=username, topic_id=row.get("topic_id"))
            self.queue.put_nowait(key)
        except (TgMcpError, asyncio.QueueFull):
            self.dropped += 1
            return
        self.pending.add(key)

    def start(self) -> None:
        if (
            self.task is None
            and self.ctx.config.transcribe.auto_chats
            and self.ctx.config.mirror.sync_enabled
        ):
            require_tool_enabled(self.ctx.config.security, "media")
            self.task = asyncio.create_task(self._run(), name="tg-mcp-auto-stt")

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        self.pending.clear()

    def status(self) -> dict[str, Any]:
        return dict(
            running=self.task is not None and not self.task.done(),
            pending=len(self.pending),
            completed=self.completed,
            dropped=self.dropped,
            failed=self.failed,
            last_error=self.last_error,
        )

    async def _run(self) -> None:
        while True:
            key = await self.queue.get()
            try:
                async with asyncio.timeout(min(self.ctx.config.tool_timeout_sec or 55, 120)):
                    await self._process(*key)
            except Exception as exc:
                err = unwrap_error(exc, account=key[0], category="sync_media", floodgate=self.ctx.floodgate)
                self.failed += 1
                self.last_error = err.code
            finally:
                self.pending.discard(key)
                self.queue.task_done()

    async def _process(self, account: str, cid: int, mid: int) -> None:
        ctx = self.ctx
        require_tool_enabled(ctx.config.security, "media")
        if not ctx.config.transcribe.configured or await _get_cached_transcript(ctx, account, cid, mid):
            return
        label, client, _ = await acquire_client(ctx, account)
        entity = await resolve_chat_peer(ctx, client, label, cid)
        username = entity_username(entity)
        if (
            label != account
            or entity_id(entity) != cid
            or not ctx.policy.is_chat_allowed(chat_id=cid, username=username)
        ):
            return
        await ctx.floodgate.acquire(label, "sync_media", peer_key=str(cid))
        _, msg, _, _, _, _ = await _fetch_single_target(
            ctx, client, entity, cid, username, msg_id=mid, story_id=None, profile_photo_index=None
        )
        topic = extract_topic_id(msg, is_forum=bool(getattr(entity, "forum", False)))
        info = extract_media_info(msg) or {}
        if (
            getattr(msg, "out", False)
            or info.get("type") not in {"voice", "video_note"}
            or not self._allowed(account, cid, topic)
        ):
            return

        async def record(phase: str, ok: bool) -> None:
            await asyncio.to_thread(
                ctx.audit.log,
                tool="media",
                action="auto_transcribe",
                account=label,
                chat_id=cid,
                ok=ok,
                detail={"phase": phase, "msg_id": mid},
            )

        await record("attempt", True)
        try:
            await transcribe_media(ctx, client, label, cid, mid, msg, info)
        except (Exception, asyncio.CancelledError):
            await record("failed", False)
            raise
        self.completed += 1
        self.last_error = None
        await record("completed", True)
