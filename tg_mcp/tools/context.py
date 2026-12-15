"""Shared runtime dependency container passed to all tool handlers."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from tg_mcp.audit import AuditLogger
from tg_mcp.config import AppConfig
from tg_mcp.cursors import Cursors
from tg_mcp.security import ChatAccessPolicy, PathSandbox


@dataclass
class AppContext:
    config: AppConfig
    pool: Any  # ClientPool
    mirror: Any  # MirrorStore
    syncer: Any  # MirrorSyncer
    bus: Any  # EventBus
    floodgate: Any  # FloodGate
    policy: ChatAccessPolicy
    sandbox: PathSandbox
    audit: AuditLogger
    subscriptions: Any = None
    webhooks: Any = None
    started_at: float = field(default_factory=time.time)
    cursors: Cursors = field(default_factory=Cursors)
    decode_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    folder_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
