"""Async unit tests for gramgrep.event_bus."""

from __future__ import annotations

import asyncio

import pytest

from gramgrep.event_bus import EventBus
from gramgrep.models import GramgrepError


async def _pub(
    bus: EventBus,
    *,
    account: str = "main",
    kind: str = "new",
    chat_id: int = 100,
    chat_type: str = "user",
    chat_title: str = "Alice",
    msg_id: int = 1,
    date_utc: str = "2026-12-14T20:00:00Z",
    text: str = "hello",
    **extra,
):
    return await bus.publish(
        account=account,
        kind=kind,
        chat_id=chat_id,
        chat_type=chat_type,
        chat_title=chat_title,
        msg_id=msg_id,
        date_utc=date_utc,
        text=text,
        **extra,
    )


def test_bus_init_and_validation() -> None:
    bus = EventBus(max_events=50)
    assert len(bus.boot_id) == 12
    assert bus.last_seq == 0
    assert len(bus) == 0
    assert bus.max_events == 50

    with pytest.raises(ValueError):
        EventBus(max_events=0)


async def test_publish_monotonic_seq_and_immediate_wait() -> None:
    bus = EventBus()
    r1 = await _pub(
        bus,
        msg_id=10,
        text="first",
        sender_id=42,
        sender_name="Alice",
        sender_username="alice",
        addressed=True,
        topic_id=7,
        reply_to_id=9,
        media_type="photo",
    )
    r2 = await _pub(bus, msg_id=11, text="second")

    assert r1.seq == 1
    assert r2.seq == 2
    assert bus.last_seq == 2

    res = await bus.wait(after_seq=0, timeout_sec=1.0)
    assert res["boot_id"] == bus.boot_id
    assert res["last_seq"] == 2
    assert res["reset"] is False
    assert res["gap"] is False
    assert res["settled"] is True
    assert len(res["events"]) == 2
    assert res["events"][0]["seq"] == 1
    assert res["events"][0]["text"] == "first"
    assert res["events"][0]["topic_id"] == 7
    assert res["events"][0]["media_type"] == "photo"
    assert res["events"][1]["seq"] == 2


async def test_include_text_false_strips_text() -> None:
    bus = EventBus()
    await _pub(bus, msg_id=1, text="secret body")

    res = await bus.wait(after_seq=0, include_text=False, timeout_sec=0.1)
    assert len(res["events"]) == 1
    assert "text" not in res["events"][0]


async def test_account_and_chat_filtering_and_pagination_limit() -> None:
    bus = EventBus()
    await _pub(bus, account="main", chat_id=1, msg_id=1, text="a")
    await _pub(bus, account="work", chat_id=1, msg_id=2, text="b")
    await _pub(bus, account="main", chat_id=2, msg_id=3, text="c")
    await _pub(bus, account="main", chat_id=1, msg_id=4, text="d")
    await _pub(bus, account="main", chat_id=1, msg_id=5, text="e")

    # Fetch only main + chat 1 with limit=2 -> gets seq 1 and 4, stops at last_seq=4 (not 5!).
    page1 = await bus.wait(account="main", chat_id=1, after_seq=0, limit=2, timeout_sec=0.1)
    assert [e["seq"] for e in page1["events"]] == [1, 4]
    assert page1["last_seq"] == 4

    # Next page picks up seq 5 without losing anything.
    page2 = await bus.wait(
        account="main",
        chat_id=1,
        after_seq=page1["last_seq"],
        limit=2,
        timeout_sec=0.1,
    )
    assert [e["seq"] for e in page2["events"]] == [5]
    assert page2["last_seq"] == 5


async def test_after_seq_minus_one_tails_future_events_only() -> None:
    bus = EventBus()
    await _pub(bus, msg_id=1, text="old1")
    await _pub(bus, msg_id=2, text="old2")

    # With no future events, times out cleanly with last_seq == 2.
    empty = await bus.wait(after_seq=-1, timeout_sec=0.03)
    assert empty["events"] == []
    assert empty["last_seq"] == 2
    assert empty["settled"] is False
    assert empty["gap"] is False

    # With a concurrent publish after wait starts, returns only the new event.
    async def producer() -> None:
        await asyncio.sleep(0.02)
        await _pub(bus, msg_id=3, text="live")

    task = asyncio.create_task(producer())
    live = await bus.wait(after_seq=-1, timeout_sec=1.0)
    await task

    assert [e["seq"] for e in live["events"]] == [3]
    assert live["events"][0]["text"] == "live"
    assert live["last_seq"] == 3
    assert live["settled"] is True


async def test_boot_id_mismatch_sets_reset_and_delivers_current_boot_events() -> None:
    bus = EventBus()
    await _pub(bus, msg_id=1, text="after reboot 1")
    await _pub(bus, msg_id=2, text="after reboot 2")

    # Caller held an old boot_id and high after_seq=999 from before server restart.
    res = await bus.wait(boot_id="olddeadbeef0", after_seq=999, timeout_sec=0.1)
    assert res["boot_id"] == bus.boot_id
    assert res["reset"] is True
    assert [e["seq"] for e in res["events"]] == [1, 2]
    assert res["last_seq"] == 2

    # Matching boot_id does NOT set reset.
    same = await bus.wait(boot_id=bus.boot_id, after_seq=1, timeout_sec=0.1)
    assert same["reset"] is False
    assert [e["seq"] for e in same["events"]] == [2]

    # Mismatched boot_id with after_seq=-1 sets reset=True and still only tails future events.
    tail = await bus.wait(boot_id="stale1234567", after_seq=-1, timeout_sec=0.02)
    assert tail["reset"] is True
    assert tail["events"] == []
    assert tail["last_seq"] == 2


async def test_ring_buffer_eviction_sets_gap() -> None:
    bus = EventBus(max_events=3)
    for i in range(1, 6):
        await _pub(bus, msg_id=i, text=f"m{i}")

    # Ring buffer holds only [3, 4, 5].
    assert len(bus) == 3

    # Caller starting at 0 or 1 missed evicted events -> gap=True.
    r0 = await bus.wait(after_seq=0, timeout_sec=0.05)
    assert r0["gap"] is True
    assert [e["seq"] for e in r0["events"]] == [3, 4, 5]

    r1 = await bus.wait(after_seq=1, timeout_sec=0.05)
    assert r1["gap"] is True
    assert [e["seq"] for e in r1["events"]] == [3, 4, 5]

    # Caller at after_seq=2 missed nothing because oldest retained is 3 -> gap=False!
    r2 = await bus.wait(after_seq=2, timeout_sec=0.05)
    assert r2["gap"] is False
    assert [e["seq"] for e in r2["events"]] == [3, 4, 5]

    r3 = await bus.wait(after_seq=3, timeout_sec=0.05)
    assert r3["gap"] is False
    assert [e["seq"] for e in r3["events"]] == [4, 5]


async def test_settle_debounce_collects_burst_and_ignores_unrelated_events() -> None:
    bus = EventBus()

    async def burst_producer() -> None:
        await asyncio.sleep(0.02)
        await _pub(bus, chat_id=77, msg_id=1, text="part 1")
        await asyncio.sleep(0.03)
        # Unrelated chat event should NOT reset settle window for chat 77.
        await _pub(bus, chat_id=99, msg_id=99, text="noise")
        await asyncio.sleep(0.01)
        await _pub(bus, chat_id=77, msg_id=2, text="part 2")

    prod = asyncio.create_task(burst_producer())
    res = await bus.wait(chat_id=77, after_seq=0, settle_sec=0.08, timeout_sec=1.0)
    await prod

    assert res["settled"] is True
    assert [e["text"] for e in res["events"]] == ["part 1", "part 2"]
    assert res["last_seq"] == 3


async def test_settle_bounded_by_timeout_sec() -> None:
    bus = EventBus()

    async def continuous_producer() -> None:
        for i in range(1, 10):
            await asyncio.sleep(0.025)
            await _pub(bus, chat_id=50, msg_id=i, text=f"burst-{i}")

    prod = asyncio.create_task(continuous_producer())
    res = await bus.wait(chat_id=50, after_seq=0, settle_sec=0.15, timeout_sec=0.12)
    prod.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prod

    # Should have collected at least 1 event and exited at timeout_sec with settled=False.
    assert len(res["events"]) >= 1
    assert res["settled"] is False


async def test_multiple_concurrent_waiters_receive_matching_events() -> None:
    bus = EventBus()

    w_a = asyncio.create_task(bus.wait(chat_id=10, after_seq=0, timeout_sec=1.0))
    w_b = asyncio.create_task(bus.wait(chat_id=20, after_seq=0, timeout_sec=1.0))
    await asyncio.sleep(0.02)

    await _pub(bus, chat_id=20, msg_id=1, text="for-b")
    await _pub(bus, chat_id=10, msg_id=2, text="for-a")

    res_a, res_b = await asyncio.gather(w_a, w_b)
    assert [e["text"] for e in res_a["events"]] == ["for-a"]
    assert [e["text"] for e in res_b["events"]] == ["for-b"]


async def test_settle_exits_early_when_limit_reached() -> None:
    bus = EventBus()
    await _pub(bus, chat_id=1, msg_id=1, text="one")
    await _pub(bus, chat_id=1, msg_id=2, text="two")
    await _pub(bus, chat_id=1, msg_id=3, text="three")

    res = await bus.wait(chat_id=1, after_seq=0, limit=2, settle_sec=2.0, timeout_sec=5.0)
    assert [e["seq"] for e in res["events"]] == [1, 2]
    assert res["last_seq"] == 2
    assert res["settled"] is False


async def test_publish_and_wait_preserve_chat_username() -> None:
    bus = EventBus()
    rec = await _pub(bus, chat_id=-100123, msg_id=1, chat_username="@DevChat", text="hi")
    rec_no_uname = await _pub(bus, chat_id=55, msg_id=2, text="dm")

    assert rec.chat_username == "DevChat"
    assert rec_no_uname.chat_username is None

    res = await bus.wait(after_seq=0, timeout_sec=0.1)
    assert len(res["events"]) == 2
    assert res["events"][0]["chat_username"] == "DevChat"
    assert "chat_username" not in res["events"][1]


async def test_wait_kinds_filter_validation_and_settle_isolation() -> None:
    bus = EventBus()
    await _pub(bus, kind="new", msg_id=1, text="msg")
    await _pub(bus, kind="reaction", msg_id=1, text="[reaction 👍]")
    await _pub(bus, kind="edit", msg_id=1, text="msg edited")
    await _pub(bus, kind="delete", msg_id=1, text="")

    # kinds=None remains unfiltered for direct EventBus callers.
    all_res = await bus.wait(after_seq=0, timeout_sec=0.1)
    assert [e["kind"] for e in all_res["events"]] == ["new", "reaction", "edit", "delete"]

    # Explicit kinds filter normalizes case/duplicates and filters accurately.
    only_new = await bus.wait(after_seq=0, kinds=["NEW", "new"], timeout_sec=0.1)
    assert [e["kind"] for e in only_new["events"]] == ["new"]
    assert only_new["last_seq"] == 4

    react_and_edit = await bus.wait(after_seq=0, kinds=["reaction", "edit"], timeout_sec=0.1)
    assert [e["kind"] for e in react_and_edit["events"]] == ["reaction", "edit"]

    # Invalid/empty kinds fail fast with INVALID_ARGUMENT.
    for bad in ([], ["bogus"], "new", [123]):
        with pytest.raises(GramgrepError) as exc_info:
            await bus.wait(after_seq=0, kinds=bad, timeout_sec=0.1)  # type: ignore[arg-type]
        assert exc_info.value.code == "INVALID_ARGUMENT"

    # Non-matching kinds do not wake wait or extend settle_sec.
    start_seq = bus.last_seq

    async def producer() -> None:
        await asyncio.sleep(0.02)
        await _pub(bus, kind="new", msg_id=2, text="first")
        await asyncio.sleep(0.02)
        await _pub(bus, kind="reaction", msg_id=2, text="[reaction 🔥]")

    prod = asyncio.create_task(producer())
    settled = await bus.wait(after_seq=start_seq, kinds=["new"], settle_sec=0.06, timeout_sec=1.0)
    await prod
    assert settled["settled"] is True
    assert [e["kind"] for e in settled["events"]] == ["new"]
    assert [e["msg_id"] for e in settled["events"]] == [2]
