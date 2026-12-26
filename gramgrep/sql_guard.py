"""Read-only SQLite query sandbox for sql with authorizer, VM step limit, and size caps."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

from gramgrep.models import GramgrepError
from gramgrep.security import ChatAccessPolicy

_ALLOWED_AUTH_ACTIONS: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
)

_ALLOWED_TOP_KEYWORDS: frozenset[str] = frozenset({"SELECT", "WITH"})

_DENIED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "load_extension",
        "zeroblob",
        "randomblob",
    }
)

_ALLOWED_PRAGMA_TABLES: frozenset[str] = frozenset(
    {
        "pragma_table_info",
        "pragma_table_xinfo",
    }
)

_ALLOWED_PRAGMA_ACTIONS: frozenset[str] = frozenset(
    {
        "table_info",
        "table_xinfo",
    }
)

_FTS5_SYNTAX_HINT = (
    "Hint: wrap FTS5 terms containing -, @, :, / or + in double quotes (e.g. MATCH '\"gramgrep\"')."
)


def _format_sql_error(msg: str, sql: str) -> str:
    lower = msg.lower()
    if "fts5: syntax error" in lower or ("no such column" in lower and "fts" in sql.lower()):
        return f"{msg}. {_FTS5_SYNTAX_HINT}"
    return msg


def _scan_and_validate_sql(sql: str) -> str:
    """Validate that sql is a single read-only SELECT/WITH statement (allowing comments and trailing ';')."""
    if not isinstance(sql, str):
        raise GramgrepError("SQL_INVALID", "SQL query must be a string.")

    n = len(sql)
    i = 0
    seen_semi = False
    has_code = False
    first_keyword: str | None = None

    while i < n:
        ch = sql[i]

        # Skip whitespace
        if ch.isspace():
            i += 1
            continue

        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                raise GramgrepError("SQL_INVALID", "Unterminated block comment in SQL query.")
            i = end + 2
            continue

        # Any real token after a semicolon means multi-statement SQL
        if seen_semi:
            raise GramgrepError("SQL_MULTI_STATEMENT", "Only a single SQL statement is allowed.")

        if ch == ";":
            if not has_code:
                raise GramgrepError("SQL_INVALID", "SQL query must not be empty.")
            seen_semi = True
            i += 1
            continue

        has_code = True

        # Quoted strings and identifiers
        if ch in ("'", '"', "`"):
            quote_char = ch
            i += 1
            while i < n:
                if sql[i] == quote_char:
                    if i + 1 < n and sql[i + 1] == quote_char:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                raise GramgrepError("SQL_INVALID", "Unterminated quoted literal in SQL query.")
            if first_keyword is None:
                first_keyword = ""
            continue

        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                raise GramgrepError("SQL_INVALID", "Unterminated bracket identifier in SQL query.")
            i = end + 1
            if first_keyword is None:
                first_keyword = ""
            continue

        # Capture leading keyword (skipping leading opening parens such as `(SELECT 1)`)
        if first_keyword is None:
            if ch == "(":
                i += 1
                continue
            if ch.isalpha() or ch == "_":
                start = i
                i += 1
                while i < n and (sql[i].isalnum() or sql[i] == "_"):
                    i += 1
                first_keyword = sql[start:i].upper()
                continue
            first_keyword = ""

        i += 1

    if not has_code:
        raise GramgrepError("SQL_INVALID", "SQL query must not be empty.")

    if first_keyword not in _ALLOWED_TOP_KEYWORDS:
        raise GramgrepError(
            "SQL_FORBIDDEN",
            f"Only read-only SELECT and WITH queries are allowed (got '{first_keyword or 'UNKNOWN'}').",
        )

    return sql


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


def _authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    dbname: str | None,
    trigger: str | None,
) -> int:
    del trigger
    if action == sqlite3.SQLITE_READ:
        # Block table-valued PRAGMA functions except read-only schema introspection tables.
        if arg1 and arg1.lower().startswith("pragma_"):
            if arg1.lower() in _ALLOWED_PRAGMA_TABLES:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    if action == sqlite3.SQLITE_FUNCTION:
        if arg2 and arg2.lower() in _DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    if action in _ALLOWED_AUTH_ACTIONS:
        return sqlite3.SQLITE_OK

    # SQLite FTS5 executes `PRAGMA main.data_version` internally to validate its
    # shadow-table config cache. Top-level PRAGMA statements and non-allowlisted
    # pragma_* tables are blocked separately above.
    if action == sqlite3.SQLITE_PRAGMA:
        if arg1 == "data_version" and arg2 is None and dbname == "main":
            return sqlite3.SQLITE_OK
        if arg1 is not None and arg1.lower() in _ALLOWED_PRAGMA_ACTIONS and dbname in (None, "main"):
            return sqlite3.SQLITE_OK

    return sqlite3.SQLITE_DENY


def execute_readonly_sql(
    db_path: Path | str,
    sql: str,
    params: list[Any] | dict[str, Any] | None = None,
    *,
    max_rows: int = 200,
    max_bytes: int = 65536,
    step_limit: int = 500_000,
    policy: ChatAccessPolicy | None = None,
    allowed_chat_policy: ChatAccessPolicy | None = None,
) -> dict[str, Any]:
    """Execute a single read-only SQL query against the mirror SQLite DB with strict sandboxing."""
    effective_policy = policy if policy is not None else allowed_chat_policy
    if effective_policy is not None and effective_policy.enabled:
        raise GramgrepError(
            "SQL_DISABLED_WITH_CHAT_ALLOWLIST",
            "sql is disabled when TELEGRAM_ALLOWED_CHAT_IDS is active; use chats and messages.",
        )

    if max_rows < 1:
        raise GramgrepError("SQL_INVALID", "max_rows must be >= 1.")
    if max_bytes < 1:
        raise GramgrepError("SQL_INVALID", "max_bytes must be >= 1.")
    if step_limit < 1:
        raise GramgrepError("SQL_INVALID", "step_limit must be >= 1.")

    validated_sql = _scan_and_validate_sql(sql)

    if params is not None and not isinstance(params, (list, tuple, dict)):
        raise GramgrepError("SQL_INVALID_PARAMS", "SQL params must be a list, tuple, or dict.")

    path = Path(db_path)
    if not path.exists():
        raise GramgrepError("MIRROR_UNAVAILABLE", f"Mirror database does not exist: {path}")

    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0, isolation_level=None)
    cursor: sqlite3.Cursor | None = None

    try:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max(max_bytes * 4, 262_144))
        conn.setlimit(sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH, 512)
        conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 200)
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(_authorizer)

        interval = min(5000, max(1, step_limit))
        steps = 0
        step_limit_hit = False

        def _progress() -> int:
            nonlocal steps, step_limit_hit
            steps += interval
            if steps > step_limit:
                step_limit_hit = True
                return 1
            return 0

        conn.set_progress_handler(_progress, interval)

        cursor = conn.cursor()
        try:
            if params is None:
                cursor.execute(validated_sql)
            else:
                cursor.execute(validated_sql, params)
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            lower = msg.lower()
            errcode = getattr(exc, "sqlite_errorcode", None)
            if step_limit_hit or errcode == sqlite3.SQLITE_INTERRUPT or "interrupted" in lower:
                raise GramgrepError(
                    "SQL_STEP_LIMIT",
                    f"SQL query exceeded VM step limit ({step_limit}).",
                ) from exc
            if (
                errcode in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY)
                or "not authorized" in lower
                or "authorization denied" in lower
                or "prohibited" in lower
            ):
                raise GramgrepError("SQL_FORBIDDEN", f"SQL operation denied: {msg}") from exc
            raise GramgrepError("SQL_ERROR", _format_sql_error(msg, validated_sql)) from exc
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            lower = msg.lower()
            errcode = getattr(exc, "sqlite_errorcode", None)
            if (
                errcode in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY)
                or "not authorized" in lower
                or "authorization denied" in lower
                or "prohibited" in lower
            ):
                raise GramgrepError("SQL_FORBIDDEN", f"SQL operation denied: {msg}") from exc
            raise GramgrepError("SQL_ERROR", _format_sql_error(msg, validated_sql)) from exc
        except sqlite3.ProgrammingError as exc:
            raise GramgrepError("SQL_ERROR", str(exc)) from exc

        columns = [desc[0] for desc in (cursor.description or ())]
        base_overhead = len(
            json.dumps(
                {"columns": columns, "rows": [], "returned": 0, "truncated": True},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        # Reserve a small constant margin for growing integer digits in "returned"
        used_bytes = base_overhead + 8
        rows: list[list[Any]] = []
        truncated = False

        try:
            while True:
                raw_row = cursor.fetchone()
                if raw_row is None:
                    break
                if len(rows) >= max_rows:
                    truncated = True
                    break
                row = [_json_safe(v) for v in raw_row]
                row_bytes = len(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ) + (1 if rows else 0)
                if used_bytes + row_bytes > max_bytes:
                    truncated = True
                    break
                rows.append(row)
                used_bytes += row_bytes
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
            msg = str(exc)
            lower = msg.lower()
            errcode = getattr(exc, "sqlite_errorcode", None)
            if step_limit_hit or errcode == sqlite3.SQLITE_INTERRUPT or "interrupted" in lower:
                raise GramgrepError(
                    "SQL_STEP_LIMIT",
                    f"SQL query exceeded VM step limit ({step_limit}).",
                ) from exc
            raise GramgrepError("SQL_ERROR", _format_sql_error(msg, validated_sql)) from exc

        return {
            "columns": columns,
            "rows": rows,
            "returned": len(rows),
            "truncated": truncated,
        }
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except sqlite3.Error:
                pass
        try:
            conn.close()
        except sqlite3.Error:
            pass
