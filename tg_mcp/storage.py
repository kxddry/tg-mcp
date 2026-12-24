"""Open private state databases before running schema migrations or enabling WAL."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Literal


def check_state_schema(db: sqlite3.Connection, role: Literal["mirror", "watch"]) -> None:
    """Check store identity without creating or changing any tables."""
    # A deployment may still point at an old database after the other path changed.
    tables = {r[0] for r in db.execute("SELECT lower(name) FROM sqlite_schema WHERE type='table'")}
    incompatible = {"sessions", "watches"} if role == "mirror" else {"sessions", "messages", "accounts"}
    if tables & incompatible:
        raise ValueError(f"The {role} database contains private tables from a different store.")


def open_state_db(path: Path, role: Literal["mirror", "watch"]) -> sqlite3.Connection:
    """Keep Telethon session data and webhook credentials out of the queryable mirror."""
    memory = str(path) == ":memory:"
    if not memory:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    db = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
    db.row_factory = sqlite3.Row
    try:
        check_state_schema(db, role)
        if not memory and os.name == "posix":
            path.chmod(0o600)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=5000")
        return db
    except BaseException:
        db.close()
        raise
