"""Backwards-compatible re-export facade for decomposed read-only MCP tool modules."""

from __future__ import annotations

from tg_mcp.tools.chat_tools import tg_chats_impl
from tg_mcp.tools.message_tools import tg_messages_impl
from tg_mcp.tools.search_tools import tg_people_impl, tg_search_impl
from tg_mcp.tools.sql_tools import tg_sql_impl
from tg_mcp.tools.wait_tools import tg_wait_impl

__all__ = [
    "tg_chats_impl",
    "tg_messages_impl",
    "tg_people_impl",
    "tg_search_impl",
    "tg_sql_impl",
    "tg_wait_impl",
]
