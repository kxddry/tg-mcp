"""Append-only structured JSONL audit log for mutating Telegram actions."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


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
        ok: bool = True,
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
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line)
