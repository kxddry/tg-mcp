"""Append-only structured JSONL audit log for mutating Telegram actions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gramgrep.models import GramgrepError

if os.name == "nt":
    from gramgrep import windows_files

logger = logging.getLogger(__name__)


class AuditLogger:
    """Writes one JSON line per write action without logging message secrets or tokens."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def log(
        self,
        *,
        tool: str,
        action: str,
        account: str,
        chat_id: int | str | None = None,
        ok: bool | None = True,
        detail: dict[str, Any] | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "tool": tool,
            "action": action,
            "account": account,
            "chat_id": chat_id,
            "ok": ok,
        }
        if detail:
            record["detail"] = detail
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            if os.name == "nt":
                with windows_files.pinned_directory(self._path.parent, create=True):
                    fd = windows_files.open_fd(self._path, "a")
            else:
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(self._path, flags, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("Audit destination must be a regular file with one link.")
                if os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600:
                    os.fchmod(fh.fileno(), 0o600)
                fh.write(line)

    async def record(
        self,
        *,
        tool: str,
        action: str,
        account: str,
        chat_id: int | None,
        ok: bool | None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """A null outcome is a mandatory pre-write record. Never suggest retrying
        a committed mutation if its completion record cannot be appended."""
        try:
            await asyncio.to_thread(
                self.log, tool=tool, action=action, account=account, chat_id=chat_id, ok=ok, detail=detail
            )
        except Exception as exc:
            if ok is None:
                raise GramgrepError(
                    "AUDIT_UNAVAILABLE", "Could not log the operation before execution."
                ) from exc
            logger.error("Could not append audit outcome for %s/%s (%s)", tool, action, type(exc).__name__)

    @asynccontextmanager
    async def operation(
        self,
        *,
        tool: str,
        action: str,
        account: str,
        chat_id: int | None,
        detail: dict[str, Any],
    ) -> AsyncGenerator[None]:
        """Log an attempt before file or network I/O. Only include structured error codes."""

        async def emit(phase: str, ok: bool | None, error: str | None = None) -> None:
            fields = {**detail, "phase": phase}
            if error:
                fields["error"] = error
            await self.record(
                tool=tool, action=action, account=account, chat_id=chat_id, ok=ok, detail=fields
            )

        await emit("attempt", None)
        try:
            yield
        except (Exception, asyncio.CancelledError) as exc:
            await emit("failed", False, exc.code if isinstance(exc, GramgrepError) else type(exc).__name__)
            raise
        else:
            await emit("completed", True)
