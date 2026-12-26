"""Shared runtime dependency container passed to all tool handlers."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from gramgrep.audit import AuditLogger
from gramgrep.config import AppConfig
from gramgrep.cursors import Cursors
from gramgrep.motion_cache import VideoCache
from gramgrep.security import ChatAccessPolicy, PathSandbox
from gramgrep.updates import UpdateChecker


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
    video_cache: VideoCache = field(default_factory=VideoCache)
    decode_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    folder_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    updates: UpdateChecker = field(init=False)
    _decoder: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(max_workers=1, thread_name_prefix="tg-decode"),
        init=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        self.updates = UpdateChecker(self.config.update_check, self.subscriptions)

    async def decode[T](self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """Reuse one allocator for large images and share the memory budget with FFmpeg."""
        async with self.decode_lock:
            job = asyncio.get_running_loop().run_in_executor(self._decoder, partial(fn, *args, **kwargs))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                # A running native decoder cannot be interrupted. Keep its temporary
                # file and tiles alive until it stops accessing them.
                with contextlib.suppress(Exception):
                    await asyncio.shield(job)
                raise

    def close_decoder(self) -> None:
        self._decoder.shutdown(wait=False, cancel_futures=True)
