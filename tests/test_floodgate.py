"""Deterministic unit tests for gramgrep.floodgate."""

from __future__ import annotations

import pytest

from gramgrep.floodgate import DEFAULT_LIMITS, FloodGate, RateLimitSpec
from gramgrep.models import GramgrepError


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_default_limits_match_conservative_spec() -> None:
    assert DEFAULT_LIMITS["dialogs"] == RateLimitSpec(10, 60.0)
    assert DEFAULT_LIMITS["history"] == RateLimitSpec(45, 60.0, 12, 30.0)
    assert DEFAULT_LIMITS["search"] == RateLimitSpec(15, 60.0)
    assert DEFAULT_LIMITS["public_search"] == RateLimitSpec(8, 60.0)
    assert DEFAULT_LIMITS["resolve"] == RateLimitSpec(8, 60.0)
    assert DEFAULT_LIMITS["media"] == RateLimitSpec(20, 60.0, 10, 30.0)
    assert DEFAULT_LIMITS["draft"] == RateLimitSpec(20, 60.0, 8, 30.0)
    assert DEFAULT_LIMITS["write"] == RateLimitSpec(15, 60.0, 5, 20.0)
    assert DEFAULT_LIMITS["default"] == RateLimitSpec(30, 60.0)


async def test_category_sliding_window_and_fail_fast() -> None:
    clock = FakeClock(100.0)
    gate = FloodGate(
        limits={"resolve": RateLimitSpec(max_calls=3, window_sec=60.0)},
        clock=clock,
    )

    s1 = await gate.acquire("main", "resolve")
    assert s1.category == "resolve"
    assert s1.remaining == 2
    assert s1.max_calls == 3
    assert s1.window_sec == 60.0
    assert s1.retry_after_sec == 0.0

    clock.advance(10.0)
    s2 = await gate.acquire("main", "resolve")
    assert s2.remaining == 1

    clock.advance(5.0)
    s3 = await gate.acquire("main", "resolve")
    assert s3.remaining == 0
    assert s3.retry_after_sec == pytest.approx(45.0)

    # 4th call at t=115 fails fast; oldest call was at t=100 so retry_after is 45s.
    with pytest.raises(GramgrepError) as exc_info:
        await gate.acquire("main", "resolve")

    err = exc_info.value
    assert err.code == "RATE_LIMITED"
    assert err.retry_after_sec == pytest.approx(45.0)
    assert err.detail == {"category": "resolve", "scope": "category"}

    # Advance past the first call's expiry (t=160.0): 1 slot opens.
    clock.advance(45.0)
    s4 = await gate.acquire("main", "resolve")
    assert s4.remaining == 0  # calls now at t=110, 115, 160


async def test_per_peer_window_isolation() -> None:
    clock = FakeClock(500.0)
    gate = FloodGate(clock=clock)

    # `write` defaults: 15/60s total, 5/20s per peer.
    for i in range(5):
        snap = await gate.acquire("main", "write", peer_key="chat_a")
        assert snap.remaining == 15 - (i + 1)

    # 6th write to chat_a trips per-peer limit, NOT category limit.
    clock.advance(2.0)
    with pytest.raises(GramgrepError) as exc_info:
        await gate.acquire("main", "write", peer_key="chat_a")

    err = exc_info.value
    assert err.code == "RATE_LIMITED"
    assert err.detail == {"category": "write", "scope": "peer"}
    assert err.retry_after_sec == pytest.approx(18.0)
    # Rejected peer call must NOT consume a category slot (still 10 remaining out of 15).
    assert gate.snapshot("main", "write").remaining == 10

    # Different peer on the same account is still allowed.
    snap_b = await gate.acquire("main", "write", peer_key="chat_b")
    assert snap_b.remaining == 9

    # After 20s from the first chat_a call, chat_a opens up again.
    clock.advance(18.0)
    snap_a2 = await gate.acquire("main", "write", peer_key="chat_a")
    assert snap_a2.remaining == 8


async def test_account_isolation() -> None:
    clock = FakeClock(10.0)
    gate = FloodGate(
        limits={"dialogs": RateLimitSpec(max_calls=1, window_sec=60.0)},
        clock=clock,
    )

    await gate.acquire("acc1", "dialogs")
    with pytest.raises(GramgrepError) as exc_info:
        await gate.acquire("acc1", "dialogs")
    assert exc_info.value.code == "RATE_LIMITED"

    # acc2 has an independent window.
    snap = await gate.acquire("acc2", "dialogs")
    assert snap.remaining == 0


async def test_category_flood_wait_circuit_breaker() -> None:
    clock = FakeClock(1000.0)
    wall = FakeClock(1_700_000_000.0)
    gate = FloodGate(clock=clock, wall_clock=wall, global_flood_threshold_sec=60.0)

    # Moderate 25s FloodWait only trips the affected category, not the whole account.
    snap = gate.record_flood_wait("main", "resolve", 25.0)
    assert snap.remaining == 0
    assert snap.retry_after_sec == pytest.approx(25.0)
    assert snap.flood_wait_until == pytest.approx(1_700_000_025.0)

    with pytest.raises(GramgrepError) as exc_info:
        await gate.acquire("main", "resolve")
    assert exc_info.value.code == "RATE_LIMITED"
    assert exc_info.value.detail == {"category": "resolve", "scope": "flood_wait"}
    assert exc_info.value.retry_after_sec == pytest.approx(25.0)

    # Other categories on the same account still work.
    hist_snap = await gate.acquire("main", "history")
    assert hist_snap.remaining == DEFAULT_LIMITS["history"].max_calls - 1

    # Shorter flood wait must not shorten an existing longer cooldown.
    gate.record_flood_wait("main", "resolve", 5.0)
    assert gate.snapshot("main", "resolve").retry_after_sec == pytest.approx(25.0)

    # Partial progress updates remaining time.
    clock.advance(10.0)
    wall.advance(10.0)
    mid = gate.snapshot("main", "resolve")
    assert mid.remaining == 0
    assert mid.retry_after_sec == pytest.approx(15.0)
    assert mid.flood_wait_until == pytest.approx(1_700_000_025.0)

    # Once expired, calls succeed again.
    clock.advance(15.0)
    wall.advance(15.0)
    after = gate.snapshot("main", "resolve")
    assert after.flood_wait_until is None
    assert after.retry_after_sec == 0.0
    assert after.remaining == DEFAULT_LIMITS["resolve"].max_calls

    ok = await gate.acquire("main", "resolve")
    assert ok.remaining == DEFAULT_LIMITS["resolve"].max_calls - 1


async def test_global_account_flood_wait_breaker() -> None:
    clock = FakeClock(2000.0)
    gate = FloodGate(clock=clock, global_flood_threshold_sec=60.0)

    # Severe (>= 60s) FloodWait trips the global account breaker to prevent bans.
    gate.record_flood_wait("main", "resolve", 120.0)

    for cat in ("resolve", "history", "dialogs", "write"):
        with pytest.raises(GramgrepError) as exc_info:
            await gate.acquire("main", cat)
        assert exc_info.value.code == "RATE_LIMITED"
        assert exc_info.value.detail == {"category": cat, "scope": "flood_wait"}
        assert exc_info.value.retry_after_sec == pytest.approx(120.0)

    # Another account remains completely unaffected.
    other = await gate.acquire("backup", "history")
    assert other.remaining == DEFAULT_LIMITS["history"].max_calls - 1

    # Explicit wildcard category also triggers global account breaker regardless of duration.
    gate.record_flood_wait("backup", "*", 15.0)
    with pytest.raises(GramgrepError) as exc_info:
        await gate.acquire("backup", "dialogs")
    assert exc_info.value.detail == {"category": "dialogs", "scope": "flood_wait"}
    assert exc_info.value.retry_after_sec == pytest.approx(15.0)


async def test_unknown_category_uses_default_spec_and_status_all() -> None:
    clock = FakeClock(100.0)
    gate = FloodGate(clock=clock)
    gate.register_account("idle_acc")

    snap = await gate.acquire("active_acc", "custom_rpc")
    assert snap.category == "custom_rpc"
    assert snap.max_calls == DEFAULT_LIMITS["default"].max_calls
    assert snap.remaining == DEFAULT_LIMITS["default"].max_calls - 1

    status = gate.status_all()
    assert set(status.keys()) == {"active_acc", "idle_acc"}
    assert "resolve" in status["idle_acc"]
    assert "custom_rpc" in status["active_acc"]
    assert status["active_acc"]["custom_rpc"]["remaining"] == DEFAULT_LIMITS["default"].max_calls - 1
    assert status["idle_acc"]["dialogs"]["remaining"] == DEFAULT_LIMITS["dialogs"].max_calls


async def test_acquire_lazily_prunes_expired_peer_windows() -> None:
    clock = FakeClock(1000.0)
    gate = FloodGate(
        limits={
            "history": RateLimitSpec(
                max_calls=1000,
                window_sec=60.0,
                peer_max_calls=10,
                peer_window_sec=15.0,
            )
        },
        clock=clock,
    )

    # Populate > 256 distinct peer keys.
    for idx in range(260):
        await gate.acquire("main", "history", peer_key=f"peer_{idx}")
    assert len(gate._peer_windows) == 260

    # Advance past peer_window_sec (15s) and trigger one acquire without calling status_all().
    clock.advance(20.0)
    await gate.acquire("main", "history", peer_key="fresh_peer")
    assert len(gate._peer_windows) == 1
    assert ("main", "history", "fresh_peer") in gate._peer_windows
