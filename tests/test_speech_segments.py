"""Tests for speech segment normalization and MirrorStore transcript segment storage."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from gramgrep.mirror import MirrorStore
from gramgrep.speech import (
    MAX_RAW_SEGMENT_TEXT_CHARS,
    MAX_RAW_SEGMENTS,
    MAX_SEGMENT_TEXT_CHARS,
    MAX_SEGMENTS,
    MAX_SEGMENTS_BYTES,
    MAX_STORED_SEGMENTS_JSON_CHARS,
    MAX_TIMESTAMP_SECONDS,
    normalize_segments,
    parse_segments_json,
    serialize_segments,
)


@pytest.mark.parametrize(
    "raw",
    [None, {}, "hello", b"bytes", 123, 3.14, True, False, {1, 2}],
)
def test_normalize_segments_rejects_non_sequence_containers(raw: object) -> None:
    assert normalize_segments(raw) == []


def test_normalize_segments_sorts_strips_extra_fields_and_sanitizes() -> None:
    raw = [
        {
            "id": 2,
            "seek": 100,
            "start": 4.2567,
            "end": 7.8912,
            "text": "  Второй\x00 сегмент\u202e  ",
            "tokens": [10, 20],
            "avg_logprob": -0.15,
            "speaker": "A",
        },
        {
            "start": -0.0,
            "end": 2,
            "text": "\tПервый сегмент\n",
        },
        {
            "start": 2.0,
            "end": 2.0,
            "text": "Мгновенная реплика",
        },
        {
            "start": 2.0,
            "end": 3.5,
            "text": "Позже по end",
        },
        {
            "start": 2.0,
            "end": 2.0,
            "text": "Стабильный порядок",
        },
    ]

    result = normalize_segments(raw)

    assert result == [
        {"start": 0.0, "end": 2.0, "text": "Первый сегмент"},
        {"start": 2.0, "end": 2.0, "text": "Мгновенная реплика"},
        {"start": 2.0, "end": 2.0, "text": "Стабильный порядок"},
        {"start": 2.0, "end": 3.5, "text": "Позже по end"},
        {"start": 4.257, "end": 7.891, "text": "Второй сегмент"},
    ]
    assert math.copysign(1.0, result[0]["start"]) == 1.0
    assert all(set(seg.keys()) == {"start", "end", "text"} for seg in result)
    assert all(isinstance(seg["start"], float) and isinstance(seg["end"], float) for seg in result)


def test_normalize_segments_drops_invalid_entries_without_fabricating_timecodes() -> None:
    raw = [
        None,
        123,
        "not a mapping",
        [],
        {"start": 0.0, "text": "missing end"},
        {"end": 1.0, "text": "missing start"},
        {"text": "no timestamps at all"},
        {"start": True, "end": 2.0, "text": "bool start"},
        {"start": 0.0, "end": False, "text": "bool end"},
        {"start": "0.0", "end": "1.0", "text": "string timestamps"},
        {"start": float("nan"), "end": 1.0, "text": "nan start"},
        {"start": 0.0, "end": float("nan"), "text": "nan end"},
        {"start": float("inf"), "end": float("inf"), "text": "inf"},
        {"start": float("-inf"), "end": 1.0, "text": "neg inf"},
        {"start": -0.001, "end": 1.0, "text": "negative start"},
        {"start": 0.0, "end": -1.0, "text": "negative end"},
        {"start": 5.0, "end": 4.0, "text": "inverted"},
        {"start": 1.0004, "end": 1.0001, "text": "sub-millisecond inverted"},
        {"start": 10**400, "end": 10**400 + 1, "text": "overflow int"},
        {"start": 0.0, "end": MAX_TIMESTAMP_SECONDS + 1.0, "text": "too large"},
        {"start": 0.0, "end": 1.0, "text": None},
        {"start": 0.0, "end": 1.0, "text": 42},
        {"start": 0.0, "end": 1.0, "text": ""},
        {"start": 0.0, "end": 1.0, "text": "   \t\r\n  "},
        {"start": 0.0, "end": 1.0, "text": "\x00\x07\u202e\u2066"},
        {"start": 0.0, "end": 1.0, "text": "x" * (MAX_SEGMENT_TEXT_CHARS + 1)},
        {"start": 0.0, "end": 1.0, "text": "\x00" * (MAX_RAW_SEGMENT_TEXT_CHARS + 1)},
        {"start": 1.0, "end": 2.5, "text": "ok"},
    ]

    assert normalize_segments(raw) == [{"start": 1.0, "end": 2.5, "text": "ok"}]


def test_normalize_segments_text_length_boundary_after_sanitization() -> None:
    exact_text = "a" * MAX_SEGMENT_TEXT_CHARS
    # Raw text longer than MAX_SEGMENT_TEXT_CHARS because of control chars,
    # but within MAX_RAW_SEGMENT_TEXT_CHARS and clean length <= MAX_SEGMENT_TEXT_CHARS.
    sanitized_ok = ("\x00" * 500) + exact_text
    too_long_clean = "b" * (MAX_SEGMENT_TEXT_CHARS + 1)

    res = normalize_segments(
        (
            {"start": 0.0, "end": 1.0, "text": exact_text},
            {"start": 1.0, "end": 2.0, "text": sanitized_ok},
            {"start": 2.0, "end": 3.0, "text": too_long_clean},
        )
    )
    assert len(res) == 2
    assert res[0] == {"start": 0.0, "end": 1.0, "text": exact_text}
    assert res[1] == {"start": 1.0, "end": 2.0, "text": exact_text}


def test_normalize_segments_enforces_count_and_raw_scan_bounds() -> None:
    # Reverse-ordered input larger than MAX_SEGMENTS but within MAX_RAW_SEGMENTS:
    # should sort first and return the chronological prefix of MAX_SEGMENTS.
    total = MAX_SEGMENTS + 25
    raw = [{"start": float(i), "end": float(i) + 0.5, "text": "s"} for i in range(total - 1, -1, -1)]
    res = normalize_segments(raw)
    assert len(res) == MAX_SEGMENTS
    assert res[0]["start"] == 0.0
    assert res[-1]["start"] == float(MAX_SEGMENTS - 1)

    # Hostile input exceeding MAX_RAW_SEGMENTS stops inspecting after MAX_RAW_SEGMENTS items.
    hostile = [{"start": 0.0, "end": -1.0, "text": "bad"}] * MAX_RAW_SEGMENTS + [
        {"start": 0.0, "end": 1.0, "text": "past scan limit"}
    ]
    assert normalize_segments(hostile) == []


def test_normalize_segments_enforces_byte_budget_without_skipping_middle() -> None:
    # Multi-byte UTF-8 Cyrillic characters (~1000 chars -> ~2000 bytes per segment).
    chunk = "я" * 1000
    raw = [{"start": float(i), "end": float(i) + 0.5, "text": chunk} for i in range(300)]
    # Add a tiny late segment that would fit individually if we didn't stop at the chronological cut.
    raw.append({"start": 999.0, "end": 1000.0, "text": "tail"})

    res = normalize_segments(raw)
    assert 0 < len(res) < 300
    assert res[-1]["text"] == chunk
    assert [seg["start"] for seg in res] == [float(i) for i in range(len(res))]

    encoded = json.dumps(res, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    assert len(encoded) <= MAX_SEGMENTS_BYTES


def test_serialize_and_parse_segments_json_round_trip_and_corruption() -> None:
    assert serialize_segments(None) is None
    assert serialize_segments([]) is None
    assert serialize_segments([{"start": -1, "end": 2, "text": "bad"}]) is None

    encoded = serialize_segments([{"start": 1.5, "end": 3.0, "text": "Привет", "extra": 99}])
    assert encoded == '[{"start":1.5,"end":3.0,"text":"Привет"}]'
    assert parse_segments_json(encoded) == [{"start": 1.5, "end": 3.0, "text": "Привет"}]

    for bad in (None, "", "   ", "{not json", "{}", '"str"', "123", "null"):
        assert parse_segments_json(bad) == []

    oversized = "[" + (" " * MAX_STORED_SEGMENTS_JSON_CHARS) + "]"
    assert parse_segments_json(oversized) == []
    assert parse_segments_json("[" * 2000 + "]" * 2000) == []
    assert normalize_segments([{"start": 0, "end": 1, "text": "\ud800"}]) == []


def test_mirror_additive_idempotent_migration_does_not_reset_history(tmp_path: Path) -> None:
    db_path = tmp_path / "v13_mirror.sqlite3"
    # Build a realistic v1.3.x DB (user_version=2) and then downgrade transcripts table to legacy 6 columns.
    with MirrorStore(db_path) as store:
        store.upsert_chats("main", [{"chat_id": 42, "chat_type": "user", "title": "Alice"}])
        store.upsert_messages(
            "main",
            [{"chat_id": 42, "msg_id": 10, "text": "voice msg", "date_utc": "2026-12-10T10:00:00Z"}],
        )
        store.update_chat_coverage(
            "main",
            42,
            history_complete=True,
            last_backfill_at="2026-12-15T09:30:00Z",
        )
        store.save_transcript("main", 42, 10, "whisper-1", "Старый транскрипт про релиз")

    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            DROP TRIGGER transcripts_ai;
            DROP TRIGGER transcripts_ad;
            DROP TRIGGER transcripts_au;
            CREATE TABLE transcripts_legacy (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                model TEXT,
                text TEXT,
                created_at TEXT,
                PRIMARY KEY (account, chat_id, msg_id)
            );
            INSERT INTO transcripts_legacy (account, chat_id, msg_id, model, text, created_at)
            SELECT account, chat_id, msg_id, model, text, created_at FROM transcripts;
            DROP TABLE transcripts;
            ALTER TABLE transcripts_legacy RENAME TO transcripts;
            CREATE TRIGGER transcripts_ai AFTER INSERT ON transcripts BEGIN
                INSERT INTO transcripts_fts(rowid, text) VALUES (new.rowid, COALESCE(new.text, ''));
            END;
            CREATE TRIGGER transcripts_ad AFTER DELETE ON transcripts BEGIN
                INSERT INTO transcripts_fts(transcripts_fts, rowid, text)
                VALUES ('delete', old.rowid, COALESCE(old.text, ''));
            END;
            CREATE TRIGGER transcripts_au AFTER UPDATE ON transcripts BEGIN
                INSERT INTO transcripts_fts(transcripts_fts, rowid, text)
                VALUES ('delete', old.rowid, COALESCE(old.text, ''));
                INSERT INTO transcripts_fts(rowid, text) VALUES (new.rowid, COALESCE(new.text, ''));
            END;
            INSERT INTO transcripts_fts(transcripts_fts) VALUES('rebuild');
            PRAGMA user_version = 2;
            """
        )
        cols_before = {row[1] for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
        assert "segments_json" not in cols_before
        assert "source_id" not in cols_before

    # Open twice to confirm additive migration and full idempotency without re-running history repair.
    for _ in range(2):
        with MirrorStore(db_path) as store:
            meta = store.get_chat_sync_meta("main", 42)
            assert meta is not None
            assert meta["history_complete"] is True
            assert meta["last_backfill_at"] == "2026-12-15T09:30:00Z"
            assert meta["synced_messages_count"] == 1

            tr = store.get_transcript("main", 42, 10)
            assert tr is not None
            assert tr["model"] == "whisper-1"
            assert tr["text"] == "Старый транскрипт про релиз"
            assert tr["segments"] == []
            assert tr["source_id"] is None

    with sqlite3.connect(db_path) as conn:
        cols_after = {row[1] for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
        assert {"segments_json", "source_id"}.issubset(cols_after)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        hits = conn.execute(
            "SELECT t.msg_id FROM transcripts_fts f JOIN transcripts t ON t.rowid=f.rowid "
            "WHERE transcripts_fts MATCH 'релиз'"
        ).fetchall()
        assert [r[0] for r in hits] == [10]
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('integrity-check')")


def test_mirror_save_replace_without_segments_empty_protection_and_fts(tmp_path: Path) -> None:
    db_path = tmp_path / "segments.sqlite3"
    with MirrorStore(db_path) as store:
        # Keyword-only enforcement for segments and source_id
        save_fn: Any = store.save_transcript
        with pytest.raises(TypeError):
            save_fn("main", 10, 1, "whisper-1", "hello", None, [])

        # Backwards-compatible call without segments/source_id
        store.save_transcript("main", 10, 1, "whisper-1", "Первый вариант")
        tr = store.get_transcript("main", 10, 1)
        assert tr is not None
        assert tr["text"] == "Первый вариант"
        assert tr["segments"] == []
        assert tr["source_id"] is None

        # Save with unsorted/dirty segments and dirty source_id
        store.save_transcript(
            "main",
            10,
            1,
            "whisper-large-v3",
            "Обсудили квартальный бюджет",
            segments=[
                {"start": 5.0, "end": 8.0, "text": "  про бюджет\x00  ", "id": 1},
                {"start": 0.0, "end": 4.5, "text": "Обсудили квартальный"},
                {"start": -1.0, "end": 2.0, "text": "drop me"},
            ],
            source_id="  doc:12345\n\x00 ",
        )
        tr = store.get_transcript("main", 10, 1)
        assert tr is not None
        assert tr["model"] == "whisper-large-v3"
        assert tr["text"] == "Обсудили квартальный бюджет"
        assert tr["segments"] == [
            {"start": 0.0, "end": 4.5, "text": "Обсудили квартальный"},
            {"start": 5.0, "end": 8.0, "text": "про бюджет"},
        ]
        assert tr["source_id"] == "doc:12345"

        # Empty STT must NOT overwrite existing text, segments, or source_id
        for blank in ("", " \t\n ", "\x00\u202e"):
            store.save_transcript(
                "main",
                10,
                1,
                "broken-model",
                blank,
                segments=[{"start": 0.0, "end": 1.0, "text": "should not overwrite"}],
                source_id="doc:99999",
            )
        tr_after_blank = store.get_transcript("main", 10, 1)
        assert tr_after_blank == tr

        # Replacement WITHOUT segments clears stale segments and updates source_id
        store.save_transcript(
            "main",
            10,
            1,
            "plain-stt",
            "Финальная смета утверждена",
            source_id="doc:67890",
        )
        tr_replaced = store.get_transcript("main", 10, 1)
        assert tr_replaced is not None
        assert tr_replaced["model"] == "plain-stt"
        assert tr_replaced["text"] == "Финальная смета утверждена"
        assert tr_replaced["segments"] == []
        assert tr_replaced["source_id"] == "doc:67890"

        # Save segments again, then replace with all-invalid segments & omitted source_id
        store.save_transcript(
            "main",
            10,
            1,
            "whisper-large-v3",
            "Финальная смета утверждена",
            segments=[{"start": 0.0, "end": 2.0, "text": "Финальная смета"}],
            source_id="doc:67890",
        )
        tr_with_seg = store.get_transcript("main", 10, 1)
        assert tr_with_seg is not None
        assert len(tr_with_seg["segments"]) == 1

        store.save_transcript(
            "main",
            10,
            1,
            "whisper-large-v3",
            "Финальная смета утверждена",
            segments=[{"start": float("nan"), "end": 1.0, "text": "bad"}],
        )
        tr_cleared = store.get_transcript("main", 10, 1)
        assert tr_cleared is not None
        assert tr_cleared["segments"] == []
        assert tr_cleared["source_id"] is None

    # Verify raw DB state and FTS consistency after updates
    with sqlite3.connect(db_path) as conn:
        raw_row = conn.execute(
            "SELECT segments_json, source_id FROM transcripts WHERE account='main' AND chat_id=10 AND msg_id=1"
        ).fetchone()
        assert raw_row == (None, None)

        assert (
            conn.execute(
                "SELECT rowid FROM transcripts_fts WHERE transcripts_fts MATCH 'квартальный'"
            ).fetchall()
            == []
        )
        hits = conn.execute(
            "SELECT t.msg_id FROM transcripts_fts f JOIN transcripts t ON t.rowid=f.rowid "
            "WHERE transcripts_fts MATCH 'смета'"
        ).fetchall()
        assert [r[0] for r in hits] == [1]
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('integrity-check')")

        # Corrupt segments_json directly in DB -> get_transcript degrades safely to []
        conn.execute(
            "UPDATE transcripts SET segments_json = '{corrupt', source_id = '   ' "
            "WHERE account='main' AND chat_id=10 AND msg_id=1"
        )
        conn.commit()

    with MirrorStore(db_path) as store:
        tr_corrupt = store.get_transcript("main", 10, 1)
        assert tr_corrupt is not None
        assert tr_corrupt["text"] == "Финальная смета утверждена"
        assert tr_corrupt["segments"] == []
        assert tr_corrupt["source_id"] is None


def test_premium_cache_migrates_once_keeps_one_fts_hit_and_prunes_both(tmp_path):
    db_path = tmp_path / "premium.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
            CREATE TABLE transcripts (
                account TEXT, chat_id INTEGER, msg_id INTEGER, model TEXT, text TEXT, created_at TEXT,
                segments_json TEXT, source_id TEXT, PRIMARY KEY(account, chat_id, msg_id)
            );
            INSERT INTO transcripts VALUES ('main', 1, 2, 'telegram', 'native', '2020-01-01', NULL, 'document:2');
        """)
    with MirrorStore(db_path) as store:
        assert store.get_transcript("main", 1, 2)["origin"] == "telegram"
        # Provider model names are user-configurable, including the name of the native service.
        store.save_transcript("main", 1, 2, "telegram", "provider", "2020-01-01", source_id="document:2")
    with MirrorStore(db_path) as store:
        assert store.get_transcript("main", 1, 2)["origin"] == "external"
        assert store.get_transcript("main", 1, 2, prefer_telegram=True)["text"] == "native"
        with sqlite3.connect(db_path) as db:
            assert db.execute(
                "SELECT text FROM transcripts_fts WHERE transcripts_fts MATCH 'native OR provider'"
            ).fetchall() == [("provider",)]
            db.execute("INSERT INTO transcripts_fts(transcripts_fts, rank) VALUES('integrity-check', 1)")
        store.prune_old(retention_days=1)
        assert store.get_transcript("main", 1, 2, prefer_telegram=True) is None
