"""Unit tests for tg_mcp.mirror.MirrorStore."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tg_mcp.mirror import MirrorStore


def _iso_days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_init_creates_dirs_pragmas_tables_and_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "dir" / "mirror.sqlite3"
    store = MirrorStore(db_path, retention_days=60)
    try:
        assert db_path.exists()
        assert store.db_path == db_path
        assert store.retention_days == 60

        conn = sqlite3.connect(db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode.lower() == "wal"

            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            expected_tables = {
                "accounts",
                "chats",
                "topics",
                "messages",
                "messages_fts",
                "contacts",
                "drafts",
                "folders",
                "transcripts",
                "transcripts_fts",
                "sync_state",
            }
            assert expected_tables.issubset(tables)

            indexes = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert {
                "idx_messages_chat_date",
                "idx_messages_date",
                "idx_chats_last",
            }.issubset(indexes)

            triggers = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
            }
            assert {
                "messages_ai",
                "messages_au",
                "messages_ad",
                "transcripts_ai",
                "transcripts_au",
                "transcripts_ad",
            }.issubset(triggers)
        finally:
            conn.close()
    finally:
        store.close()


def test_upsert_accounts_chats_topics_and_sanitization(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_account(
            "main",
            user_id=101,
            username="@ivan\x00",
            name="Ivan\n\u202ePetrov",
            is_premium=True,
        )
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -1001,
                    "chat_type": "supergroup",
                    "title": "Dev\x07\nChat\u202e",
                    "username": "@devchat",
                    "is_forum": True,
                    "is_archived": False,
                    "is_muted": False,
                    "unread_count": 3,
                    "last_msg_id": 50,
                    "last_msg_at": "2026-12-14T10:00:00Z",
                    "last_msg_out": False,
                    "about": "Team\x00\ndiscussion",
                    "folder_ids": [0, 2],
                }
            ],
        )
        # Partial update should preserve about and folder_ids_json
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -1001,
                    "title": "Dev Chat Renamed",
                    "username": "devchat",
                    "unread_count": 5,
                }
            ],
        )
        # touch_chat_last_message advances forward, ignores older msg_id
        store.touch_chat_last_message("main", -1001, 49, "2026-12-14T09:00:00Z", False)
        store.touch_chat_last_message("main", -1001, 55, "2026-12-14T11:00:00Z", True)

        store.upsert_topics(
            "main",
            [
                {"topic_id": 10, "title": "Releases\n2026", "is_pinned": True, "unread_count": 2},
                {"topic_id": 11, "title": "Closed Topic", "is_closed": True},
            ],
            chat_id=-1001,
        )

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            acc = dict(conn.execute("SELECT * FROM accounts WHERE account='main'").fetchone())
            assert acc["user_id"] == 101
            assert acc["username"] == "ivan"
            assert acc["name"] == "Ivan Petrov"
            assert acc["is_premium"] == 1

            chat = dict(conn.execute("SELECT * FROM chats WHERE chat_id=-1001").fetchone())
            assert chat["title"] == "Dev Chat Renamed"
            assert chat["about"] == "Team\ndiscussion"
            assert json.loads(chat["folder_ids_json"]) == [0, 2]
            assert chat["last_msg_id"] == 55
            assert chat["last_msg_at"] == "2026-12-14T11:00:00Z"
            assert chat["last_msg_out"] == 1

            topics = [
                dict(r)
                for r in conn.execute("SELECT * FROM topics WHERE chat_id=-1001 ORDER BY topic_id").fetchall()
            ]
            assert len(topics) == 2
            assert topics[0]["title"] == "Releases 2026"
            assert topics[0]["is_pinned"] == 1
            assert topics[1]["is_closed"] == 1
        finally:
            conn.close()


def test_messages_fts5_russian_english_insert_update_delete_and_integrity(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        recent = _iso_days_ago(1)
        old = _iso_days_ago(120)
        count = store.upsert_messages(
            "main",
            [
                {
                    "chat_id": 100,
                    "msg_id": 1,
                    "sender_id": 7,
                    "sender_name": "Иван\x00 Петров",
                    "sender_username": "@ivanp",
                    "out": False,
                    "date_utc": recent,
                    "text": "Согласовали бюджет проекта на декабрь\u202e и deadline",
                    "links": ["https://example.com/budget"],
                    "custom_emojis": [{"document_id": 999, "alt": "🔥"}],
                },
                {
                    "chat_id": 100,
                    "msg_id": 2,
                    "sender_id": 8,
                    "sender_name": "Alice Smith",
                    "out": True,
                    "date_utc": recent,
                    "text": "Quarterly budget review scheduled for tomorrow",
                },
                {
                    "chat_id": 100,
                    "msg_id": 3,
                    "sender_id": 9,
                    "sender_name": "Old Sender",
                    "out": False,
                    "date_utc": old,
                    "text": "Устаревшее сообщение obsolete archive",
                },
            ],
        )
        assert count == 3

        conn = sqlite3.connect(db_path)
        try:
            # Cyrillic FTS5 match (case-insensitive via unicode61)
            ru_hits = conn.execute(
                """
                SELECT m.msg_id, m.text, m.links_json
                FROM messages_fts f
                JOIN messages m ON m.rowid = f.rowid
                WHERE messages_fts MATCH 'БЮДЖЕТ'
                """
            ).fetchall()
            assert [r[0] for r in ru_hits] == [1]
            assert "\u202e" not in ru_hits[0][1]
            assert json.loads(ru_hits[0][2]) == ["https://example.com/budget"]

            # English FTS5 match
            en_hits = conn.execute(
                """
                SELECT m.msg_id FROM messages_fts f
                JOIN messages m ON m.rowid = f.rowid
                WHERE messages_fts MATCH 'quarterly'
                """
            ).fetchall()
            assert [r[0] for r in en_hits] == [2]

            # Sender column match in Cyrillic
            sender_hits = conn.execute(
                """
                SELECT m.msg_id FROM messages_fts f
                JOIN messages m ON m.rowid = f.rowid
                WHERE messages_fts MATCH 'sender_name:петров'
                """
            ).fetchall()
            assert [r[0] for r in sender_hits] == [1]

            # Edit message #1 -> old word disappears from FTS, new word appears
            store.upsert_messages(
                "main",
                [
                    {
                        "chat_id": 100,
                        "msg_id": 1,
                        "sender_name": "Иван Петров",
                        "date_utc": recent,
                        "edit_date_utc": _iso_days_ago(0),
                        "text": "Утвердили финальную смету контракта",
                        "links": None,
                    }
                ],
            )
            old_term = conn.execute(
                "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'бюджет'"
            ).fetchall()
            assert old_term == []
            new_term = conn.execute(
                """
                SELECT m.msg_id, m.links_json FROM messages_fts f
                JOIN messages m ON m.rowid = f.rowid
                WHERE messages_fts MATCH 'смету'
                """
            ).fetchall()
            assert len(new_term) == 1
            assert new_term[0][0] == 1
            assert new_term[0][1] == "[]"

            # Prune old removes msg #3 from both messages and messages_fts
            pruned = store.prune_old(retention_days=90)
            assert pruned == 1
            obsolete_hits = conn.execute(
                "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'obsolete'"
            ).fetchall()
            assert obsolete_hits == []

            # FTS5 internal integrity check must succeed cleanly
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
        finally:
            conn.close()


def test_mark_messages_deleted_scoped_and_unscoped(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        msgs = [
            {"chat_id": 10, "msg_id": i, "date_utc": _iso_days_ago(0), "text": f"msg {i}"}
            for i in range(1, 550)
        ]
        msgs.append({"chat_id": 20, "msg_id": 5, "date_utc": _iso_days_ago(0), "text": "other chat"})
        msgs.append({"chat_id": -500, "msg_id": 5, "date_utc": _iso_days_ago(0), "text": "basic group"})
        msgs.append(
            {
                "chat_id": -1001234567890,
                "msg_id": 5,
                "date_utc": _iso_days_ago(0),
                "text": "channel post with colliding msg_id",
            }
        )
        store.upsert_messages("main", msgs)

        # Scoped delete across >500 IDs (tests chunking)
        updated = store.mark_messages_deleted("main", 10, range(1, 520))
        assert updated == 519

        # Chat 20 msg 5 should remain untouched
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT is_deleted FROM messages WHERE account='main' AND chat_id=20 AND msg_id=5"
            ).fetchone()
            assert row[0] == 0

            # Unscoped delete (chat_id=None, as in Telethon private-chat MessageDeleted)
            updated2 = store.mark_messages_deleted("main", None, [5, 540])
            assert updated2 >= 3
            row2 = conn.execute(
                "SELECT is_deleted FROM messages WHERE account='main' AND chat_id=20 AND msg_id=5"
            ).fetchone()
            assert row2[0] == 1
            row_group = conn.execute(
                "SELECT is_deleted FROM messages WHERE account='main' AND chat_id=-500 AND msg_id=5"
            ).fetchone()
            assert row_group[0] == 1
            row3 = conn.execute(
                "SELECT is_deleted FROM messages WHERE account='main' AND chat_id=10 AND msg_id=540"
            ).fetchone()
            assert row3[0] == 1
            # Channel/supergroup row (chat_id <= -1000000000000) MUST NOT be corrupted by unscoped delete!
            row_chan = conn.execute(
                "SELECT is_deleted FROM messages WHERE account='main' AND chat_id=-1001234567890 AND msg_id=5"
            ).fetchone()
            assert row_chan[0] == 0
        finally:
            conn.close()


def test_contacts_and_aliases_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_contacts(
            "main",
            [
                {
                    "user_id": 500,
                    "username": "@anna",
                    "first_name": "Anna",
                    "last_name": "K",
                    "phone": "+123",
                }
            ],
        )
        store.set_alias("main", 500, "  Design Lead\x00 ")
        assert store.resolve_alias("main", "design lead") == 500
        assert store.get_alias("main", 500) == "Design Lead"

        # Re-upserting contact without alias must preserve existing alias
        store.upsert_contacts(
            "main",
            [{"user_id": 500, "username": "anna_new", "first_name": "Anna"}],
        )
        assert store.resolve_alias("main", "Design Lead") == 500

        # Assigning same alias to another user moves uniqueness cleanly
        store.set_alias("main", 501, "design lead", first_name="Boris")
        assert store.resolve_alias("main", "design lead") == 501
        assert store.get_alias("main", 500) is None

        # Multi-account isolation
        store.set_alias("work", 600, "Design Lead")
        assert store.resolve_alias("work", "design lead") == 600
        assert len(store.list_aliases()) == 2
        assert len(store.list_aliases("main")) == 1

        # Delete by alias string and by user_id
        assert store.delete_alias("main", "DESIGN LEAD") == 1
        assert store.resolve_alias("main", "design lead") is None
        assert store.delete_alias("work", 600) == 1
        assert store.list_aliases() == []

        with pytest.raises(ValueError):
            store.set_alias("main", 500, "   ")


def test_drafts_transcripts_sync_state_and_stats(tmp_path: Path) -> None:
    db_path = tmp_path / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_draft("main", 42, "hello\x00 draft", reply_to_id=10)
        store.upsert_draft("main", 42, "topic draft", topic_id=7)
        store.upsert_draft("work", 99, "work draft")

        assert store.delete_draft("main", 42, topic_id=7) == 1
        assert store.delete_draft("main", 42, topic_id=7) == 0

        # replace_drafts_for_account only touches that account
        replaced = store.replace_drafts_for_account(
            "main",
            [{"chat_id": 77, "text": "fresh draft", "topic_id": 0}],
        )
        assert replaced == 1

        # Transcripts
        assert store.get_transcript("main", 42, 100) is None
        store.save_transcript("main", 42, 100, "whisper-1", "Привет\x00 мир")
        tr = store.get_transcript("main", 42, 100)
        assert tr is not None
        assert tr["model"] == "whisper-1"
        assert tr["text"] == "Привет мир"
        store.save_transcript("main", 42, 100, "whisper-large-v3", "Updated text")
        assert store.get_transcript("main", 42, 100)["model"] == "whisper-large-v3"

        # Sync state
        assert store.get_sync_state("missing") is None
        store.set_sync_state("last_sync:main", "2026-12-14T20:00:00Z")
        assert store.get_sync_state("last_sync:main") == "2026-12-14T20:00:00Z"

        # Stats
        st = store.stats()
        assert st["drafts"] == 2  # 1 in main + 1 in work
        assert st["transcripts"] == 1
        assert st["db_size_bytes"] > 0
        assert st["retention_days"] == 90


def test_thread_safety_concurrent_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.sqlite3"
    errors: list[Exception] = []
    with MirrorStore(db_path) as store:

        def worker(tid: int) -> None:
            try:
                for i in range(25):
                    store.upsert_messages(
                        "main",
                        [
                            {
                                "chat_id": tid,
                                "msg_id": i + 1,
                                "sender_name": f"Worker {tid}",
                                "date_utc": _iso_days_ago(0),
                                "text": f"Thread {tid} message {i}",
                            }
                        ],
                    )
                    store.set_sync_state(f"worker:{tid}", str(i))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert store.stats()["messages"] == 150


def test_partial_upserts_preserve_dialog_state_pinned_and_resolve_chat_username(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "partial.sqlite3"
    with MirrorStore(db_path) as store:
        # Fresh insert with None dialog metadata defaults to 0 / "[]"
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -100777,
                    "chat_type": "supergroup",
                    "title": "Fresh Chat",
                    "username": "@Fresh_Group",
                    "is_archived": None,
                    "is_muted": None,
                    "unread_count": None,
                    "folder_ids_json": None,
                }
            ],
        )

        # Full dialog sync populates state
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -100777,
                    "chat_type": "supergroup",
                    "title": "Fresh Chat",
                    "username": "Fresh_Group",
                    "is_forum": True,
                    "is_archived": True,
                    "is_muted": True,
                    "unread_count": 14,
                    "last_msg_id": 88,
                    "last_msg_at": "2026-12-14T15:00:00Z",
                    "last_msg_out": True,
                    "about": "Original bio",
                    "folder_ids": [0, 3],
                }
            ],
        )

        # Partial single-chat update passing None must NEVER clobber dialog state
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -100777,
                    "title": "Fresh Chat Updated",
                    "username": "Fresh_Group",
                    "is_forum": None,
                    "is_archived": None,
                    "is_muted": None,
                    "unread_count": None,
                    "last_msg_id": None,
                    "last_msg_at": None,
                    "last_msg_out": None,
                    "about": None,
                    "folder_ids_json": None,
                }
            ],
        )

        # Case-insensitive username resolution scoped by account
        assert store.resolve_chat_username("main", "@fresh_group") == -100777
        assert store.resolve_chat_username("main", "FRESH_GROUP") == -100777
        assert store.resolve_chat_username("other", "fresh_group") is None
        assert store.resolve_chat_username("main", "nonexistent") is None

        # Messages: fresh insert with is_pinned=None defaults to 0; pinned=1 preserved across None updates
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": -100777,
                    "msg_id": 1,
                    "date_utc": _iso_days_ago(0),
                    "text": "v1",
                    "is_pinned": None,
                },
                {
                    "chat_id": -100777,
                    "msg_id": 2,
                    "date_utc": _iso_days_ago(0),
                    "text": "pinned",
                    "is_pinned": True,
                },
            ],
        )
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": -100777,
                    "msg_id": 2,
                    "date_utc": _iso_days_ago(0),
                    "text": "pinned edited",
                    "is_pinned": None,
                },
            ],
        )

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            chat = dict(conn.execute("SELECT * FROM chats WHERE chat_id=-100777").fetchone())
            assert chat["title"] == "Fresh Chat Updated"
            assert chat["is_forum"] == 1
            assert chat["is_archived"] == 1
            assert chat["is_muted"] == 1
            assert chat["unread_count"] == 14
            assert chat["last_msg_id"] == 88
            assert chat["last_msg_at"] == "2026-12-14T15:00:00Z"
            assert chat["last_msg_out"] == 1
            assert chat["about"] == "Original bio"
            assert json.loads(chat["folder_ids_json"]) == [0, 3]

            m1 = dict(conn.execute("SELECT * FROM messages WHERE chat_id=-100777 AND msg_id=1").fetchone())
            m2 = dict(conn.execute("SELECT * FROM messages WHERE chat_id=-100777 AND msg_id=2").fetchone())
            assert m1["is_pinned"] == 0
            assert m2["is_pinned"] == 1
            assert m2["text"] == "pinned edited"
        finally:
            conn.close()

        # Explicit False/0 DOES update both chats and messages
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": -100777,
                    "username": "Fresh_Group",
                    "is_archived": False,
                    "is_muted": False,
                    "unread_count": 0,
                    "folder_ids": [],
                }
            ],
        )
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": -100777,
                    "msg_id": 2,
                    "date_utc": _iso_days_ago(0),
                    "text": "unpinned",
                    "is_pinned": False,
                }
            ],
        )

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            chat2 = dict(conn.execute("SELECT * FROM chats WHERE chat_id=-100777").fetchone())
            assert chat2["is_archived"] == 0
            assert chat2["is_muted"] == 0
            assert chat2["unread_count"] == 0
            assert json.loads(chat2["folder_ids_json"]) == []

            m2_after = dict(
                conn.execute("SELECT * FROM messages WHERE chat_id=-100777 AND msg_id=2").fetchone()
            )
            assert m2_after["is_pinned"] == 0
        finally:
            conn.close()


def test_schema_migration_from_old_database_preserves_data_and_rebuilds_transcripts_fts(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_mirror.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE accounts (
                account TEXT PRIMARY KEY,
                user_id INTEGER,
                username TEXT,
                name TEXT,
                is_premium INTEGER DEFAULT 0,
                updated_at TEXT
            );
            CREATE TABLE chats (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_type TEXT,
                title TEXT,
                username TEXT,
                is_forum INTEGER DEFAULT 0,
                is_archived INTEGER DEFAULT 0,
                is_muted INTEGER DEFAULT 0,
                unread_count INTEGER DEFAULT 0,
                last_msg_id INTEGER,
                last_msg_at TEXT,
                last_msg_out INTEGER,
                about TEXT,
                folder_ids_json TEXT,
                updated_at TEXT,
                PRIMARY KEY (account, chat_id)
            );
            CREATE TABLE topics (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                title TEXT,
                is_closed INTEGER DEFAULT 0,
                is_pinned INTEGER DEFAULT 0,
                unread_count INTEGER DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (account, chat_id, topic_id)
            );
            CREATE TABLE messages (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                topic_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                sender_username TEXT,
                out INTEGER DEFAULT 0,
                date_utc TEXT,
                edit_date_utc TEXT,
                text TEXT,
                reply_to_id INTEGER,
                media_type TEXT,
                links_json TEXT,
                custom_emojis_json TEXT,
                views INTEGER,
                forwards INTEGER,
                is_pinned INTEGER DEFAULT 0,
                is_deleted INTEGER DEFAULT 0,
                PRIMARY KEY (account, chat_id, msg_id)
            );
            CREATE TABLE contacts (
                account TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                phone TEXT,
                is_bot INTEGER DEFAULT 0,
                alias TEXT,
                last_interaction_at TEXT,
                updated_at TEXT,
                PRIMARY KEY (account, user_id)
            );
            CREATE TABLE drafts (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER DEFAULT 0,
                text TEXT,
                reply_to_id INTEGER,
                date_utc TEXT,
                updated_at TEXT,
                PRIMARY KEY (account, chat_id, topic_id)
            );
            CREATE TABLE transcripts (
                account TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                model TEXT,
                text TEXT,
                created_at TEXT,
                PRIMARY KEY (account, chat_id, msg_id)
            );
            CREATE TABLE sync_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT
            );
            INSERT INTO chats (account, chat_id, chat_type, title, unread_count)
            VALUES ('personal', 42, 'user', 'Legacy Friend', 3);
            INSERT INTO topics (account, chat_id, topic_id, title, unread_count)
            VALUES ('personal', -1001, 5, 'Legacy Topic', 2);
            INSERT INTO messages (account, chat_id, msg_id, text, date_utc)
            VALUES ('personal', 42, 10, 'Legacy hello', '2026-12-01T10:00:00Z');
            INSERT INTO drafts (account, chat_id, topic_id, text)
            VALUES ('personal', 42, 0, 'Legacy draft');
            INSERT INTO transcripts (account, chat_id, msg_id, model, text, created_at)
            VALUES ('personal', 42, 10, 'whisper-1', 'Голосовое про бюджет и roadmap', '2026-12-01T10:01:00Z');
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Open existing legacy DB via MirrorStore -> migrates cleanly without losing rows
    with MirrorStore(db_path) as store:
        assert store.get_chat_sync_meta("personal", 42) is not None
        assert store.list_folders("personal") == []

    # Re-opening a second time must be completely idempotent
    with MirrorStore(db_path) as store:
        assert store.stats()["chats"] == 1
        assert store.stats()["transcripts"] == 1

    conn2 = sqlite3.connect(db_path)
    conn2.row_factory = sqlite3.Row
    try:
        chat_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(chats)").fetchall()}
        assert {
            "is_bot",
            "is_pinned",
            "unread_mark",
            "unread_mentions_count",
            "unread_reactions_count",
            "read_inbox_max_id",
            "read_outbox_max_id",
            "raw_dialog_unread_count",
            "view_forum_as_messages",
            "synced_messages_count",
            "oldest_synced_msg_id",
            "oldest_synced_date_utc",
            "history_complete",
            "last_backfill_at",
        }.issubset(chat_cols)

        topic_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(topics)").fetchall()}
        assert {
            "unread_mentions_count",
            "unread_reactions_count",
            "read_inbox_max_id",
            "is_muted",
            "is_hidden",
            "top_message_id",
            "last_activity_utc",
        }.issubset(topic_cols)

        msg_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(messages)").fetchall()}
        assert {
            "grouped_id",
            "forwarded_from_json",
            "action_json",
            "mentioned",
            "media_unread",
        }.issubset(msg_cols)

        draft_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(drafts)").fetchall()}
        assert {"chat_title", "chat_username", "chat_type"}.issubset(draft_cols)

        # Existing rows survived migration intact
        chat = conn2.execute("SELECT title, unread_count FROM chats WHERE chat_id=42").fetchone()
        assert (chat["title"], chat["unread_count"]) == ("Legacy Friend", 3)

        # Pre-existing transcript row was indexed into transcripts_fts on migration!
        hits = conn2.execute(
            """
            SELECT t.chat_id, t.msg_id
            FROM transcripts_fts f
            JOIN transcripts t ON t.rowid = f.rowid
            WHERE transcripts_fts MATCH 'бюджет'
            """
        ).fetchall()
        assert [(r["chat_id"], r["msg_id"]) for r in hits] == [(42, 10)]
        conn2.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('integrity-check')")
    finally:
        conn2.close()


def test_transcripts_fts_insert_update_delete_and_integrity(tmp_path: Path) -> None:
    db_path = tmp_path / "tr_fts.sqlite3"
    with MirrorStore(db_path) as store:
        store.save_transcript("main", 10, 1, "whisper-1", "Обсудили квартальный отчёт")
        store.save_transcript("main", 10, 2, "whisper-1", "Deployment checklist ready")
        # Update existing transcript -> old token removed, new token indexed
        store.save_transcript("main", 10, 1, "whisper-large-v3", "Финальная смета утверждена")

    conn = sqlite3.connect(db_path)
    try:
        assert (
            conn.execute(
                "SELECT rowid FROM transcripts_fts WHERE transcripts_fts MATCH 'квартальный'"
            ).fetchall()
            == []
        )
        ru = conn.execute(
            "SELECT t.msg_id FROM transcripts_fts f JOIN transcripts t ON t.rowid=f.rowid WHERE transcripts_fts MATCH 'СМЕТА'"
        ).fetchall()
        assert [r[0] for r in ru] == [1]
        en = conn.execute(
            "SELECT t.msg_id FROM transcripts_fts f JOIN transcripts t ON t.rowid=f.rowid WHERE transcripts_fts MATCH 'checklist'"
        ).fetchall()
        assert [r[0] for r in en] == [2]

        # Direct DELETE fires transcripts_ad trigger cleanly
        conn.execute("DELETE FROM transcripts WHERE account='main' AND chat_id=10 AND msg_id=2")
        conn.commit()
        assert (
            conn.execute(
                "SELECT rowid FROM transcripts_fts WHERE transcripts_fts MATCH 'checklist'"
            ).fetchall()
            == []
        )
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('integrity-check')")
    finally:
        conn.close()


def test_folders_coverage_forum_reconcile_read_state_and_find_message_chats(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "upgraded.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_account("personal", user_id=1, username="ivan", name="Ivan")
        store.upsert_account("agency", user_id=2, username="method", name="Method")

        # 1. Folders CRUD & account isolation
        n_pers = store.replace_folders_for_account(
            "personal",
            [
                {"folder_id": 2, "title": "Work", "is_chatlist": False, "filter": {"groups": True}},
                {"folder_id": 3, "title": "Shared", "is_chatlist": True, "filter_json": '{"bots":false}'},
            ],
        )
        assert n_pers == 2
        store.replace_folders_for_account(
            "agency",
            [{"folder_id": 2, "title": "Clients", "is_chatlist": False}],
        )
        pers_folders = store.list_folders("personal")
        assert [f["folder_id"] for f in pers_folders] == [2, 3]
        assert pers_folders[0]["title"] == "Work"
        assert json.loads(pers_folders[0]["filter_json"]) == {"groups": True}
        assert pers_folders[1]["is_chatlist"] == 1
        assert len(store.list_folders("agency")) == 1
        # Replacing personal folders does not affect agency
        store.replace_folders_for_account("personal", [{"folder_id": 5, "title": "Only"}])
        assert [f["folder_id"] for f in store.list_folders("personal")] == [5]
        assert len(store.list_folders("agency")) == 1

        # 2. Extended chat/message/draft columns & partial update preservation
        store.upsert_chats(
            "personal",
            [
                {
                    "chat_id": 100,
                    "chat_type": "user",
                    "title": "Alice",
                    "username": "alice",
                    "is_bot": False,
                    "is_pinned": True,
                    "unread_mark": True,
                    "unread_count": 4,
                    "unread_mentions_count": 1,
                    "unread_reactions_count": 2,
                    "read_inbox_max_id": 10,
                    "read_outbox_max_id": 9,
                    "last_msg_id": 15,
                    "last_msg_at": "2026-12-14T12:00:00Z",
                },
                {
                    "chat_id": -1009998887776,
                    "chat_type": "supergroup",
                    "title": "Forum Hub",
                    "is_forum": True,
                    "unread_count": 99,  # stale Telegram dialog count
                    "view_forum_as_messages": False,
                    "last_msg_id": 200,
                },
                {
                    "chat_id": 300,
                    "chat_type": "bot",
                    "title": "HelperBot",
                },
            ],
        )
        # Partial chat upsert preserves new fields via COALESCE
        store.upsert_chats("personal", [{"chat_id": 100, "title": "Alice B.", "username": "alice"}])

        store.upsert_messages(
            "personal",
            [
                {
                    "chat_id": 100,
                    "msg_id": 11,
                    "out": False,
                    "date_utc": "2026-12-14T10:00:00Z",
                    "text": "msg 11",
                    "grouped_id": 777001,
                    "forwarded_from": {"from_name": "Bob"},
                    "action": {"type": "pin"},
                    "mentioned": True,
                    "media_unread": True,
                },
                {
                    "chat_id": 100,
                    "msg_id": 12,
                    "out": True,
                    "date_utc": "2026-12-14T10:05:00Z",
                    "text": "msg 12 out",
                },
                {
                    "chat_id": 100,
                    "msg_id": 13,
                    "out": False,
                    "date_utc": "2026-12-14T10:10:00Z",
                    "text": "msg 13",
                },
                {
                    "chat_id": 100,
                    "msg_id": 14,
                    "out": False,
                    "date_utc": "2026-12-14T10:15:00Z",
                    "text": "msg 14 deleted",
                    "is_deleted": True,
                },
                {
                    "chat_id": 100,
                    "msg_id": 15,
                    "out": False,
                    "date_utc": "2026-12-14T10:20:00Z",
                    "text": "msg 15",
                },
                # Channel message with colliding msg_id=11 (must be excluded by find_message_chats!)
                {
                    "chat_id": -1009998887776,
                    "msg_id": 11,
                    "out": False,
                    "date_utc": "2026-12-14T11:00:00Z",
                    "text": "channel msg 11",
                },
                # Basic group message (non-channel -> MUST be included by find_message_chats!)
                {
                    "chat_id": -555,
                    "msg_id": 77,
                    "out": False,
                    "date_utc": "2026-12-14T11:05:00Z",
                    "text": "basic group msg",
                },
            ],
        )

        # Partial message edit preserves grouped_id, forwarded_from_json, action_json, mentioned, media_unread
        store.upsert_messages(
            "personal",
            [{"chat_id": 100, "msg_id": 11, "text": "msg 11 edited", "date_utc": "2026-12-14T10:00:00Z"}],
        )

        # Drafts with chat metadata
        store.upsert_draft(
            "personal",
            100,
            "draft v1",
            chat_title="Alice B.",
            chat_username="@alice",
            chat_type="user",
        )
        store.upsert_draft("personal", 100, "draft v2")  # preserves chat_title/username/type

        # 3. update_chat_coverage & get_chat_sync_meta
        cov = store.update_chat_coverage(
            "personal",
            100,
            history_complete=True,
            last_backfill_at="2026-12-14T12:30:00Z",
        )
        assert cov["synced_messages_count"] == 4  # msgs 11, 12, 13, 15 (14 is deleted)
        assert cov["oldest_synced_msg_id"] == 11
        assert cov["oldest_synced_date_utc"] == "2026-12-14T10:00:00Z"
        assert cov["history_complete"] is True
        assert cov["last_backfill_at"] == "2026-12-14T12:30:00Z"

        # Calling update_chat_coverage without flags preserves history_complete & last_backfill_at
        cov2 = store.update_chat_coverage("personal", 100)
        assert cov2["history_complete"] is True
        assert cov2["last_backfill_at"] == "2026-12-14T12:30:00Z"

        meta = store.get_chat_sync_meta("personal", 100)
        assert meta is not None
        assert meta["last_msg_id"] == 15
        assert meta["synced_messages_count"] == 4
        assert meta["oldest_synced_msg_id"] == 11
        assert meta["history_complete"] is True
        assert meta["is_forum"] is False
        assert store.get_chat_sync_meta("personal", 999999) is None

        # 4. touch_chat_last_message increments unread_count + synced_messages_count on incoming new msg
        store.touch_chat_last_message("personal", 100, 16, "2026-12-14T12:05:00Z", False)
        meta_after_in = store.get_chat_sync_meta("personal", 100)
        assert meta_after_in is not None
        assert meta_after_in["last_msg_id"] == 16
        assert meta_after_in["unread_count"] == 5
        assert meta_after_in["synced_messages_count"] == 5

        # Duplicate/older msg_id does NOT double-increment
        store.touch_chat_last_message("personal", 100, 16, "2026-12-14T12:05:00Z", False)
        assert store.get_chat_sync_meta("personal", 100)["unread_count"] == 5
        assert store.get_chat_sync_meta("personal", 100)["synced_messages_count"] == 5

        # Outgoing new msg advances last_msg_id and synced_messages_count without touching unread_count
        store.touch_chat_last_message("personal", 100, 17, "2026-12-14T12:06:00Z", True)
        assert store.get_chat_sync_meta("personal", 100)["unread_count"] == 5
        assert store.get_chat_sync_meta("personal", 100)["synced_messages_count"] == 6

        # 5. mark_chat_read (partial then full), set_chat_unread_mark, update_chat_mute
        store.mark_chat_read("personal", 100, 11)
        # Incoming non-deleted msgs > 11 are: 13, 15 (12 is out=1, 14 is deleted) -> 2
        assert store.get_chat_sync_meta("personal", 100)["unread_count"] == 2
        store.mark_chat_read("personal", 100, 17)
        assert store.get_chat_sync_meta("personal", 100)["unread_count"] == 0
        store.set_chat_unread_mark("personal", 100, True)
        store.update_chat_mute("personal", 100, True)

        # 6. Forum topics, get_cached_topics, reconcile_forum_unread, mark_topic_read
        now_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_ts = _iso_days_ago(2)
        store.upsert_topics(
            "personal",
            [
                {
                    "topic_id": 1,
                    "title": "General",
                    "unread_count": 3,
                    "unread_mentions_count": 1,
                    "unread_reactions_count": 2,
                    "read_inbox_max_id": 50,
                    "is_muted": False,
                    "is_hidden": False,
                    "top_message_id": 60,
                    "last_activity_utc": "2026-12-14T11:00:00Z",
                    "updated_at": now_ts,
                },
                {
                    "topic_id": 2,
                    "title": "Dev",
                    "is_pinned": True,
                    "unread_count": 4,
                    "unread_mentions_count": 2,
                    "top_message_id": 80,
                    "last_activity_utc": "2026-12-14T12:00:00Z",
                    "updated_at": now_ts,
                },
            ],
            chat_id=-1009998887776,
        )
        # Cache hit within max_age_sec
        cached = store.get_cached_topics("personal", -1009998887776, max_age_sec=60.0)
        assert [t["topic_id"] for t in cached] == [2, 1]  # pinned topic first
        assert store.get_cached_topics("personal", -1009998887776, max_age_sec=0) == []

        # Partial reconcile (topics_complete=False) computes sums without touching chats.unread_count
        rec_partial = store.reconcile_forum_unread("personal", -1009998887776, topics_complete=False)
        assert rec_partial == {"unread_count": 7, "unread_mentions_count": 3, "topic_count": 2}
        assert store.get_chat_sync_meta("personal", -1009998887776)["unread_count"] == 99
        assert store.get_chat_sync_meta("personal", -1009998887776)["raw_dialog_unread_count"] is None

        # Complete reconcile saves original 99 in raw_dialog_unread_count and sets unread_count=7
        rec_full = store.reconcile_forum_unread("personal", -1009998887776, topics_complete=True)
        assert rec_full == {"unread_count": 7, "unread_mentions_count": 3, "topic_count": 2}
        fmeta = store.get_chat_sync_meta("personal", -1009998887776)
        assert fmeta is not None
        assert fmeta["unread_count"] == 7
        assert fmeta["raw_dialog_unread_count"] == 99

        # mark_topic_read with max_id >= top_message_id clears topic unread and reconciles parent forum!
        store.mark_topic_read("personal", -1009998887776, 1, 60)
        fmeta2 = store.get_chat_sync_meta("personal", -1009998887776)
        assert fmeta2 is not None
        assert fmeta2["unread_count"] == 4
        assert fmeta2["raw_dialog_unread_count"] == 99  # original raw count preserved!

        # mark_topic_read with max_id < top_message_id updates read_inbox_max_id without zeroing unread_count
        store.mark_topic_read("personal", -1009998887776, 2, 70)
        assert store.get_chat_sync_meta("personal", -1009998887776)["unread_count"] == 4

        # Stale topic cache returns [] when max_age_sec is exceeded
        store.upsert_topics(
            "personal",
            [{"topic_id": 1, "updated_at": old_ts}, {"topic_id": 2, "updated_at": old_ts}],
            chat_id=-1009998887776,
        )
        assert store.get_cached_topics("personal", -1009998887776, max_age_sec=60.0) == []
        assert len(store.get_cached_topics("personal", -1009998887776)) == 2

        # 7. find_message_chats maps non-channel messages and excludes channels
        found = store.find_message_chats("personal", [11, 77, 9999])
        assert found == {11: 100, 77: -555}
        assert store.find_message_chats("personal", []) == {}

        # 8. per_account_stats and stats()
        per_acc = store.per_account_stats()
        assert per_acc["personal"] == {
            "chats": 3,
            "forums": 1,
            "topics": 2,
            "messages": 7,
            "contacts": 0,
            "drafts": 1,
            "folders": 1,
            "history_complete_chats": 1,
        }
        assert per_acc["agency"] == {
            "chats": 0,
            "forums": 0,
            "topics": 0,
            "messages": 0,
            "contacts": 0,
            "drafts": 0,
            "folders": 1,
            "history_complete_chats": 0,
        }
        st = store.stats()
        assert st["folders"] == 2
        assert st["per_account"] == per_acc

    # Verify DB persisted state for normalized JSON fields & preserved metadata
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        c100 = dict(conn.execute("SELECT * FROM chats WHERE account='personal' AND chat_id=100").fetchone())
        assert c100["is_pinned"] == 1
        assert c100["unread_mark"] == 1
        assert c100["is_muted"] == 1
        assert c100["read_inbox_max_id"] == 17
        assert c100["read_outbox_max_id"] == 9
        assert c100["unread_mentions_count"] == 1
        assert c100["unread_reactions_count"] == 2

        c300 = dict(conn.execute("SELECT * FROM chats WHERE account='personal' AND chat_id=300").fetchone())
        assert c300["is_bot"] == 1

        m11 = dict(
            conn.execute(
                "SELECT * FROM messages WHERE account='personal' AND chat_id=100 AND msg_id=11"
            ).fetchone()
        )
        assert m11["links_json"] == "[]"
        assert m11["custom_emojis_json"] == "[]"
        assert m11["grouped_id"] == 777001
        assert json.loads(m11["forwarded_from_json"]) == {"from_name": "Bob"}
        assert json.loads(m11["action_json"]) == {"type": "pin"}
        assert m11["mentioned"] == 1
        assert m11["media_unread"] == 1

        d100 = dict(conn.execute("SELECT * FROM drafts WHERE account='personal' AND chat_id=100").fetchone())
        assert d100["text"] == "draft v2"
        assert d100["chat_title"] == "Alice B."
        assert d100["chat_username"] == "alice"
        assert d100["chat_type"] == "user"
    finally:
        conn.close()
