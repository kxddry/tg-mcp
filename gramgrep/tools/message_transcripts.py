"""Attach cached speech and optionally request voice text from Telegram Premium."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from telethon import events
from telethon.tl import functions, types

from gramgrep.models import CallTimer
from gramgrep.security import sanitize_text
from gramgrep.tools.context import AppContext
from gramgrep.tools.serializers import entity_id, media_source_id, safe_mirror_call, unwrap_error

_AUDIO_TYPES = {"voice", "video_note", "audio", "video", "animation"}
_MAX_REQUESTS = 5
_WAIT_SECONDS = 5.0
_RESPONSE_RESERVE_SECONDS = 1.0
_Audio = tuple[dict[str, Any], str | None]


@dataclass
class TranscriptBudget:
    """Share one limit across the chats and accounts in a messages call."""

    timer: CallTimer
    remaining: int = _MAX_REQUESTS
    deadline: float | None = None

    def time_left(self) -> float:
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + _WAIT_SECONDS
            if self.timer.timeout_sec and self.timer.timeout_sec > 0:
                self.deadline = min(
                    self.deadline,
                    self.timer.started_monotonic + self.timer.timeout_sec - _RESPONSE_RESERVE_SECONDS,
                )
        return self.deadline - now


async def attach_transcripts(
    ctx: AppContext,
    label: str,
    client: Any,
    entity: Any,
    items: list[dict[str, Any]],
    messages: list[Any],
    budget: TranscriptBudget,
    *,
    premium: bool,
    sync_to_db: bool,
    include_source: bool,
) -> None:
    if not ctx.config.transcribe.include_transcripts:
        return
    cid = entity_id(entity)
    audio = [
        (item, media_source_id(message))
        for item, message in zip(items, messages, strict=True)
        if (item.get("media") or {}).get("type") in _AUDIO_TYPES
        and not getattr(getattr(message, "media", None), "ttl_seconds", None)
    ]
    if cid is None or not audio:
        return

    def load_cache() -> None:
        for item, source in audio:
            cached = safe_mirror_call(
                ctx.mirror,
                "get_transcript",
                label,
                cid,
                item["id"],
                prefer_telegram=ctx.config.transcribe.priority == "telegram",
                with_segments=False,
            )
            if isinstance(cached, dict) and cached.get("text") and cached.get("source_id") in (None, source):
                item["transcript"] = str(cached["text"])
                if include_source:
                    item["transcript_source"] = cached["origin"]

    await asyncio.to_thread(load_cache)
    if not (premium and ctx.config.telegram_voice_enabled):
        return
    missing = [
        (item, source)
        for item, source in audio
        if item["media"]["type"] == "voice" and "transcript" not in item
    ]
    if not missing:
        return

    targets = missing[: budget.remaining] if budget.time_left() > 0 else []
    budget.remaining -= len(targets)
    for item, _ in missing[len(targets) :]:
        item["transcript_skipped"] = "limit"
    if not targets:
        return
    await _request_voice(ctx, label, client, entity, cid, targets, budget)
    for item, source in targets:
        if "transcript" not in item:
            continue
        origin = "telegram"
        if sync_to_db and source:
            external = await asyncio.to_thread(
                safe_mirror_call,
                ctx.mirror,
                "save_transcript",
                label,
                cid,
                item["id"],
                "telegram",
                item["transcript"],
                source_id=source,
                origin="telegram",
            )
            if external and ctx.config.transcribe.priority == "external":
                item["transcript"] = external
                origin = "external"
        if include_source:
            item["transcript_source"] = origin


def _finish(item: dict[str, Any], text: str) -> None:
    item.pop("transcript_pending", None)
    if clean := sanitize_text(text).strip():
        item["transcript"] = clean
    else:
        item["transcript_error"] = "EMPTY_TRANSCRIPT"


async def _request_voice(
    ctx: AppContext,
    label: str,
    client: Any,
    entity: Any,
    cid: int,
    targets: list[_Audio],
    budget: TranscriptBudget,
) -> None:
    # Register before the RPC: the final update can arrive before its pending response.
    ids = {item["id"] for item, _ in targets}
    updates: asyncio.Queue[types.UpdateTranscribedAudio] = asyncio.Queue()
    pending: dict[tuple[int, int], dict[str, Any]] = {}

    async def on_update(update: types.UpdateTranscribedAudio) -> None:
        if not update.pending and update.msg_id in ids and entity_id(update.peer) == cid:
            updates.put_nowait(update)

    client.add_event_handler(on_update, events.Raw(types=types.UpdateTranscribedAudio))
    try:
        async with asyncio.timeout(budget.time_left()):
            for item, _ in targets:
                try:
                    await ctx.floodgate.acquire(label, "media", peer_key=str(cid))
                    result = await client(
                        functions.messages.TranscribeAudioRequest(peer=entity, msg_id=item["id"])
                    )
                except Exception as exc:
                    error = unwrap_error(exc, account=label, category="media", floodgate=ctx.floodgate)
                    item["transcript_error"] = error.code
                    if error.code in {"FLOOD_WAIT", "RATE_LIMITED", "PREMIUM_REQUIRED"}:
                        break
                    continue
                if result.pending:
                    item["transcript_pending"] = True
                    pending[item["id"], result.transcription_id] = item
                else:
                    _finish(item, result.text)

            while pending:
                update = await updates.get()
                target = pending.pop((update.msg_id, update.transcription_id), None)
                if target is not None:
                    _finish(target, update.text)
    except TimeoutError:
        pass
    finally:
        client.remove_event_handler(on_update)
    for item, _ in targets:
        if not any(key in item for key in ("transcript", "transcript_error", "transcript_pending")):
            item["transcript_skipped"] = "limit"
