"""Transactional migration and external-content FTS for Telegram message metadata."""

from __future__ import annotations

import sqlite3

CHAT_FIELDS = (
    ("in_dialogs", "INTEGER NOT NULL DEFAULT 0"),
    ("is_saved_messages", "INTEGER NOT NULL DEFAULT 0"),
    ("is_monoforum", "INTEGER NOT NULL DEFAULT 0"),
    ("migrated_to", "INTEGER"),
    ("backfill_msg_id", "INTEGER"),
    ("backfill_before_id", "INTEGER"),
)

MESSAGE_FIELDS = (
    ("filename", "TEXT"),
    ("mime_type", "TEXT"),
    ("file_size", "INTEGER"),
    ("duration", "REAL"),
    ("media_json", "TEXT"),
    ("poll_json", "TEXT"),
    ("todo_json", "TEXT"),
    ("reactions_json", "TEXT"),
    ("recent_reactions_json", "TEXT"),
    ("reply_quote", "TEXT"),
    ("comments_count", "INTEGER"),
    ("discussion_chat_id", "INTEGER"),
    ("saved_peer_id", "INTEGER"),
    ("saved_tags_json", "TEXT"),
    ("anchors_json", "TEXT"),
    ("code_json", "TEXT"),
)

# Keep the original text/sender positions for existing snippet() and highlight() calls.
FTS_COLUMNS = (
    "text",
    "sender_name",
    "filename",
    "mime_type",
    "reply_quote",
    "poll_json",
    "todo_json",
    "reactions_json",
    "recent_reactions_json",
    "saved_tags_json",
    "action_json",
    "links_json",
)


def ensure_message_index(db: sqlite3.Connection) -> None:
    existing = tuple(row[1] for row in db.execute("PRAGMA table_info(messages_fts)"))
    rebuild = existing != FTS_COLUMNS
    if rebuild:
        for name in ("messages_ai", "messages_ad", "messages_au"):
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
        db.execute("DROP TABLE IF EXISTS messages_fts")
    columns = ", ".join(FTS_COLUMNS)
    # Include Unicode symbols and modifiers so emoji reactions are searchable.
    db.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        {columns}, content='messages', content_rowid='rowid',
        tokenize="unicode61 categories 'L* N* Co So Sk'"
    )""")
    new_values = ", ".join("new." + field for field in FTS_COLUMNS)
    old_values = ", ".join("old." + field for field in FTS_COLUMNS)
    insert = f"INSERT INTO messages_fts(rowid,{columns}) VALUES(new.rowid,{new_values});"
    delete = (
        f"INSERT INTO messages_fts(messages_fts,rowid,{columns}) VALUES('delete',old.rowid,{old_values});"
    )
    changed = " OR ".join(f"old.{name} IS NOT new.{name}" for name in FTS_COLUMNS)
    for name, event, sql in (
        ("ai", "INSERT ON messages", insert),
        ("ad", "DELETE ON messages", delete),
        ("au", f"UPDATE OF {columns} ON messages WHEN {changed}", delete + insert),
    ):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS messages_{name} AFTER {event} BEGIN {sql} END")
    if rebuild:
        db.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")


# Recompute once per affected chat per batch, in the same transaction as the change.
COVERAGE_SQL = """
    UPDATE chats AS c SET
        (synced_messages_count, oldest_synced_msg_id, oldest_synced_date_utc) = (
            SELECT COUNT(*), MIN(msg_id), MIN(NULLIF(date_utc,''))
            FROM messages m
            WHERE m.account=c.account AND m.chat_id=c.chat_id AND m.is_deleted=0
        )
"""


def repair_legacy_rows(db: sqlite3.Connection) -> None:
    db.execute("UPDATE chats SET is_bot=1 WHERE chat_type='bot'")
    # There is no reliable way to recover past dialog membership or coverage from
    # a partial v1.2 database. The next complete Telegram scan supplies both.
    db.execute(COVERAGE_SQL + ", history_complete=0, last_backfill_at=NULL")
    db.execute("""UPDATE chats AS c SET is_saved_messages=1 WHERE EXISTS (
        SELECT 1 FROM accounts a WHERE a.account=c.account AND a.user_id=c.chat_id)""")
    db.execute("""UPDATE messages AS m SET topic_id=(
        SELECT CASE WHEN c.is_forum THEN COALESCE(m.topic_id,1) END FROM chats c
        WHERE c.account=m.account AND c.chat_id=m.chat_id
    ) WHERE EXISTS (SELECT 1 FROM chats c WHERE c.account=m.account AND c.chat_id=m.chat_id)""")
    db.execute("UPDATE messages SET media_unread=0 WHERE media_type IS NULL")
    db.execute("DELETE FROM transcripts WHERE text IS NULL OR trim(text, char(9,10,11,12,13,32))=''")


def _message_upsert_sql() -> str:
    """Only these static identifiers are interpolated. All values use bound parameters."""
    key = ("account", "chat_id", "msg_id")
    columns = (
        "topic_id",
        "sender_id",
        "sender_name",
        "sender_username",
        "out",
        "date_utc",
        "edit_date_utc",
        "text",
        "reply_to_id",
        "media_type",
        "links_json",
        "custom_emojis_json",
        "views",
        "forwards",
        "is_pinned",
        "is_deleted",
        "grouped_id",
        "forwarded_from_json",
        "action_json",
        "mentioned",
        "media_unread",
        *(name for name, _ in MESSAGE_FIELDS),
    )
    values = {name: ":" + name for name in (*key, *columns)}
    for flag in ("is_pinned", "mentioned", "media_unread", "out", "is_deleted"):
        values[flag] = f"COALESCE(:{flag},0)"
    for name in ("links_json", "custom_emojis_json"):
        values[name] = f"COALESCE(:{name},'[]')"
    values["topic_id"] = """CASE (SELECT is_forum FROM chats WHERE account=:account AND chat_id=:chat_id)
        WHEN 1 THEN COALESCE(:topic_id,1) WHEN 0 THEN NULL ELSE :topic_id END"""
    # Partial writes preserve absent metadata. A full snapshot can replace media and clear old tags/edits.
    updates = {name: f"COALESCE(:{name},messages.{name})" for name in columns}
    updates["topic_id"] = """CASE
        WHEN :topic_id IS NULL AND NOT :snapshot AND messages.topic_id IS NOT NULL
            AND COALESCE((SELECT is_forum FROM chats WHERE account=:account AND chat_id=:chat_id),1)
            THEN messages.topic_id
        ELSE excluded.topic_id END"""
    updates["sender_name"] = "COALESCE(NULLIF(:sender_name,''),messages.sender_name)"
    updates["is_deleted"] = "MAX(messages.is_deleted,excluded.is_deleted)"
    for name in ("edit_date_utc", "media_type", "reply_to_id", *(key for key, _ in MESSAGE_FIELDS)):
        if name not in ("reactions_json", "recent_reactions_json"):
            updates[name] = f"CASE WHEN :snapshot THEN :{name} ELSE {updates[name]} END"
    return f"""INSERT INTO messages ({", ".join(values)}) VALUES ({", ".join(values.values())})
        ON CONFLICT(account,chat_id,msg_id) DO UPDATE SET
        {", ".join(f"{key}={value}" for key, value in updates.items())}"""


UPSERT_MESSAGE_SQL = _message_upsert_sql()
