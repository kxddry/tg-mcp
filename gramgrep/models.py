"""Shared structured contracts for gramgrep responses, telemetry, and domain objects."""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

EVENT_KINDS: tuple[str, ...] = ("new", "edit", "delete", "reaction")
DEFAULT_EVENT_KINDS: tuple[str, ...] = ("new",)
_VALID_EVENT_KINDS: frozenset[str] = frozenset(EVENT_KINDS)


@dataclass(slots=True)
class RateLimitSnapshot:
    """Visible rate-limit state surfaced to the agent in tool response meta."""

    category: str
    remaining: int
    max_calls: int
    window_sec: float
    retry_after_sec: float = 0.0
    flood_wait_until: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "category": self.category,
            "remaining": self.remaining,
            "max_calls": self.max_calls,
            "window_sec": self.window_sec,
        }
        if self.retry_after_sec > 0:
            out["retry_after_sec"] = round(self.retry_after_sec, 2)
        if self.flood_wait_until is not None:
            out["flood_wait_until"] = round(self.flood_wait_until, 2)
        return out


@dataclass(slots=True)
class EventRecord:
    """In-memory live event emitted by Telethon handlers and consumed by wait."""

    seq: int
    account: str
    kind: str  # "new" | "edit" | "delete" | "reaction"
    chat_id: int
    chat_type: str
    chat_title: str
    msg_id: int
    date_utc: str
    chat_username: str | None = None
    sender_id: int | None = None
    sender_name: str = ""
    sender_username: str | None = None
    sender_bot: bool = False
    out: bool = False
    addressed: bool = False
    topic_id: int | None = None
    reply_to_id: int | None = None
    text: str = ""
    media_type: str | None = None
    reactions: list[dict[str, Any]] | None = None
    recent_reactions: list[dict[str, Any]] | None = None

    def to_dict(self, include_text: bool = True) -> dict[str, Any]:
        d = asdict(self)
        if not include_text:
            d.pop("text", None)
        return {k: v for k, v in d.items() if v is not None}


class GramgrepError(Exception):
    """Structured domain error serialized cleanly to tool responses."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retry_after_sec: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_sec = retry_after_sec
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after_sec is not None and self.retry_after_sec > 0:
            out["retry_after_sec"] = round(self.retry_after_sec, 2)
        if self.detail:
            out["detail"] = self.detail
        return out


def positive_id(value: Any, name: str) -> int:
    if type(value) is not int or not 1 <= value <= 2**31 - 1:
        raise GramgrepError("INVALID_ARGUMENT", f"{name} must be a positive 32-bit integer.")
    return value


def normalize_event_kinds(
    kinds: Any,
    *,
    default: tuple[str, ...] = DEFAULT_EVENT_KINDS,
) -> tuple[str, ...]:
    """Validate and normalize event kind filters into a deduplicated lowercase tuple."""
    if kinds is None:
        return default
    if isinstance(kinds, (str, bytes, dict)) or not isinstance(kinds, Iterable):
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "kinds must be a non-empty list of event kinds: new, edit, delete, reaction.",
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in kinds:
        if not isinstance(raw, str):
            raise GramgrepError(
                "INVALID_ARGUMENT",
                "kinds entries must be strings: new, edit, delete, reaction.",
            )
        kind = raw.strip().lower()
        if kind not in _VALID_EVENT_KINDS:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                f"Invalid event kind '{raw}'. Use new, edit, delete, or reaction.",
            )
        if kind not in seen:
            seen.add(kind)
            normalized.append(kind)
    if not normalized:
        raise GramgrepError(
            "INVALID_ARGUMENT",
            "kinds must not be empty. Use new, edit, delete, or reaction.",
        )
    return tuple(normalized)


@dataclass(slots=True)
class CallTimer:
    """Tracks elapsed time against the tool timeout so agents see real time budgets."""

    timeout_sec: float | None
    started_monotonic: float = field(default_factory=time.monotonic)

    @property
    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started_monotonic) * 1000)

    @property
    def timeout_ms(self) -> int | None:
        return int(self.timeout_sec * 1000) if self.timeout_sec else None


def ok_response(
    data: Any,
    *,
    timer: CallTimer | None = None,
    account: str | None = None,
    returned: int | None = None,
    scanned: int | None = None,
    truncated: bool | None = None,
    next_cursor: str | None = None,
    rate_limit: RateLimitSnapshot | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> str:
    """Build a compact JSON tool response with honest resource signals."""
    meta: dict[str, Any] = {}
    if account is not None:
        meta["account"] = account
    if timer is not None:
        meta["elapsed_ms"] = timer.elapsed_ms
        if timer.timeout_ms is not None:
            meta["timeout_ms"] = timer.timeout_ms
    if returned is not None:
        meta["returned"] = returned
    if scanned is not None:
        meta["scanned"] = scanned
    if truncated is not None:
        meta["truncated"] = truncated
    if next_cursor is not None:
        meta["next_cursor"] = next_cursor
    if rate_limit is not None:
        meta["rate_limit"] = rate_limit.to_dict()
    if extra_meta:
        meta.update({k: v for k, v in extra_meta.items() if v is not None})

    payload: dict[str, Any] = {"ok": True, "data": data}
    if meta:
        payload["meta"] = meta
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def err_response(
    err: GramgrepError | Exception,
    *,
    timer: CallTimer | None = None,
    account: str | None = None,
    rate_limit: RateLimitSnapshot | None = None,
) -> str:
    """Build a structured JSON error response."""
    if isinstance(err, GramgrepError):
        err_dict = err.to_dict()
    else:
        err_dict = {"code": type(err).__name__, "message": str(err)}
    meta: dict[str, Any] = {}
    if account is not None:
        meta["account"] = account
    if timer is not None:
        meta["elapsed_ms"] = timer.elapsed_ms
        if timer.timeout_ms is not None:
            meta["timeout_ms"] = timer.timeout_ms
    if rate_limit is not None:
        meta["rate_limit"] = rate_limit.to_dict()

    payload: dict[str, Any] = {"ok": False, "error": err_dict}
    if meta:
        payload["meta"] = meta
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
