"""Append-only structured JSONL audit log for mutating Telegram actions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tg_mcp.models import TgMcpError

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
            self._path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self._path, flags, 0o600), "a", encoding="utf-8") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("Audit destination must be a regular, unlinked-to file.")
                if stat.S_IMODE(info.st_mode) != 0o600:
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
                raise TgMcpError(
                    "AUDIT_UNAVAILABLE", "Could not log the operation before execution."
                ) from exc
            logger.error("Could not append audit outcome for %s/%s (%s)", tool, action, type(exc).__name__)
