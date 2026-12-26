import json
import sqlite3
from datetime import UTC, datetime, timedelta

from telethon.tl import types as t

from gramgrep.mirror import MirrorStore
from gramgrep.tools.serializers import message_to_mirror_row, serialize_message

NOW = datetime.now(UTC)


def rows(path, sql, args=()):
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, args).fetchall()]


def hits(path, term):
    return [
        r["msg_id"]
        for r in rows(
            path,
            "SELECT m.msg_id FROM messages_fts f JOIN messages m ON m.rowid=f.rowid WHERE messages_fts MATCH ? ORDER BY m.msg_id",
            (term,),
        )
    ]


def test_real_telegram_metadata_is_searchable_and_updates_in_place(tmp_path):
    path = tmp_path / "test.sqlite3"
    media = [
        t.MessageMediaDocument(
            document=t.Document(
                7,
                0,
                b"",
                NOW,
                "application/octet-stream",
                450,
                1,
                [t.DocumentAttributeFilename("Бюджет.xlsx")],
            )
        ),
        t.MessageMediaPoll(
            t.Poll(
                6,
                t.TextWithEntities("Согласование", []),
                [t.PollAnswer(t.TextWithEntities("удобно", []), b"1")],
                hash=1,
            ),
            t.PollResults(results=[t.PollAnswerVoters(b"1", voters=1, chosen=True)]),
        ),
        t.MessageMediaToDo(
            t.TodoList(t.TextWithEntities("Tasks", []), [t.TodoItem(4, t.TextWithEntities("Delivery", []))])
        ),
        t.MessageMediaDocument(
            document=t.Document(
                9,
                0,
                b"",
                NOW,
                "video/mp4",
                12345,
                1,
                [t.DocumentAttributeVideo(15.5, 120, 240, round_message=True)],
            )
        ),
    ]
    msgs = [t.Message(i + 1, t.PeerUser(10), NOW, media=val) for i, val in enumerate(media)]
    msgs[0].reply_to = t.MessageReplyHeader(quote_text="deadline", reply_to_msg_id=5)
    msgs[0].reactions = t.MessageReactions([t.ReactionCount(t.ReactionEmoji("🔥"), 2)])
    msgs.append(t.MessageService(5, t.PeerUser(10), NOW, action=t.MessageActionSetMessagesTTL(3600)))

    def serialize(m):
        return message_to_mirror_row("a", serialize_message(m, include_reactions=True))

    with MirrorStore(path) as store:
        store.upsert_chats("a", [{"chat_id": 10, "chat_type": "user"}])
        store.upsert_messages("a", [serialize(m) for m in msgs])
        recs = rows(path, "SELECT rowid, * FROM messages ORDER BY msg_id")
        assert recs[0]["filename"] == "Бюджет.xlsx" and recs[0]["file_size"] == 450
        assert recs[0]["mime_type"] == "application/octet-stream"
        assert json.loads(recs[1]["poll_json"])["answers"][0]["chosen"]
        assert json.loads(recs[2]["todo_json"])["items"][0]["text"] == "Delivery"
        assert recs[3]["duration"] == 15.5
        assert json.loads(recs[4]["action_json"])["period"] == 3600
        for term, expected in [
            ("filename:бюджет", 1),
            ("reply_quote:deadline", 1),
            ('reactions_json:"🔥"', 1),
            ("согласование", 2),
            ("удобно", 2),
            ("todo_json:delivery", 3),
            ("action_json:3600", 5),
        ]:
            assert hits(path, term) == [expected]
        store.update_reactions("a", 10, 1, [{"emoji": "👍", "count": 1}], [])
        assert hits(path, '"🔥"') == [] and hits(path, '"👍"') == [1]
        msgs[0].media = None
        msgs[0].reactions = None
        msgs[0].reply_to = None
        store.upsert_messages("a", [serialize(msgs[0]), {"chat_id": 10, "msg_id": 5, "text": "partial"}])
        assert hits(path, '"👍" OR бюджет OR deadline') == []
        assert hits(path, "3600") == [5]
        assert rows(path, "SELECT rowid FROM messages WHERE msg_id=1")[0]["rowid"] == recs[0]["rowid"]
        assert store.get_chat_sync_meta("a", 10)["synced_messages_count"] == 5
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO messages_fts(messages_fts,rank) VALUES('integrity-check',1)")


def test_dialog_membership_is_account_scoped_and_topic_ids_are_normalized(tmp_path):
    path = tmp_path / "test.sqlite3"
    with MirrorStore(path) as store:
        store.upsert_chats(
            "a",
            [
                {"chat_id": 11, "is_bot": False, "chat_type": "bot", "is_saved_messages": True},
                {"chat_id": 12, "is_forum": True},
            ],
            complete_dialogs=True,
        )
        store.upsert_chats("b", [{"chat_id": 11}], complete_dialogs=True)
        store.upsert_chats("a", [{"chat_id": 13}, {"chat_id": 11, "title": "new"}])
        store.upsert_messages(
            "a", [{"chat_id": 11, "msg_id": 1, "topic_id": 7}, {"chat_id": 12, "msg_id": 2}]
        )
        assert rows(
            path, "SELECT in_dialogs,is_bot,is_saved_messages FROM chats WHERE account='a' AND chat_id=11"
        ) == [{"in_dialogs": 1, "is_bot": 1, "is_saved_messages": 1}]
        assert [r["topic_id"] for r in rows(path, "SELECT topic_id FROM messages ORDER BY msg_id")] == [
            None,
            1,
        ]
        store.upsert_chats("a", [{"chat_id": 12}], complete_dialogs=True)
        assert [
            r["in_dialogs"] for r in rows(path, "SELECT in_dialogs FROM chats ORDER BY account,chat_id")
        ] == [0, 1, 0, 1]
        store.upsert_chats("a", [], complete_dialogs=True)
        assert rows(path, "SELECT account FROM chats WHERE in_dialogs=1") == [{"account": "b"}]


def test_counts_after_pruning_and_empty_transcript_cache(tmp_path):
    path = tmp_path / "test.sqlite3"
    with MirrorStore(path) as store:
        store.upsert_chats("a", [{"chat_id": 1}, {"chat_id": 2}])
        old = (NOW - timedelta(days=100)).isoformat()
        store.upsert_messages(
            "a",
            [
                {"chat_id": 1, "msg_id": 1, "date_utc": old},
                {"chat_id": 1, "msg_id": 2, "date_utc": NOW.isoformat()},
                {"chat_id": 2, "msg_id": 1, "date_utc": NOW.isoformat()},
            ],
        )
        for cid in (1, 2):
            store.update_chat_coverage("a", cid, history_complete=True)
        store.save_transcript("a", 1, 1, "model", "old transcript")
        store.save_transcript("a", 1, 1, "model", " \t\n")
        assert store.get_transcript("a", 1, 1)["text"] == "old transcript"
        assert store.prune_old() == 1
        assert store.get_transcript("a", 1, 1) is None
        meta = store.get_chat_sync_meta("a", 1)
        assert not meta["history_complete"] and meta["synced_messages_count"] == 1
        assert meta["oldest_synced_msg_id"] == 2
        assert store.get_chat_sync_meta("a", 2)["history_complete"]
        store.mark_deleted("a", 1, [2])
        meta = store.get_chat_sync_meta("a", 1)
        assert meta["synced_messages_count"] == 0 and meta["oldest_synced_date_utc"] is None


def test_reopen_old_fts_migration_is_idempotent(tmp_path):
    path = tmp_path / "test.sqlite3"
    with MirrorStore(path) as store:
        store.upsert_chats("a", [{"chat_id": 10, "chat_type": "bot"}])
        store.upsert_messages("a", [{"chat_id": 10, "msg_id": 3, "text": "preserved"}])
    with sqlite3.connect(path) as db:
        db.executescript("""
        DROP TRIGGER messages_ai;
        DROP TRIGGER messages_ad;
        DROP TRIGGER messages_au;
        DROP TABLE messages_fts;
        CREATE VIRTUAL TABLE messages_fts USING fts5(text,sender_name,content='messages',content_rowid='rowid');
        UPDATE chats SET history_complete=1, synced_messages_count=0, is_bot=0;
        UPDATE messages SET topic_id=777,media_unread=1;
        INSERT INTO transcripts(account,chat_id,msg_id,text) VALUES ('a',10,3,'');
        PRAGMA user_version=0;
        """)
    for expected in [False, True]:
        with MirrorStore(path) as store:
            assert hits(path, "preserved") == [3]
            assert store.get_transcript("a", 10, 3) is None and store.stats()["transcripts"] == 0
            meta = store.get_chat_sync_meta("a", 10)
            assert meta["synced_messages_count"] == 1 and meta["history_complete"] is expected
            assert rows(path, "SELECT topic_id,media_unread FROM messages") == [
                {"topic_id": None, "media_unread": 0}
            ]
            assert rows(path, "SELECT is_bot FROM chats") == [{"is_bot": 1}]
            store.update_chat_coverage("a", 10, history_complete=True)


def test_sparse_updates_keep_topic_links_and_service_fields(tmp_path):
    path = tmp_path / "db"
    with MirrorStore(path) as db:
        db.upsert_chats("a", [{"chat_id": 20, "is_forum": True}])
        db.upsert_messages(
            "a",
            [
                {
                    "chat_id": 20,
                    "id": 18,
                    "topic_id": 5,
                    "links": ["https://example.test/"],
                    "action": {"type": "test"},
                    "custom_emojis": [{"alt": "🙂"}],
                }
            ],
        )
        db.upsert_messages("a", [{"chat_id": 20, "id": 18, "is_pinned": True}])
        row = rows(path, "SELECT * FROM messages")[0]
        assert row["topic_id"] == 5 and row["is_pinned"] == 1
        assert json.loads(row["links_json"]) == ["https://example.test/"]
        assert json.loads(row["custom_emojis_json"]) == [{"alt": "🙂"}]
        assert json.loads(row["action_json"]) == {"type": "test"}


def test_incomplete_forum_counts_are_not_reused_for_live_reads(tmp_path):
    with MirrorStore(tmp_path / "topics.db") as db:
        cid = -1000000011111
        db.upsert_chats("main", [{"chat_id": cid, "is_forum": True, "last_msg_id": 51, "unread_count": 4}])

        def snapshot():
            db.upsert_topics(
                "main",
                [{"topic_id": 7, "top_message_id": 51, "read_inbox_max_id": 40, "unread_count": 4}],
                chat_id=cid,
                complete=True,
            )

        def fresh():
            return db.get_cached_topics("main", cid, max_age_sec=180, require_complete=True)

        snapshot()
        assert fresh()
        db.mark_topic_read("main", cid, 7, 48)
        assert not fresh()
        snapshot()
        db.mark_chat_read("main", cid, 48)
        assert not fresh()
        snapshot()
        db.mark_messages_deleted("main", cid, [51])
        assert not fresh()
        snapshot()
        db.set_sync_state(f"topics:main:{cid}", "1", updated_at=(NOW - timedelta(days=1)).isoformat())
        assert not fresh()
