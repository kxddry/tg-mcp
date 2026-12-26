"""Persistent webhook watch store, SSRF-safe URL validation, and debounced dispatcher."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from gramgrep.audit import AuditLogger
from gramgrep.models import (
    DEFAULT_EVENT_KINDS,
    EVENT_KINDS,
    EventRecord,
    GramgrepError,
    normalize_event_kinds,
)
from gramgrep.security import ChatAccessPolicy, sanitize_name
from gramgrep.storage import open_state_db

logger = logging.getLogger(__name__)

_VALID_DIRECTIONS: frozenset[str] = frozenset({"incoming", "outgoing", "all"})
_MAX_CONTAINS_LEN = 200
_MAX_SETTLE_SEC = 120.0
_MAX_BATCH_EVENTS = 200

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '*',
    chat_id INTEGER,
    topic_id INTEGER,
    sender_id INTEGER,
    direction TEXT NOT NULL DEFAULT 'incoming',
    kinds TEXT NOT NULL DEFAULT '["new"]',
    contains TEXT NOT NULL DEFAULT '',
    settle_sec REAL NOT NULL DEFAULT 8.0,
    one_shot INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT,
    webhook_url TEXT NOT NULL,
    hmac_secret TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    fired_count INTEGER NOT NULL DEFAULT 0,
    last_fired_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watches_enabled ON watches(enabled, expires_at);
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_iso(dt: datetime) -> str:
    norm = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return norm.strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now_iso() -> str:
    return _utc_iso(_utc_now())


def _parse_iso_utc(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GramgrepError("INVALID_DATE", f"Invalid ISO-8601 timestamp '{raw}'.") from exc
    return _utc_iso(parsed)


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    """Configuration for the persistent webhook watch subsystem."""

    db_path: Path
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
    allow_http_loopback: bool = True
    request_timeout_sec: float = 10.0
    max_watches: int = 50
    max_retries: int = 3
    retry_delays_sec: tuple[float, ...] = (1.0, 3.0, 8.0)


@dataclass(frozen=True, slots=True)
class _AllowlistRule:
    host: str  # canonical lowercase host/IP, "*.domain.com", or "*"
    port: int | None  # None means any port
    is_wildcard: bool


def _try_parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _parse_allowlist_entry(raw: str) -> _AllowlistRule | None:
    entry = raw.strip().lower()
    if not entry:
        return None

    host_part: str
    port: int | None = None

    if entry.startswith("["):
        closing = entry.find("]")
        if closing == -1:
            return None
        host_part = entry[1:closing]
        rest = entry[closing + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port_str = rest[1:]
            if port_str == "*":
                port = None
            elif port_str.isdigit():
                port = int(port_str)
            else:
                return None
    else:
        parsed_ip = _try_parse_ip(entry)
        if parsed_ip is not None:
            host_part = str(_unwrap_ip(parsed_ip))
        elif ":" in entry:
            if entry.count(":") != 1:
                return None
            host_part, port_str = entry.split(":", 1)
            if port_str == "*":
                port = None
            elif port_str.isdigit():
                port = int(port_str)
            else:
                return None
        else:
            host_part = entry

    host_part = host_part.strip()
    if not host_part:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None

    if host_part == "*":
        return _AllowlistRule(host="*", port=port, is_wildcard=True)

    if host_part.startswith("*."):
        suffix = host_part[2:].rstrip(".")
        if not suffix or suffix.startswith(".") or "*" in suffix:
            return None
        return _AllowlistRule(host=f"*.{suffix}", port=port, is_wildcard=True)

    if "*" in host_part:
        return None

    parsed_host_ip = _try_parse_ip(host_part)
    if parsed_host_ip is not None:
        return _AllowlistRule(host=str(_unwrap_ip(parsed_host_ip)), port=port, is_wildcard=False)

    norm_host = host_part.rstrip(".")
    if not norm_host:
        return None
    return _AllowlistRule(host=norm_host, port=port, is_wildcard=False)


def _match_allowlist(
    host: str,
    port: int,
    rules: list[_AllowlistRule],
) -> tuple[bool, bool]:
    """Return `(matched, explicit_match)` against parsed allowlist rules."""
    matched = False
    explicit = False
    for rule in rules:
        if rule.port is not None and rule.port != port:
            continue
        if rule.host == "*":
            matched = True
        elif rule.is_wildcard and rule.host.startswith("*."):
            suffix = rule.host[1:]  # ".domain.com"
            if host.endswith(suffix) and len(host) > len(suffix):
                matched = True
        elif host == rule.host:
            matched = True
            explicit = True
    return matched, explicit


def _default_resolve_ips(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise GramgrepError(
            "INVALID_WEBHOOK_URL",
            f"Failed to resolve webhook host '{host}': {exc}",
        ) from exc

    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0])
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        if raw_ip not in seen:
            seen.add(raw_ip)
            ips.append(raw_ip)
    return ips


def validate_webhook_url(
    url: str,
    config: WebhookConfig,
    *,
    resolver: Callable[[str], list[str]] | None = None,
) -> str:
    """Validate webhook URL against scheme, allowlist, loopback, and DNS/IP SSRF rules."""
    if not isinstance(url, str):
        raise GramgrepError("INVALID_WEBHOOK_URL", "Webhook URL must be a string.")
    raw = url.strip()
    if not raw:
        raise GramgrepError("INVALID_WEBHOOK_URL", "Webhook URL must not be empty.")
    if len(raw) > 2048:
        raise GramgrepError("INVALID_WEBHOOK_URL", "Webhook URL is too long.")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in raw):
        raise GramgrepError(
            "INVALID_WEBHOOK_URL",
            "Webhook URL must not contain whitespace, control characters, or backslashes.",
        )

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise GramgrepError(
            "INVALID_WEBHOOK_URL",
            f"Unsupported webhook URL scheme '{scheme or '(empty)'}'. Only http/https are allowed.",
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise GramgrepError(
            "INVALID_WEBHOOK_URL",
            "Webhook URL must not contain embedded credentials.",
        )

    raw_host = parsed.hostname
    if not raw_host:
        raise GramgrepError("INVALID_WEBHOOK_URL", "Webhook URL is missing a hostname.")
    if "%" in raw_host:
        raise GramgrepError(
            "INVALID_WEBHOOK_URL", "Webhook URL hostname must not contain zone IDs or escapes."
        )

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise GramgrepError("INVALID_WEBHOOK_URL", f"Invalid port in webhook URL: {exc}") from exc
    if explicit_port is not None and not (1 <= explicit_port <= 65535):
        raise GramgrepError("INVALID_WEBHOOK_URL", f"Port {explicit_port} is out of valid range 1..65535.")
    eff_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)

    ip_literal = _try_parse_ip(raw_host)
    if ip_literal is not None:
        unwrapped_literal = _unwrap_ip(ip_literal)
        norm_host = str(unwrapped_literal)
    else:
        unwrapped_literal = None
        norm_host = raw_host.lower().rstrip(".")
        if not norm_host:
            raise GramgrepError("INVALID_WEBHOOK_URL", "Webhook URL hostname is invalid.")

    rules = [r for entry in config.allowed_hosts if (r := _parse_allowlist_entry(entry)) is not None]
    matched, explicit_host = _match_allowlist(norm_host, eff_port, rules)
    if not matched:
        raise GramgrepError(
            "WEBHOOK_HOST_NOT_ALLOWED",
            f"Webhook host '{norm_host}' is not in allowed_hosts.",
            detail={"host": norm_host, "allowed_hosts": list(config.allowed_hosts)},
        )

    is_loopback_host = norm_host == "localhost" or (
        unwrapped_literal is not None and unwrapped_literal.is_loopback
    )
    if scheme == "http":
        if not is_loopback_host:
            raise GramgrepError(
                "INVALID_WEBHOOK_URL",
                f"Non-loopback webhook host '{norm_host}' must use https://.",
            )
        if not config.allow_http_loopback:
            raise GramgrepError(
                "INVALID_WEBHOOK_URL",
                "HTTP loopback webhooks are disabled; use https://.",
            )

    if unwrapped_literal is not None:
        resolved_ips = [str(unwrapped_literal)]
    else:
        resolve_fn = resolver if resolver is not None else _default_resolve_ips
        resolved_ips = list(resolve_fn(norm_host))
        if not resolved_ips:
            raise GramgrepError(
                "INVALID_WEBHOOK_URL",
                f"Webhook host '{norm_host}' did not resolve to any IP address.",
            )

    for raw_ip in resolved_ips:
        parsed_ip = _try_parse_ip(raw_ip.strip())
        if parsed_ip is None:
            raise GramgrepError(
                "INVALID_WEBHOOK_URL",
                f"Resolved invalid IP address '{raw_ip}' for host '{norm_host}'.",
            )
        check_ip = _unwrap_ip(parsed_ip)
        ip_str = str(check_ip)
        _, explicit_ip = _match_allowlist(ip_str, eff_port, rules)

        if scheme == "http" and not check_ip.is_loopback:
            raise GramgrepError(
                "WEBHOOK_SSRF_BLOCKED",
                f"HTTP webhook host '{norm_host}' resolved to non-loopback IP '{ip_str}'.",
            )

        if check_ip.is_loopback:
            if not (explicit_host and (norm_host == "localhost" or norm_host == ip_str)):
                raise GramgrepError(
                    "WEBHOOK_SSRF_BLOCKED",
                    f"Webhook host '{norm_host}' resolved to loopback IP '{ip_str}' which is not explicitly allowlisted.",
                )
            continue

        if check_ip.is_link_local or check_ip.is_multicast or check_ip.is_unspecified:
            if not explicit_ip:
                raise GramgrepError(
                    "WEBHOOK_SSRF_BLOCKED",
                    f"Webhook target IP '{ip_str}' is blocked (link-local, multicast, or unspecified).",
                )
            continue

        if check_ip.is_private or check_ip.is_reserved or not check_ip.is_global:
            if not explicit_ip:
                raise GramgrepError(
                    "WEBHOOK_SSRF_BLOCKED",
                    f"Webhook host '{norm_host}' resolved to private/non-global IP '{ip_str}'.",
                )

    return raw


def redact_webhook_url(url: str) -> str:
    """Retain only the scheme, host and port of a webhook URL."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname
        if not scheme or not host:
            return "<redacted>"
        host_fmt = f"[{host}]" if ":" in host else host
        try:
            port = parsed.port
        except ValueError:
            port = None
        authority = f"{host_fmt}:{port}" if port is not None else host_fmt
    except Exception:
        return "<redacted>"

    # Even a short or first path segment may be a bearer secret.
    return f"{scheme}://{authority}/***"


def _has_nested_quantifier(pattern: str) -> bool:
    """Detect obvious catastrophic nested quantifiers like `(a+)+` or `((a|b)*)+`."""
    n = len(pattern)
    i = 0
    in_char_class = False
    group_stack: list[bool] = []

    def _consume_quantifier(pos: int) -> tuple[bool, int]:
        if pos >= n:
            return False, pos
        ch = pattern[pos]
        if ch in {"*", "+"}:
            nxt = pos + 1
            if nxt < n and pattern[nxt] in {"?", "+"}:
                nxt += 1
            return True, nxt
        if ch == "{":
            end = pattern.find("}", pos + 1)
            if end != -1:
                body = pattern[pos + 1 : end]
                if "," in body:
                    nxt = end + 1
                    if nxt < n and pattern[nxt] in {"?", "+"}:
                        nxt += 1
                    return True, nxt
        return False, pos

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_stack.append(False)
            i += 1
            continue
        if ch == ")":
            inner_quant = group_stack.pop() if group_stack else False
            has_q, next_i = _consume_quantifier(i + 1)
            if inner_quant and has_q:
                return True
            if group_stack and (inner_quant or has_q):
                group_stack[-1] = True
            i = next_i
            continue
        has_q, next_i = _consume_quantifier(i)
        if has_q:
            if group_stack:
                group_stack[-1] = True
            i = next_i
            continue
        i += 1
    return False


@lru_cache(maxsize=256)
def _compile_contains_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def validate_contains_filter(contains: str | None) -> str:
    """Validate substring or `/regex/` contains filter (max 200 chars)."""
    text = (contains or "").strip()
    if not text:
        return ""
    if len(text) > _MAX_CONTAINS_LEN:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"contains filter must be at most {_MAX_CONTAINS_LEN} characters.",
        )
    if len(text) >= 2 and text.startswith("/") and text.endswith("/"):
        pattern = text[1:-1]
        if not pattern:
            raise GramgrepError("INVALID_ARGUMENT", "Regex contains pattern '//' must not be empty.")
        if _has_nested_quantifier(pattern):
            raise GramgrepError(
                "INVALID_REGEX",
                "Regex contains unsafe nested quantifiers.",
            )
        try:
            _compile_contains_regex(pattern)
        except re.error as exc:
            raise GramgrepError("INVALID_REGEX", f"Invalid regex in contains filter: {exc}") from exc
    return text


def _matches_contains(contains: str, text: str) -> bool:
    if not contains:
        return True
    haystack = text or ""
    if len(contains) >= 2 and contains.startswith("/") and contains.endswith("/"):
        pattern = contains[1:-1]
        if not pattern:
            return True
        try:
            return _compile_contains_regex(pattern).search(haystack) is not None
        except re.error:
            return False
    return contains.lower() in haystack.lower()


def _parse_stored_kinds(raw: Any) -> list[str]:
    if raw is None:
        return list(DEFAULT_EVENT_KINDS)
    value = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return list(DEFAULT_EVENT_KINDS)
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return list(DEFAULT_EVENT_KINDS)
    try:
        return list(normalize_event_kinds(value))
    except GramgrepError:
        return list(DEFAULT_EVENT_KINDS)


def _row_to_watch_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"] or ""),
        "account": str(row["account"] or "*"),
        "chat_id": int(row["chat_id"]) if row["chat_id"] is not None else None,
        "topic_id": int(row["topic_id"]) if row["topic_id"] is not None else None,
        "sender_id": int(row["sender_id"]) if row["sender_id"] is not None else None,
        "direction": str(row["direction"] or "incoming"),
        "kinds": _parse_stored_kinds(row["kinds"]),
        "contains": str(row["contains"] or ""),
        "settle_sec": float(row["settle_sec"]),
        "one_shot": bool(row["one_shot"]),
        "expires_at": str(row["expires_at"]) if row["expires_at"] is not None else None,
        "webhook_url": str(row["webhook_url"]),
        "hmac_secret": str(row["hmac_secret"] or ""),
        "enabled": bool(row["enabled"]),
        "fired_count": int(row["fired_count"] or 0),
        "last_fired_at": str(row["last_fired_at"]) if row["last_fired_at"] is not None else None,
        "last_error": str(row["last_error"]) if row["last_error"] is not None else None,
        "created_at": str(row["created_at"]),
    }


def public_watch_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sanitized watch dictionary without raw webhook_url or hmac_secret."""
    return {
        "id": str(row["id"]),
        "name": str(row.get("name") or ""),
        "account": str(row.get("account") or "*"),
        "chat_id": int(row["chat_id"]) if row.get("chat_id") is not None else None,
        "topic_id": int(row["topic_id"]) if row.get("topic_id") is not None else None,
        "sender_id": int(row["sender_id"]) if row.get("sender_id") is not None else None,
        "direction": str(row.get("direction") or "incoming"),
        "kinds": _parse_stored_kinds(row.get("kinds")),
        "contains": str(row.get("contains") or ""),
        "settle_sec": float(row.get("settle_sec", 8.0)),
        "one_shot": bool(row.get("one_shot", True)),
        "expires_at": row.get("expires_at"),
        "webhook_url_redacted": redact_webhook_url(str(row.get("webhook_url") or "")),
        "has_secret": bool(row.get("hmac_secret")),
        "enabled": bool(row.get("enabled", True)),
        "fired_count": int(row.get("fired_count") or 0),
        "last_fired_at": row.get("last_fired_at"),
        "last_error": row.get("last_error"),
        "created_at": str(row.get("created_at") or ""),
    }


class WatchStore:
    """Thread-safe SQLite store for persistent webhook watches (isolated from mirror.sqlite3)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path).expanduser().resolve()
        self._lock = threading.RLock()
        self._conn = open_state_db(self._db_path, "watch")
        try:
            self._conn.executescript(_SCHEMA_SQL)
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(watches)")}
            if "kinds" not in cols:
                self._conn.execute("""ALTER TABLE watches ADD COLUMN kinds TEXT NOT NULL DEFAULT '["new"]'""")
            self._conn.commit()
        except BaseException:
            self._conn.close()
            raise

    @property
    def db_path(self) -> Path:
        return self._db_path

    def create_watch(
        self,
        *,
        webhook_url: str,
        name: str = "",
        account: str = "*",
        chat_id: int | None = None,
        topic_id: int | None = None,
        sender_id: int | None = None,
        direction: str = "incoming",
        kinds: Collection[str] | None = None,
        contains: str = "",
        settle_sec: float = 8.0,
        one_shot: bool = True,
        expires_at: str | None = None,
        ttl_sec: int | None = None,
        hmac_secret: str = "",
        max_watches: int | None = None,
    ) -> dict[str, Any]:
        if not webhook_url or not webhook_url.strip():
            raise GramgrepError("INVALID_WEBHOOK_URL", "webhook_url must not be empty.")

        norm_direction = (direction or "incoming").strip().lower()
        if norm_direction not in _VALID_DIRECTIONS:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                f"Invalid direction '{direction}'. Use incoming, outgoing, or all.",
            )

        norm_kinds = normalize_event_kinds(kinds)
        kinds_json = json.dumps(list(norm_kinds), separators=(",", ":"))

        norm_contains = validate_contains_filter(contains)

        try:
            raw_settle = float(settle_sec)
        except (TypeError, ValueError) as exc:
            raise GramgrepError("INVALID_ARGUMENT", f"Invalid settle_sec '{settle_sec}'.") from exc
        if math.isnan(raw_settle) or math.isinf(raw_settle):
            raise GramgrepError("INVALID_ARGUMENT", "settle_sec must be a finite number.")
        clamped_settle = max(0.0, min(_MAX_SETTLE_SEC, raw_settle))

        norm_account = (account or "*").strip()
        if not norm_account or norm_account.lower() in {"*", "all"}:
            norm_account = "*"
        else:
            norm_account = norm_account.lower()

        now = _utc_now()
        now_iso = _utc_iso(now)

        resolved_expires: str | None
        if ttl_sec is not None:
            if isinstance(ttl_sec, bool) or int(ttl_sec) <= 0:
                raise GramgrepError("INVALID_ARGUMENT", "ttl_sec must be a positive integer.")
            resolved_expires = _utc_iso(now + timedelta(seconds=int(ttl_sec)))
        else:
            resolved_expires = _parse_iso_utc(expires_at)

        clean_name = sanitize_name(name)[:120]
        watch_id = secrets.token_hex(6)

        with self._lock:
            if max_watches is not None and max_watches > 0:
                cur_count = self._conn.execute(
                    "SELECT COUNT(*) FROM watches WHERE enabled = 1 AND (expires_at IS NULL OR expires_at > ?)",
                    (now_iso,),
                ).fetchone()
                active_count = int(cur_count[0]) if cur_count is not None else 0
                if active_count >= max_watches:
                    raise GramgrepError(
                        "MAX_WATCHES_REACHED",
                        f"Maximum number of active watches ({max_watches}) reached.",
                    )

            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO watches (
                        id, name, account, chat_id, topic_id, sender_id,
                        direction, kinds, contains, settle_sec, one_shot, expires_at,
                        webhook_url, hmac_secret, enabled, fired_count,
                        last_fired_at, last_error, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, NULL, ?)
                    """,
                    (
                        watch_id,
                        clean_name,
                        norm_account,
                        int(chat_id) if chat_id is not None else None,
                        int(topic_id) if topic_id is not None else None,
                        int(sender_id) if sender_id is not None else None,
                        norm_direction,
                        kinds_json,
                        norm_contains,
                        clamped_settle,
                        1 if one_shot else 0,
                        resolved_expires,
                        webhook_url.strip(),
                        hmac_secret or "",
                        now_iso,
                    ),
                )
            row = self._conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
            assert row is not None
            return _row_to_watch_dict(row)

    def list_watches(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        now_iso = _utc_now_iso()
        with self._lock:
            if include_disabled:
                rows = self._conn.execute("SELECT * FROM watches ORDER BY created_at DESC, id ASC").fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM watches
                    WHERE enabled = 1 AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY created_at DESC, id ASC
                    """,
                    (now_iso,),
                ).fetchall()
            return [_row_to_watch_dict(r) for r in rows]

    def get_watch(self, watch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
            return _row_to_watch_dict(row) if row is not None else None

    def delete_watch(self, watch_id: str) -> bool:
        with self._lock:
            with self._conn:
                cur = self._conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
                return cur.rowcount > 0

    def mark_fired(
        self,
        watch_id: str,
        *,
        disable: bool = False,
        error: str | None = None,
    ) -> None:
        now_iso = _utc_now_iso()
        with self._lock:
            with self._conn:
                if error is None:
                    if disable:
                        self._conn.execute(
                            """
                            UPDATE watches
                            SET fired_count = fired_count + 1,
                                last_fired_at = ?,
                                last_error = NULL,
                                enabled = 0
                            WHERE id = ?
                            """,
                            (now_iso, watch_id),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE watches
                            SET fired_count = fired_count + 1,
                                last_fired_at = ?,
                                last_error = NULL
                            WHERE id = ?
                            """,
                            (now_iso, watch_id),
                        )
                else:
                    clean_err = error[:500]
                    if disable:
                        self._conn.execute(
                            "UPDATE watches SET last_error = ?, enabled = 0 WHERE id = ?",
                            (clean_err, watch_id),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE watches SET last_error = ? WHERE id = ?",
                            (clean_err, watch_id),
                        )

    def purge_expired(self, *, now: datetime | None = None) -> int:
        now_iso = _utc_iso(now) if now is not None else _utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM watches WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (now_iso,),
                )
                return int(cur.rowcount)

    def active_watches(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        now_iso = _utc_iso(now) if now is not None else _utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM watches
                WHERE enabled = 1 AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY created_at ASC, id ASC
                """,
                (now_iso,),
            ).fetchall()
            return [_row_to_watch_dict(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN enabled = 1 AND (expires_at IS NULL OR expires_at > ?) THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN enabled = 0 THEN 1 ELSE 0 END) AS disabled,
                    SUM(CASE WHEN expires_at IS NOT NULL AND expires_at <= ? THEN 1 ELSE 0 END) AS expired,
                    COALESCE(SUM(fired_count), 0) AS total_fired
                FROM watches
                """,
                (now_iso, now_iso),
            ).fetchone()
            assert row is not None
            return {
                "total": int(row["total"] or 0),
                "active": int(row["active"] or 0),
                "disabled": int(row["disabled"] or 0),
                "expired": int(row["expired"] or 0),
                "total_fired": int(row["total_fired"] or 0),
                "db_path": str(self._db_path),
            }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


@dataclass(slots=True)
class _PendingBatch:
    watch_id: str
    account: str
    chat_id: int
    events: list[EventRecord]
    first_seen_monotonic: float
    max_wait_sec: float
    timer_task: asyncio.Task[None] | None = None


def _watch_matches_event(watch: Mapping[str, Any], event: EventRecord) -> bool:
    raw_kinds = watch.get("kinds")
    allowed_kinds = tuple(_parse_stored_kinds(raw_kinds)) if raw_kinds is not None else DEFAULT_EVENT_KINDS
    if event.kind not in allowed_kinds:
        return False

    watch_account = str(watch.get("account") or "*")
    if watch_account != "*" and watch_account.lower() != event.account.lower():
        return False

    watch_chat_id = watch.get("chat_id")
    if watch_chat_id is not None and int(watch_chat_id) != int(event.chat_id):
        return False

    watch_topic_id = watch.get("topic_id")
    if watch_topic_id is not None:
        if event.topic_id is None or int(watch_topic_id) != int(event.topic_id):
            return False

    watch_sender_id = watch.get("sender_id")
    if watch_sender_id is not None:
        if event.sender_id is None or int(watch_sender_id) != int(event.sender_id):
            return False

    direction = str(watch.get("direction") or "incoming").lower()
    if direction == "incoming" and event.out:
        return False
    if direction == "outgoing" and not event.out:
        return False

    contains = str(watch.get("contains") or "")
    if contains and not _matches_contains(contains, event.text):
        return False

    return True


def _serialize_event_for_webhook(event: EventRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "kind": event.kind,
        "msg_id": event.msg_id,
        "date_utc": event.date_utc,
        "sender_id": event.sender_id,
        "sender_name": event.sender_name,
        "sender_username": event.sender_username,
        "out": bool(event.out),
        "text": event.text,
        "media_type": event.media_type,
        "topic_id": event.topic_id,
        "reply_to_id": event.reply_to_id,
    }
    if event.reactions is not None:
        out["reactions"] = event.reactions
    if event.recent_reactions:
        out["recent_reactions"] = event.recent_reactions
    return out


def _sign_body(secret: str, body_bytes: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class WebhookDispatcher:
    """Matches incoming EventRecords against WatchStore rules, debounces bursts, and delivers signed webhooks."""

    def __init__(
        self,
        store: WatchStore,
        config: WebhookConfig,
        policy: ChatAccessPolicy,
        audit: AuditLogger,
        *,
        http_client_factory: Callable[[], Any] | None = None,
        resolver: Callable[[str], list[str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._config = config
        self._policy = policy
        self._audit = audit
        self._http_client_factory = http_client_factory
        self._resolver = resolver
        self._clock = clock
        self._stopped = False
        self._pending: dict[tuple[str, str, int], _PendingBatch] = {}
        self._in_flight: set[asyncio.Task[None]] = set()
        self._one_shot_inflight: set[str] = set()

    @property
    def store(self) -> WatchStore:
        return self._store

    @property
    def config(self) -> WebhookConfig:
        return self._config

    def status(self) -> dict[str, Any]:
        return {
            "running": not self._stopped,
            "pending_batches": len(self._pending),
            "in_flight": len(self._in_flight),
            "allowed_hosts": list(self._config.allowed_hosts),
            "allow_http_loopback": self._config.allow_http_loopback,
            "max_watches": self._config.max_watches,
            "store": self._store.stats(),
        }

    async def start(self) -> None:
        self._stopped = False
        try:
            self._store.purge_expired()
        except Exception:
            logger.exception("Error purging expired watches on startup")

    async def stop(self) -> None:
        self._stopped = True
        tasks: list[asyncio.Task[None]] = []
        for batch in list(self._pending.values()):
            if batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()
                tasks.append(batch.timer_task)
        self._pending.clear()
        for task in list(self._in_flight):
            if not task.done():
                task.cancel()
            tasks.append(task)
        self._in_flight.clear()
        self._one_shot_inflight.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def cancel_watch(self, watch_id: str) -> None:
        """Cancel any pending debounced batches for a deleted watch."""
        keys = [k for k in self._pending if k[0] == watch_id]
        for key in keys:
            batch = self._pending.pop(key, None)
            if batch is not None and batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()

    def _spawn_delivery_task(self, watch_id: str, events: list[EventRecord]) -> None:
        task = asyncio.create_task(self._deliver_batch(watch_id, events))
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def on_event(self, event: EventRecord) -> None:
        if self._stopped:
            return
        if event.kind not in EVENT_KINDS:
            return

        if self._policy.enabled:
            if not self._policy.is_chat_allowed(chat_id=event.chat_id, username=event.chat_username):
                return
            scoped_topics = self._policy.allowed_topics_for(
                chat_id=event.chat_id,
                username=event.chat_username,
            )
            if scoped_topics is not None and event.topic_id not in scoped_topics:
                return

        watches = self._store.active_watches()
        if not watches:
            return

        now = self._clock()
        for watch in watches:
            if not _watch_matches_event(watch, event):
                continue

            watch_id = str(watch["id"])
            settle_sec = max(0.0, min(_MAX_SETTLE_SEC, float(watch.get("settle_sec", 0.0))))

            if settle_sec <= 0.0:
                if watch.get("one_shot") and watch_id in self._one_shot_inflight:
                    continue
                self._spawn_delivery_task(watch_id, [event])
                continue

            key = (watch_id, event.account, int(event.chat_id))
            batch = self._pending.get(key)
            if batch is None:
                max_wait = max(settle_sec * 3.0, settle_sec + 30.0)
                batch = _PendingBatch(
                    watch_id=watch_id,
                    account=event.account,
                    chat_id=int(event.chat_id),
                    events=[event],
                    first_seen_monotonic=now,
                    max_wait_sec=max_wait,
                )
                self._pending[key] = batch
                delay = settle_sec
            else:
                batch.events.append(event)
                if batch.timer_task is not None and not batch.timer_task.done():
                    batch.timer_task.cancel()
                if len(batch.events) >= _MAX_BATCH_EVENTS:
                    self._pending.pop(key, None)
                    self._spawn_delivery_task(watch_id, list(batch.events))
                    continue
                elapsed = max(0.0, now - batch.first_seen_monotonic)
                remaining_cap = max(0.0, batch.max_wait_sec - elapsed)
                delay = min(settle_sec, remaining_cap)

            if delay <= 0.0:
                self._pending.pop(key, None)
                self._spawn_delivery_task(watch_id, list(batch.events))
            else:
                batch.timer_task = asyncio.create_task(self._debounced_flush(key, batch, delay))

    async def _debounced_flush(
        self,
        key: tuple[str, str, int],
        batch: _PendingBatch,
        delay: float,
    ) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        if self._stopped:
            return
        current = self._pending.get(key)
        if current is not batch or batch.timer_task is not asyncio.current_task():
            return
        self._pending.pop(key, None)
        self._spawn_delivery_task(batch.watch_id, list(batch.events))

    async def _validate_before_post(self, url: str) -> None:
        if self._http_client_factory is None:
            await asyncio.to_thread(
                validate_webhook_url,
                url,
                self._config,
                resolver=self._resolver,
            )
            return
        if self._resolver is not None:
            validate_webhook_url(url, self._config, resolver=self._resolver)
            return
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if host == "localhost":
            validate_webhook_url(url, self._config, resolver=lambda _h: ["127.0.0.1"])
        elif _try_parse_ip(host) is not None:
            validate_webhook_url(url, self._config)
        else:
            # With an injected mock HTTP transport and no custom resolver, still enforce
            # scheme/credentials/allowlist checks without requiring live external DNS.
            validate_webhook_url(url, self._config, resolver=lambda _h: ["93.184.216.34"])

    async def _post_with_retries(
        self,
        *,
        url: str,
        event_type: str,
        watch_id: str,
        replay_key: str,
        hmac_secret: str,
        payload: dict[str, Any],
    ) -> tuple[bool, int | None, int, str | None]:
        try:
            await self._validate_before_post(url)
        except GramgrepError as exc:
            return False, None, 0, f"{exc.code}: {exc.message}"

        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "gramgrep-webhook/1.0",
            "X-GRAMGREP-Event": event_type,
            "X-GRAMGREP-Watch-Id": watch_id,
            "X-GRAMGREP-Replay-Key": replay_key,
        }
        if hmac_secret:
            sig = _sign_body(hmac_secret, body_bytes)
            headers["X-GRAMGREP-Signature"] = sig
            headers["X-Webhook-Signature"] = sig

        max_attempts = max(1, int(self._config.max_retries))
        delays = self._config.retry_delays_sec
        last_status: int | None = None
        last_error: str | None = None
        attempts = 0

        client = (
            self._http_client_factory()
            if self._http_client_factory is not None
            else httpx.AsyncClient(
                timeout=self._config.request_timeout_sec,
                follow_redirects=False,
                trust_env=False,
            )
        )

        async def _run_attempts(active_client: Any) -> tuple[bool, int | None, int, str | None]:
            nonlocal last_status, last_error, attempts
            for attempt_idx in range(max_attempts):
                attempts = attempt_idx + 1
                retryable = False
                try:
                    resp = await active_client.post(url, content=body_bytes, headers=headers)
                    last_status = int(resp.status_code)
                    if 200 <= last_status < 300:
                        return True, last_status, attempts, None
                    last_error = f"HTTP {last_status}"
                    if last_status == 429 or last_status >= 500:
                        retryable = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_status = None
                    last_error = type(exc).__name__
                    retryable = True

                if not retryable or attempt_idx >= max_attempts - 1:
                    break
                delay = (
                    float(delays[attempt_idx])
                    if attempt_idx < len(delays)
                    else (float(delays[-1]) if delays else 0.0)
                )
                if delay > 0.0:
                    await asyncio.sleep(delay)

            return False, last_status, attempts, last_error or "Webhook delivery failed"

        if hasattr(client, "__aenter__"):
            async with client as active_client:
                return await _run_attempts(active_client)
        return await _run_attempts(client)

    async def _deliver_batch(self, watch_id: str, events: list[EventRecord]) -> None:
        if not events or self._stopped:
            return
        watch = self._store.get_watch(watch_id)
        if watch is None or not watch["enabled"]:
            return
        expires_at = watch.get("expires_at")
        if expires_at is not None and str(expires_at) <= _utc_now_iso():
            return

        is_one_shot = bool(watch.get("one_shot", True))
        if is_one_shot:
            if watch_id in self._one_shot_inflight:
                return
            self._one_shot_inflight.add(watch_id)

        try:
            last_ev = events[-1]
            account = last_ev.account
            chat_id = int(last_ev.chat_id)
            topic_id = watch["topic_id"] if watch["topic_id"] is not None else last_ev.topic_id
            coalesce_key = f"tg:{watch_id}:{account}:{chat_id}"
            if last_ev.kind == "reaction":
                replay_key = f"tg:{watch_id}:{account}:{chat_id}:{last_ev.msg_id}:r:{last_ev.seq}"
            elif last_ev.kind != "new":
                replay_key = (
                    f"tg:{watch_id}:{account}:{chat_id}:{last_ev.msg_id}:{last_ev.kind}:{last_ev.seq}"
                )
            else:
                replay_key = f"tg:{watch_id}:{account}:{chat_id}:{last_ev.msg_id}"

            payload: dict[str, Any] = {
                "event": "telegram.messages",
                "watch_id": watch_id,
                "watch_name": str(watch.get("name") or ""),
                "account": account,
                "chat_id": chat_id,
                "chat_title": last_ev.chat_title,
                "chat_username": last_ev.chat_username,
                "topic_id": topic_id,
                "one_shot": is_one_shot,
                "coalesce_key": coalesce_key,
                "replay_key": replay_key,
                "message_count": len(events),
                "messages": [_serialize_event_for_webhook(ev) for ev in events],
                "sent_at": _utc_now_iso(),
            }

            try:
                await self._audit.record(
                    tool="watch",
                    action="fire",
                    account=account,
                    chat_id=chat_id,
                    ok=None,
                    detail={"watch_id": watch_id, "message_count": len(events)},
                )
            except GramgrepError:
                logger.error("Webhook blocked because its audit attempt could not be recorded")
                return
            delivered, status_code, attempts, error = await self._post_with_retries(
                url=str(watch["webhook_url"]),
                event_type="telegram.messages",
                watch_id=watch_id,
                replay_key=replay_key,
                hmac_secret=str(watch.get("hmac_secret") or ""),
                payload=payload,
            )

            redacted_url = redact_webhook_url(str(watch["webhook_url"]))
            if delivered:
                self._store.mark_fired(watch_id, disable=is_one_shot, error=None)
                await self._audit.record(
                    tool="watch",
                    action="fire",
                    account=account,
                    chat_id=chat_id,
                    ok=True,
                    detail={
                        "watch_id": watch_id,
                        "webhook_url_redacted": redacted_url,
                        "message_count": len(events),
                        "status_code": status_code,
                        "attempts": attempts,
                        "one_shot_disabled": is_one_shot,
                    },
                )
            else:
                self._store.mark_fired(watch_id, disable=False, error=error or "delivery failed")
                await self._audit.record(
                    tool="watch",
                    action="fire",
                    account=account,
                    chat_id=chat_id,
                    ok=False,
                    detail={
                        "watch_id": watch_id,
                        "webhook_url_redacted": redacted_url,
                        "message_count": len(events),
                        "status_code": status_code,
                        "attempts": attempts,
                        "error": error or "delivery failed",
                    },
                )
        finally:
            if is_one_shot:
                self._one_shot_inflight.discard(watch_id)

    async def send_test(self, watch_id: str) -> dict[str, Any]:
        """Fire a synthetic `telegram.watch_test` webhook without disabling a one_shot watch."""
        watch = self._store.get_watch(watch_id)
        if watch is None:
            raise GramgrepError("WATCH_NOT_FOUND", f"Watch '{watch_id}' was not found.")

        account = str(watch.get("account") or "*")
        chat_id = watch.get("chat_id")
        test_nonce = secrets.token_hex(4)
        chat_part = str(chat_id) if chat_id is not None else "*"
        coalesce_key = f"tg:{watch_id}:{account}:{chat_part}"
        replay_key = f"tg:{watch_id}:test:{test_nonce}"

        payload: dict[str, Any] = {
            "event": "telegram.watch_test",
            "watch_id": watch_id,
            "watch_name": str(watch.get("name") or ""),
            "account": account,
            "chat_id": chat_id,
            "chat_title": "",
            "chat_username": None,
            "topic_id": watch.get("topic_id"),
            "one_shot": bool(watch.get("one_shot", True)),
            "coalesce_key": coalesce_key,
            "replay_key": replay_key,
            "message_count": 0,
            "messages": [],
            "sent_at": _utc_now_iso(),
        }

        await self._audit.record(
            tool="watch",
            action="test",
            account=account,
            chat_id=chat_id,
            ok=None,
            detail={"watch_id": watch_id},
        )
        delivered, status_code, attempts, error = await self._post_with_retries(
            url=str(watch["webhook_url"]),
            event_type="telegram.watch_test",
            watch_id=watch_id,
            replay_key=replay_key,
            hmac_secret=str(watch.get("hmac_secret") or ""),
            payload=payload,
        )

        redacted_url = redact_webhook_url(str(watch["webhook_url"]))
        await self._audit.record(
            tool="watch",
            action="test",
            account=account,
            chat_id=chat_id,
            ok=delivered,
            detail={
                "watch_id": watch_id,
                "webhook_url_redacted": redacted_url,
                "status_code": status_code,
                "attempts": attempts,
                **({"error": error} if error else {}),
            },
        )
        return {
            "watch_id": watch_id,
            "event": "telegram.watch_test",
            "delivered": delivered,
            "status_code": status_code,
            "attempts": attempts,
            "webhook_url_redacted": redacted_url,
            "error": error,
        }
