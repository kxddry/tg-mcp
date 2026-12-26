"""Health and diagnostics tool implementation: health."""

from __future__ import annotations

import asyncio
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from gramgrep.models import CallTimer, ok_response
from gramgrep.tools.context import AppContext


def _rss_mb() -> float:
    """Return current process resident memory in MiB."""
    if sys.platform == "win32":
        from win32api import GetCurrentProcess
        from win32process import GetProcessMemoryInfo

        return round(GetProcessMemoryInfo(GetCurrentProcess())["WorkingSetSize"] / 1024**2, 2)

    import resource

    try:
        status_path = Path("/proc/self/status")
        if status_path.exists():
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(int(parts[1]) / 1024.0, 2)
    except Exception:
        pass
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB; macOS reports bytes.
    if sys.platform == "darwin":
        return round(usage / (1024.0 * 1024.0), 2)
    return round(usage / 1024.0, 2)


async def tg_health_impl(ctx: AppContext, *, timer: CallTimer, check_updates: bool = False) -> str:
    if check_updates:
        # A short tool deadline should still leave time for local diagnostics.
        with suppress(TimeoutError):
            async with asyncio.timeout(timer.timeout_sec * 0.8 if timer.timeout_sec else None):
                await ctx.updates.check()
    accounts = ctx.pool.account_statuses() if ctx.pool is not None else []
    mirror_stats: dict[str, Any] = await asyncio.to_thread(ctx.mirror.stats) if ctx.mirror is not None else {}
    syncer_status: dict[str, Any] = ctx.syncer.status() if ctx.syncer is not None else {}
    floodgate_status: dict[str, Any] = ctx.floodgate.status_all() if ctx.floodgate is not None else {}

    bus = ctx.bus
    bus_events = getattr(bus, "_events", None) if bus is not None else None
    if bus_events is not None:
        buffered_events = len(bus_events)
    elif bus is not None and hasattr(bus, "__len__"):
        try:
            buffered_events = len(bus)
        except Exception:
            buffered_events = 0
    else:
        buffered_events = 0

    data: dict[str, Any] = {
        "updates": ctx.updates.status(),
        "default_account": ctx.config.default_account,
        "accounts": accounts,
        "mirror": mirror_stats,
        "video_cache": ctx.video_cache.status(),
        "mirror_config": {
            "boot_chats": ctx.config.mirror.boot_chats,
            "dialog_limit": ctx.config.mirror.dialog_limit,
            "boot_messages_per_chat": ctx.config.mirror.boot_messages_per_chat,
            "retention_days": ctx.config.mirror.retention_days,
            "periodic_refresh_sec": ctx.config.mirror.periodic_refresh_sec,
        },
        "syncer": syncer_status,
        "floodgate": floodgate_status,
        "event_bus": {
            "boot_id": getattr(bus, "boot_id", None) if bus is not None else None,
            "last_seq": getattr(bus, "last_seq", 0) if bus is not None else 0,
            "buffered": buffered_events,
        },
        "webhooks": (
            await asyncio.to_thread(ctx.webhooks.status)
            if ctx.webhooks is not None and callable(getattr(ctx.webhooks, "status", None))
            else {"enabled": False}
        ),
        "transcribe": {
            "configured": ctx.config.transcribe.configured,
            "include_transcripts": ctx.config.transcribe.include_transcripts,
            "telegram_on_read": ctx.config.telegram_voice_enabled,
            "priority": ctx.config.transcribe.priority,
            "auto_stt_scope_count": len(ctx.config.transcribe.auto_chats),
            "engine": ctx.config.transcribe.engine,
            "model": ctx.config.transcribe.model,
            "timestamp_model": ctx.config.transcribe.timestamp_model,
        },
        "security": {
            "exposed_tools": sorted(ctx.config.tool_name(t) for t in ctx.config.security.registered_tools),
            "tool_prefix": ctx.config.tool_prefix,
            "chat_allowlist_enabled": ctx.policy.enabled,
            "allow_media_download": ctx.config.security.allow_media_download,
            "allow_file_send": ctx.config.security.allow_file_send,
        },
        "process": {
            "uptime_sec": round(max(0.0, time.time() - ctx.started_at), 2),
            "rss_mb": _rss_mb(),
        },
    }
    return ok_response(data, timer=timer)
