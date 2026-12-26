"""Proactive FloodGate: sliding-window rate limits + Telegram FloodWait circuit breakers."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from gramgrep.models import GramgrepError, RateLimitSnapshot


@dataclass(frozen=True, slots=True)
class RateLimitSpec:
    """Rate-limit budget for a category, with optional tighter per-peer window."""

    max_calls: int
    window_sec: float
    peer_max_calls: int | None = None
    peer_window_sec: float | None = None


# Conservative defaults protecting against Telegram 15-18h bans without starving normal work.
DEFAULT_LIMITS: dict[str, RateLimitSpec] = {
    "dialogs": RateLimitSpec(max_calls=10, window_sec=60.0),
    "peer_dialogs": RateLimitSpec(30, 60.0, 10, 30.0),
    "topics": RateLimitSpec(20, 60.0),
    "sync_dialogs": RateLimitSpec(24, 60.0),
    "sync_media": RateLimitSpec(4, 60.0, 2, 30.0),
    "sync_pins": RateLimitSpec(8, 60.0),
    "sync_topics": RateLimitSpec(20, 60.0),
    "details": RateLimitSpec(30, 60.0, 12, 30.0),
    "history": RateLimitSpec(
        max_calls=45,
        window_sec=60.0,
        peer_max_calls=12,
        peer_window_sec=30.0,
    ),
    "search": RateLimitSpec(max_calls=15, window_sec=60.0),
    "public_search": RateLimitSpec(max_calls=8, window_sec=60.0),
    "resolve": RateLimitSpec(max_calls=8, window_sec=60.0),
    "media": RateLimitSpec(
        max_calls=20,
        window_sec=60.0,
        peer_max_calls=10,
        peer_window_sec=30.0,
    ),
    "draft": RateLimitSpec(
        max_calls=20,
        window_sec=60.0,
        peer_max_calls=8,
        peer_window_sec=30.0,
    ),
    "upload": RateLimitSpec(20, 60.0, 10, 30.0),
    "write": RateLimitSpec(
        max_calls=15,
        window_sec=60.0,
        peer_max_calls=5,
        peer_window_sec=20.0,
    ),
    "default": RateLimitSpec(max_calls=30, window_sec=60.0),
}


# Separate local budgets still share actual Telegram RPC cooldowns.
_RPC_GROUPS = (
    {"dialogs", "sync_dialogs", "peer_dialogs"},
    {"topics", "sync_topics"},
    {"search", "sync_pins"},
    {"media", "sync_media"},
    {"upload", "write"},
)


class FloodGate:
    """Tracks per-(account, category), per-peer, and FloodWait circuit breakers.

    Fails fast with explicit `retry_after_sec` instead of silently sleeping.
    """

    def __init__(
        self,
        limits: Mapping[str, RateLimitSpec] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        global_flood_threshold_sec: float = 60.0,
    ) -> None:
        merged = dict(DEFAULT_LIMITS)
        if limits:
            merged.update(limits)
        if "default" not in merged:
            merged["default"] = DEFAULT_LIMITS["default"]

        self._limits: dict[str, RateLimitSpec] = merged
        self._clock = clock
        self._wall_clock = wall_clock
        self._global_flood_threshold_sec = max(0.0, float(global_flood_threshold_sec))

        self._lock = threading.Lock()
        self._accounts: set[str] = set()
        self._seen_categories: dict[str, set[str]] = {}
        self._cat_windows: dict[tuple[str, str], deque[float]] = {}
        self._peer_windows: dict[tuple[str, str, str], deque[float]] = {}
        # Monotonic timestamps until which calls are blocked due to Telegram FloodWait.
        self._cat_flood_until: dict[tuple[str, str], float] = {}
        self._global_flood_until: dict[str, float] = {}

    def register_account(self, account: str) -> None:
        """Pre-register an account label so `status_all()` surfaces its quotas immediately."""
        with self._lock:
            self._accounts.add(account)

    def spec_for(self, category: str) -> RateLimitSpec:
        return self._limits.get(category, self._limits["default"])

    @staticmethod
    def _prune(dq: deque[float], now: float, window_sec: float) -> None:
        cutoff = now - window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def _prune_stale_peer_windows_locked(self, now: float) -> None:
        stale_peers: list[tuple[str, str, str]] = []
        for p_key, dq in self._peer_windows.items():
            spec = self.spec_for(p_key[1])
            if spec.peer_window_sec is not None:
                self._prune(dq, now, spec.peer_window_sec)
            if not dq:
                stale_peers.append(p_key)
        for p_key in stale_peers:
            self._peer_windows.pop(p_key, None)

    def _active_flood_remaining_locked(self, account: str, category: str, now: float) -> float:
        best = 0.0

        global_until = self._global_flood_until.get(account)
        if global_until is not None:
            rem = global_until - now
            if rem > 0:
                best = max(best, rem)
            else:
                self._global_flood_until.pop(account, None)

        cat_key = (account, category)
        cat_until = self._cat_flood_until.get(cat_key)
        if cat_until is not None:
            rem = cat_until - now
            if rem > 0:
                best = max(best, rem)
            else:
                self._cat_flood_until.pop(cat_key, None)

        return best

    def _snapshot_locked(self, account: str, category: str, now: float) -> RateLimitSnapshot:
        spec = self.spec_for(category)
        cat_key = (account, category)
        dq = self._cat_windows.get(cat_key)
        if dq is not None:
            self._prune(dq, now, spec.window_sec)
            if not dq:
                self._cat_windows.pop(cat_key, None)
                dq = None

        used = len(dq) if dq is not None else 0
        flood_rem = self._active_flood_remaining_locked(account, category, now)
        if flood_rem > 0:
            return RateLimitSnapshot(
                category=category,
                remaining=0,
                max_calls=spec.max_calls,
                window_sec=spec.window_sec,
                retry_after_sec=flood_rem,
                flood_wait_until=self._wall_clock() + flood_rem,
            )

        remaining = max(0, spec.max_calls - used)
        retry_after = 0.0
        if remaining == 0 and dq:
            retry_after = max(0.0, (dq[0] + spec.window_sec) - now)
        return RateLimitSnapshot(
            category=category,
            remaining=remaining,
            max_calls=spec.max_calls,
            window_sec=spec.window_sec,
            retry_after_sec=retry_after,
            flood_wait_until=None,
        )

    async def acquire(
        self,
        account: str,
        category: str,
        peer_key: str | None = None,
    ) -> RateLimitSnapshot:
        """Reserve one call slot or fail fast with `GramgrepError("RATE_LIMITED")`."""
        spec = self.spec_for(category)
        norm_peer = str(peer_key) if peer_key is not None else None

        with self._lock:
            now = self._clock()
            self._accounts.add(account)
            self._seen_categories.setdefault(account, set()).add(category)

            if len(self._peer_windows) > 256:
                self._prune_stale_peer_windows_locked(now)

            # 1. Active Telegram FloodWait circuit breaker (global or category).
            flood_rem = self._active_flood_remaining_locked(account, category, now)
            if flood_rem > 0:
                raise GramgrepError(
                    "RATE_LIMITED",
                    f"Account '{account}' is in FloodWait for '{category}'; retry after {flood_rem:.1f}s.",
                    retry_after_sec=flood_rem,
                    detail={"category": category, "scope": "flood_wait"},
                )

            # 2. Per-(account, category) sliding window.
            cat_key = (account, category)
            cat_dq = self._cat_windows.setdefault(cat_key, deque())
            self._prune(cat_dq, now, spec.window_sec)
            if len(cat_dq) >= spec.max_calls:
                retry_after = max(0.001, (cat_dq[0] + spec.window_sec) - now)
                raise GramgrepError(
                    "RATE_LIMITED",
                    (
                        f"Category rate limit reached for '{category}' on account '{account}' "
                        f"({spec.max_calls}/{spec.window_sec:g}s); retry after {retry_after:.1f}s."
                    ),
                    retry_after_sec=retry_after,
                    detail={"category": category, "scope": "category"},
                )

            # 3. Optional per-(account, category, peer) sliding window.
            peer_dq: deque[float] | None = None
            if norm_peer is not None and spec.peer_max_calls is not None and spec.peer_window_sec is not None:
                p_key = (account, category, norm_peer)
                peer_dq = self._peer_windows.get(p_key)
                if peer_dq is not None:
                    self._prune(peer_dq, now, spec.peer_window_sec)
                    if not peer_dq:
                        self._peer_windows.pop(p_key, None)
                        peer_dq = None
                if peer_dq is not None and len(peer_dq) >= spec.peer_max_calls:
                    retry_after = max(0.001, (peer_dq[0] + spec.peer_window_sec) - now)
                    raise GramgrepError(
                        "RATE_LIMITED",
                        (
                            f"Per-peer rate limit reached for '{category}' on account '{account}' "
                            f"({spec.peer_max_calls}/{spec.peer_window_sec:g}s); retry after {retry_after:.1f}s."
                        ),
                        retry_after_sec=retry_after,
                        detail={"category": category, "scope": "peer"},
                    )
                if peer_dq is None:
                    peer_dq = deque()
                    self._peer_windows[p_key] = peer_dq

            # Record the call atomically.
            cat_dq.append(now)
            if peer_dq is not None:
                peer_dq.append(now)

            return self._snapshot_locked(account, category, now)

    def record_flood_wait(
        self,
        account: str,
        category: str,
        seconds: float,
        *,
        global_account: bool | None = None,
    ) -> RateLimitSnapshot:
        """Record a Telegram FloodWait cooldown and return the updated snapshot.

        If `category` is `"*"` (or `"global"`), `global_account=True`, or
        `seconds >= global_flood_threshold_sec`, trips the account-wide circuit breaker.
        """
        wait_sec = max(0.0, float(seconds))
        is_wildcard = category in {"*", "global", "all"}
        snap_category = "default" if is_wildcard else category

        with self._lock:
            now = self._clock()
            self._accounts.add(account)
            if not is_wildcard:
                self._seen_categories.setdefault(account, set()).add(category)

            if wait_sec > 0:
                until = now + wait_sec
                if not is_wildcard:
                    related = next((group for group in _RPC_GROUPS if category in group), {category})
                    for name in related:
                        cat_key = (account, name)
                        prev = self._cat_flood_until.get(cat_key, 0.0)
                        self._cat_flood_until[cat_key] = max(prev, until)

                trip_global = (
                    global_account
                    if global_account is not None
                    else (is_wildcard or wait_sec >= self._global_flood_threshold_sec)
                )
                if trip_global:
                    prev_global = self._global_flood_until.get(account, 0.0)
                    self._global_flood_until[account] = max(prev_global, until)

            return self._snapshot_locked(account, snap_category, now)

    def snapshot(self, account: str, category: str) -> RateLimitSnapshot:
        """Inspect current quota and active FloodWait state without consuming a slot."""
        with self._lock:
            now = self._clock()
            return self._snapshot_locked(account, category, now)

    def status_all(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return visible quota status for all known accounts and categories (for `health`)."""
        with self._lock:
            now = self._clock()
            # Opportunistically clean expired peer windows to keep long-running memory flat.
            self._prune_stale_peer_windows_locked(now)

            result: dict[str, dict[str, dict[str, Any]]] = {}
            base_categories = list(self._limits.keys())
            for account in sorted(self._accounts):
                cats = list(base_categories)
                for extra in sorted(self._seen_categories.get(account, set())):
                    if extra not in self._limits:
                        cats.append(extra)
                result[account] = {cat: self._snapshot_locked(account, cat, now).to_dict() for cat in cats}
            return result
