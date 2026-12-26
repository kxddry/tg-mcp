"""Read-only SQL/FTS5 mirror query tool implementation: sql."""

from __future__ import annotations

import asyncio
from typing import Any

from gramgrep.models import CallTimer, GramgrepError, ok_response
from gramgrep.security import require_tool_enabled
from gramgrep.tools.context import AppContext


async def tg_sql_impl(
    ctx: AppContext,
    *,
    timer: CallTimer,
    sql: str,
    params: list[Any] | dict[str, Any] | None = None,
    max_rows: int = 200,
) -> str:
    require_tool_enabled(ctx.config.security, "sql")
    if not sql or not sql.strip():
        raise GramgrepError("INVALID_ARGUMENT", "SQL query must not be empty.")
    if ctx.policy.enabled:
        raise GramgrepError(
            "SQL_DISABLED_WITH_CHAT_ALLOWLIST",
            "sql is disabled when TELEGRAM_ALLOWED_CHAT_IDS is set; use chats and messages.",
        )

    from gramgrep.sql_guard import execute_readonly_sql

    effective_max = max(1, min(int(max_rows), ctx.config.mirror.sql_max_rows))
    result = await asyncio.to_thread(
        execute_readonly_sql,
        ctx.config.mirror.db_path,
        sql,
        params,
        max_rows=effective_max,
        max_bytes=ctx.config.mirror.sql_max_bytes,
        step_limit=ctx.config.mirror.sql_step_limit,
        allowed_chat_policy=ctx.policy,
    )
    rows = result.get("rows", [])
    return ok_response(
        {"columns": result.get("columns", []), "rows": rows},
        timer=timer,
        returned=result.get("returned", len(rows)),
        truncated=bool(result.get("truncated", False)),
    )
