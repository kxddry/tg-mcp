"""MCP server factory wiring runtime dependencies, lifespan, and tool registration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server import CacheHint, MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.types import CallToolResult, InputRequiredResult, Tool

from gramgrep import __version__
from gramgrep.audit import AuditLogger
from gramgrep.auto_stt import AutoTranscriber
from gramgrep.clients import ClientPool
from gramgrep.config import AppConfig
from gramgrep.event_bus import EventBus
from gramgrep.floodgate import FloodGate
from gramgrep.mirror import MirrorStore
from gramgrep.security import ChatAccessPolicy, PathSandbox
from gramgrep.syncer import MirrorSyncer
from gramgrep.tools.context import AppContext
from gramgrep.tools.registry import (
    build_server_instructions,
    register_resources,
    register_tools,
)
from gramgrep.webhooks import WatchStore, WebhookConfig, WebhookDispatcher

logger = logging.getLogger(__name__)


class TelegramServer(MCPServer[AppContext]):
    """Keep the wire contract closed. The SDK's argument model ignores extra fields."""

    _argument_names: dict[str, frozenset[str]] | None = None

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        names = {}
        for tool in tools:
            tool.input_schema["additionalProperties"] = False
            names[tool.name] = frozenset(tool.input_schema["properties"])
        self._argument_names = names
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[AppContext, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        # A caller need not perform tools/list before calling a tool.
        if self._argument_names is None:
            await self.list_tools()
        allowed = (self._argument_names or {}).get(name)
        if allowed is not None and arguments.keys() - allowed:
            raise ToolError(f"Unknown argument for {name}. Check the tool schema before retrying.")
        return await super().call_tool(name, arguments, context)


def build_server(
    config: AppConfig,
    *,
    client_factory: Any = None,
    start_syncer: bool = True,
) -> tuple[MCPServer[AppContext], AppContext]:
    """Instantiate all runtime components, create MCPServer, and register allowed tools."""
    floodgate = FloodGate()
    bus = EventBus()
    subscriptions = InMemorySubscriptionBus()
    policy = ChatAccessPolicy(config.security.allowed_chat_rules)
    sandbox = PathSandbox(
        config.security.allowed_roots,
        download_subdir=config.security.download_subdir,
        protected=config.protected_files(),
    )
    audit = AuditLogger(config.security.audit_log_path)
    mirror = MirrorStore(
        config.mirror.db_path,
        retention_days=config.mirror.retention_days,
    )
    watch_store: WatchStore | None = None
    webhooks: WebhookDispatcher | None = None
    if config.webhooks is not None and "watch" in config.security.exposed_tools:
        wh_cfg = WebhookConfig(
            db_path=config.webhooks.db_path,
            allowed_hosts=config.webhooks.allowed_hosts,
            allow_http_loopback=config.webhooks.allow_http_loopback,
            request_timeout_sec=config.webhooks.request_timeout_sec,
            max_watches=config.webhooks.max_watches,
        )
        try:
            watch_store = WatchStore(wh_cfg.db_path)
        except BaseException:
            mirror.close()
            raise
        webhooks = WebhookDispatcher(
            store=watch_store,
            config=wh_cfg,
            policy=policy,
            audit=audit,
        )
    pool = ClientPool(config, floodgate=floodgate, client_factory=client_factory)
    syncer = MirrorSyncer(
        pool=pool,
        mirror=mirror,
        bus=bus,
        floodgate=floodgate,
        policy=policy,
        config=config.mirror,
        subscriptions=subscriptions,
        webhooks=webhooks,
    )
    ctx = AppContext(
        config=config,
        pool=pool,
        mirror=mirror,
        syncer=syncer,
        bus=bus,
        floodgate=floodgate,
        policy=policy,
        sandbox=sandbox,
        audit=audit,
        subscriptions=subscriptions,
        webhooks=webhooks,
    )

    if config.transcribe.auto_chats:
        syncer.auto_stt = AutoTranscriber(ctx)

    @asynccontextmanager
    async def lifespan(_server: MCPServer[AppContext]) -> AsyncGenerator[AppContext]:
        update_task = None
        try:
            if webhooks is not None:
                await webhooks.start()
            await pool.start()
            if start_syncer:
                await syncer.start()
            if config.update_check == "daily":
                update_task = asyncio.create_task(ctx.updates.monitor(), name="tg-update-check")
            yield ctx
        finally:
            if update_task is not None:
                update_task.cancel()
                await asyncio.gather(update_task, return_exceptions=True)
            try:
                await syncer.stop()
            except Exception:
                logger.exception("Error stopping mirror syncer")
            if webhooks is not None:
                try:
                    await webhooks.stop()
                except Exception:
                    logger.exception("Error stopping webhook dispatcher")
            try:
                await pool.stop()
            except Exception:
                logger.exception("Error stopping Telegram client pool")
            ctx.close_decoder()
            if watch_store is not None:
                try:
                    watch_store.close()
                except Exception:
                    logger.exception("Error closing webhook watch store")
            try:
                mirror.close()
            except Exception:
                logger.exception("Error closing SQLite mirror store")

    server = TelegramServer(
        name="telegram",
        version=__version__,
        instructions=build_server_instructions(config),
        lifespan=lifespan,
        cache_hints={
            "tools/list": CacheHint(ttl_ms=300_000, scope="private"),
            "resources/list": CacheHint(ttl_ms=300_000, scope="private"),
            "server/discover": CacheHint(ttl_ms=300_000, scope="private"),
        },
        subscriptions=subscriptions,
    )
    register_tools(server, ctx)
    register_resources(server, ctx)
    return server, ctx
