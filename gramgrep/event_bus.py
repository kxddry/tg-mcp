"""Bounded in-memory live EventBus for Telethon updates and `wait`."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from collections.abc import Callable, Collection
from typing import Any

from gramgrep.models import EventRecord, normalize_event_kinds


class EventBus:
    """Thread/task-safe bounded ring buffer of `EventRecord`s with wake-on-publish."""

    def __init__(
        self,
        max_events: int = 2000,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        self._max_events = int(max_events)
        self._clock = clock
        self._boot_id = secrets.token_hex(6)
        self._seq = 0
        self._events: deque[EventRecord] = deque(maxlen=self._max_events)
        self._cond = asyncio.Condition()

    @property
    def boot_id(self) -> str:
        return self._boot_id

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def max_events(self) -> int:
        return self._max_events

    def __len__(self) -> int:
        return len(self._events)

    async def publish(
        self,
        *,
        account: str,
        kind: str,
        chat_id: int,
        chat_type: str,
        chat_title: str,
        msg_id: int,
        date_utc: str,
        chat_username: str | None = None,
        sender_id: int | None = None,
        sender_name: str = "",
        sender_username: str | None = None,
        sender_bot: bool = False,
        out: bool = False,
        addressed: bool = False,
        topic_id: int | None = None,
        reply_to_id: int | None = None,
        text: str = "",
        media_type: str | None = None,
        reactions: list[dict[str, Any]] | None = None,
        recent_reactions: list[dict[str, Any]] | None = None,
    ) -> EventRecord:
        """Assign the next monotonic sequence number, buffer the event, and wake waiters."""
        norm_chat_username = (
            chat_username.strip().lstrip("@") or None if isinstance(chat_username, str) else None
        )
        async with self._cond:
            self._seq += 1
            record = EventRecord(
                seq=self._seq,
                account=account,
                kind=kind,
                chat_id=chat_id,
                chat_type=chat_type,
                chat_title=chat_title,
                msg_id=msg_id,
                date_utc=date_utc,
                chat_username=norm_chat_username,
                sender_id=sender_id,
                sender_name=sender_name,
                sender_username=sender_username,
                sender_bot=sender_bot,
                out=out,
                addressed=addressed,
                topic_id=topic_id,
                reply_to_id=reply_to_id,
                text=text,
                media_type=media_type,
                reactions=reactions,
                recent_reactions=recent_reactions,
            )
            self._events.append(record)
            self._cond.notify_all()
            return record

    async def wait(
        self,
        *,
        account: str | None = None,
        chat_id: int | None = None,
        kinds: Collection[str] | None = None,
        after_seq: int = 0,
        boot_id: str | None = None,
        settle_sec: float = 0.0,
        timeout_sec: float = 30.0,
        limit: int = 50,
        include_text: bool = True,
    ) -> dict[str, Any]:
        """Wait for matching events after `after_seq`, with optional settle debounce."""
        eff_settle = max(0.0, float(settle_sec))
        eff_timeout = max(0.0, float(timeout_sec))
        eff_limit = max(1, int(limit))
        allowed_kinds: frozenset[str] | None = (
            frozenset(normalize_event_kinds(kinds)) if kinds is not None else None
        )

        def _matches(ev: EventRecord) -> bool:
            if account is not None and ev.account != account:
                return False
            if chat_id is not None and ev.chat_id != chat_id:
                return False
            if allowed_kinds is not None and ev.kind not in allowed_kinds:
                return False
            return True

        async with self._cond:
            reset = bool(boot_id is not None and boot_id != "" and boot_id != self._boot_id)
            if after_seq == -1:
                cursor_seq = self._seq
            elif reset:
                cursor_seq = 0
            else:
                cursor_seq = max(0, int(after_seq))

            gap = False
            if after_seq != -1 and self._events:
                oldest_seq = self._events[0].seq
                if cursor_seq < oldest_seq - 1:
                    gap = True

            scan_seq = cursor_seq
            collected: list[EventRecord] = []

            def _drain() -> int:
                """Scan buffered events newer than `scan_seq`; return count of new matches."""
                nonlocal scan_seq, gap
                if self._events:
                    oldest_seq = self._events[0].seq
                    if scan_seq < oldest_seq - 1:
                        gap = True
                added = 0
                for ev in self._events:
                    if ev.seq <= scan_seq:
                        continue
                    if _matches(ev):
                        if len(collected) >= eff_limit:
                            break
                        collected.append(ev)
                        scan_seq = ev.seq
                        added += 1
                        if len(collected) >= eff_limit:
                            break
                    else:
                        if len(collected) < eff_limit:
                            scan_seq = ev.seq
                return added

            now = self._clock()
            deadline = now + eff_timeout
            settle_deadline: float | None = None
            settled = False

            if _drain() > 0:
                if eff_settle > 0.0 and len(collected) < eff_limit:
                    settle_deadline = now + eff_settle
                elif eff_settle <= 0.0:
                    settled = True

            while True:
                # Done if batch is full or no settle wait is needed once we have events.
                if len(collected) >= eff_limit:
                    if eff_settle <= 0.0:
                        settled = True
                    break
                if collected and eff_settle <= 0.0:
                    settled = True
                    break

                now = self._clock()
                if settle_deadline is not None and now >= settle_deadline:
                    settled = True
                    break
                if now >= deadline:
                    break

                target_deadline = min(deadline, settle_deadline) if settle_deadline is not None else deadline
                wait_for = target_deadline - now
                if wait_for <= 0.0:
                    if settle_deadline is not None and now >= settle_deadline:
                        settled = True
                    break

                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=wait_for)
                except TimeoutError:
                    # Drain one last time in case an event arrived right at the timeout boundary.
                    added = _drain()
                    now = self._clock()
                    if added > 0 and len(collected) < eff_limit and eff_settle > 0.0:
                        settle_deadline = now + eff_settle
                        if now >= deadline:
                            break
                        continue
                    if (
                        settle_deadline is not None
                        and now >= settle_deadline
                        and (settle_deadline <= deadline or now < deadline)
                    ):
                        settled = True
                    elif collected and eff_settle <= 0.0:
                        settled = True
                    break

                added = _drain()
                if added > 0:
                    now = self._clock()
                    if eff_settle > 0.0:
                        settle_deadline = now + eff_settle
                    else:
                        settled = True
                        break

            last_seq = scan_seq if collected else self._seq
            return {
                "boot_id": self._boot_id,
                "last_seq": last_seq,
                "reset": reset,
                "gap": gap,
                "settled": settled,
                "events": [ev.to_dict(include_text=include_text) for ev in collected],
            }
