"""Local SQLite + FTS5 mirror store for Telegram metadata, messages, drafts, aliases, and transcripts."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from gramgrep.mirror_index import (
    CHAT_FIELDS,
    COVERAGE_SQL,
    MESSAGE_FIELDS,
    UPSERT_MESSAGE_SQL,
    ensure_message_index,
    repair_legacy_rows,
)
from gramgrep.security import sanitize_name, sanitize_text
from gramgrep.speech import parse_segments_json, serialize_segments
from gramgrep.storage import open_state_db

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    account TEXT PRIMARY KEY,
    user_id INTEGER,
    username TEXT,
    name TEXT,
    is_premium INTEGER DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS chats (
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
    is_bot INTEGER DEFAULT 0,
    is_pinned INTEGER DEFAULT 0,
    unread_mark INTEGER DEFAULT 0,
    unread_mentions_count INTEGER DEFAULT 0,
    unread_reactions_count INTEGER DEFAULT 0,
    read_inbox_max_id INTEGER,
    read_outbox_max_id INTEGER,
    raw_dialog_unread_count INTEGER,
    view_forum_as_messages INTEGER DEFAULT 0,
    synced_messages_count INTEGER DEFAULT 0,
    oldest_synced_msg_id INTEGER,
    oldest_synced_date_utc TEXT,
    history_complete INTEGER DEFAULT 0,
    last_backfill_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (account, chat_id)
);

CREATE TABLE IF NOT EXISTS topics (
    account TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    topic_id INTEGER NOT NULL,
    title TEXT,
    is_closed INTEGER DEFAULT 0,
    is_pinned INTEGER DEFAULT 0,
    unread_count INTEGER DEFAULT 0,
    unread_mentions_count INTEGER DEFAULT 0,
    unread_reactions_count INTEGER DEFAULT 0,
    read_inbox_max_id INTEGER,
    is_muted INTEGER DEFAULT 0,
    is_hidden INTEGER DEFAULT 0,
    top_message_id INTEGER,
    last_activity_utc TEXT,
    updated_at TEXT,
    PRIMARY KEY (account, chat_id, topic_id)
);

CREATE TABLE IF NOT EXISTS messages (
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
    links_json TEXT DEFAULT '[]',
    custom_emojis_json TEXT DEFAULT '[]',
    views INTEGER,
    forwards INTEGER,
    is_pinned INTEGER DEFAULT 0,
    is_deleted INTEGER DEFAULT 0,
    grouped_id INTEGER,
    forwarded_from_json TEXT,
    action_json TEXT,
    mentioned INTEGER DEFAULT 0,
    media_unread INTEGER DEFAULT 0,
    PRIMARY KEY (account, chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS contacts (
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

CREATE TABLE IF NOT EXISTS drafts (
    account TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    topic_id INTEGER DEFAULT 0,
    text TEXT,
    reply_to_id INTEGER,
    date_utc TEXT,
    chat_title TEXT,
    chat_username TEXT,
    chat_type TEXT,
    updated_at TEXT,
    PRIMARY KEY (account, chat_id, topic_id)
);

CREATE TABLE IF NOT EXISTS folders (
    account TEXT NOT NULL,
    folder_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    is_chatlist INTEGER NOT NULL DEFAULT 0,
    filter_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account, folder_id)
);

CREATE TABLE IF NOT EXISTS transcripts (
    account TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    model TEXT,
    text TEXT,
    created_at TEXT,
    segments_json TEXT,
    source_id TEXT,
    origin TEXT NOT NULL DEFAULT 'external',
    telegram_text TEXT,
    PRIMARY KEY (account, chat_id, msg_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
    text,
    content='transcripts',
    content_rowid='rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS transcripts_ai AFTER INSERT ON transcripts BEGIN
    INSERT INTO transcripts_fts(rowid, text)
    VALUES (new.rowid, COALESCE(new.text, ''));
END;

CREATE TRIGGER IF NOT EXISTS transcripts_ad AFTER DELETE ON transcripts BEGIN
    INSERT INTO transcripts_fts(transcripts_fts, rowid, text)
    VALUES ('delete', old.rowid, COALESCE(old.text, ''));
END;

CREATE TRIGGER IF NOT EXISTS transcripts_au AFTER UPDATE ON transcripts BEGIN
    INSERT INTO transcripts_fts(transcripts_fts, rowid, text)
    VALUES ('delete', old.rowid, COALESCE(old.text, ''));
    INSERT INTO transcripts_fts(rowid, text)
    VALUES (new.rowid, COALESCE(new.text, ''));
END;

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_date
    ON messages(account, chat_id, date_utc DESC);
CREATE INDEX IF NOT EXISTS idx_messages_date
    ON messages(date_utc DESC);
CREATE INDEX IF NOT EXISTS idx_chats_last
    ON chats(account, last_msg_at DESC);
"""


_MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "chats": (
        *CHAT_FIELDS,
        ("is_bot", "INTEGER DEFAULT 0"),
        ("is_pinned", "INTEGER DEFAULT 0"),
        ("unread_mark", "INTEGER DEFAULT 0"),
        ("unread_mentions_count", "INTEGER DEFAULT 0"),
        ("unread_reactions_count", "INTEGER DEFAULT 0"),
        ("read_inbox_max_id", "INTEGER"),
        ("read_outbox_max_id", "INTEGER"),
        ("raw_dialog_unread_count", "INTEGER"),
        ("view_forum_as_messages", "INTEGER DEFAULT 0"),
        ("synced_messages_count", "INTEGER DEFAULT 0"),
        ("oldest_synced_msg_id", "INTEGER"),
        ("oldest_synced_date_utc", "TEXT"),
        ("history_complete", "INTEGER DEFAULT 0"),
        ("last_backfill_at", "TEXT"),
    ),
    "topics": (
        ("unread_mentions_count", "INTEGER DEFAULT 0"),
        ("unread_reactions_count", "INTEGER DEFAULT 0"),
        ("read_inbox_max_id", "INTEGER"),
        ("is_muted", "INTEGER DEFAULT 0"),
        ("is_hidden", "INTEGER DEFAULT 0"),
        ("top_message_id", "INTEGER"),
        ("last_activity_utc", "TEXT"),
    ),
    "messages": (
        *MESSAGE_FIELDS,
        ("grouped_id", "INTEGER"),
        ("forwarded_from_json", "TEXT"),
        ("action_json", "TEXT"),
        ("mentioned", "INTEGER DEFAULT 0"),
        ("media_unread", "INTEGER DEFAULT 0"),
    ),
    "drafts": (
        ("chat_title", "TEXT"),
        ("chat_username", "TEXT"),
        ("chat_type", "TEXT"),
    ),
    "transcripts": (
        ("segments_json", "TEXT"),
        ("source_id", "TEXT"),
        ("origin", "TEXT NOT NULL DEFAULT 'external'"),
        ("telegram_text", "TEXT"),
    ),
}


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


def _clean_username(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = sanitize_name(value).lstrip("@").strip()
    return cleaned or None


def _clean_opt_name(value: str | None) -> str | None:
    if value is None:
        return None
    return sanitize_name(value)


def _clean_opt_text(value: str | None) -> str | None:
    if value is None:
        return None
    return sanitize_text(value)


def _to_json_field(item: Mapping[str, Any], json_key: str, raw_key: str) -> str | None:
    raw_json = item.get(json_key)
    if raw_json is not None:
        if isinstance(raw_json, str):
            return sanitize_text(raw_json)
        return json.dumps(raw_json, ensure_ascii=False, separators=(",", ":"))
    raw_val = item.get(raw_key)
    if raw_val is None:
        return None
    if isinstance(raw_val, str):
        return sanitize_text(raw_val)
    return json.dumps(
        list(raw_val) if isinstance(raw_val, (set, tuple)) else raw_val,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _to_json_list_field(item: Mapping[str, Any], json_key: str, raw_key: str) -> str | None:
    if raw_key not in item and json_key not in item:
        return None
    raw = _to_json_field(item, json_key, raw_key)
    return raw if raw and raw.strip().lower() not in {"", "null"} else "[]"


def _to_json_obj_field(item: Mapping[str, Any], json_key: str, raw_key: str) -> str:
    raw = _to_json_field(item, json_key, raw_key)
    if raw is None:
        return "{}"
    stripped = raw.strip()
    if not stripped or stripped.lower() == "null":
        return "{}"
    return raw


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    return int(value)


def _opt_int_bool(value: Any) -> int | None:
    if value is None:
        return None
    return 1 if bool(value) else 0


class MirrorStore:
    """Thread-safe SQLite + FTS5 local mirror of Telegram state."""

    def __init__(self, db_path: Path | str, retention_days: int = 90) -> None:
        self._db_path = Path(db_path)
        self._retention_days = max(1, int(retention_days))
        self._lock = threading.RLock()
        self._closed = False

        self._conn = open_state_db(self._db_path, "mirror")
        try:
            self._conn.create_function("casefold", 1, lambda s: s.casefold() if s else s, deterministic=True)
            self._configure_and_init()
        except BaseException:
            self._conn.close()
            raise

    def _configure_and_init(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA temp_store = MEMORY")
            self._conn.execute("PRAGMA cache_size = -8000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            had_transcripts_fts = (
                self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcripts_fts'"
                ).fetchone()
                is not None
            )
            self._conn.executescript(_SCHEMA_SQL)
            self._migrate_schema(rebuild_transcripts_fts=not had_transcripts_fts)
            self._conn.commit()

    def _migrate_schema(self, *, rebuild_transcripts_fts: bool = False) -> None:
        """Idempotently add any missing columns/FTS indexes on existing SQLite mirror databases."""
        with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                upgrade = self._conn.execute("PRAGMA user_version").fetchone()[0] < 2
                if rebuild_transcripts_fts:
                    # The update trigger needs the original rows indexed before any data migration.
                    self._conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('rebuild')")
                for table, columns in _MIGRATION_COLUMNS.items():
                    existing = {
                        row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    for col_name, col_def in columns:
                        if col_name not in existing:
                            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
                    if table == "transcripts" and "origin" not in existing:
                        # The first Premium build marked native text with the model name alone.
                        self._conn.execute(
                            "UPDATE transcripts SET origin='telegram' WHERE model='telegram' AND segments_json IS NULL"
                        )
                ensure_message_index(self._conn)
                if upgrade:
                    repair_legacy_rows(self._conn)
                    self._conn.execute("PRAGMA user_version=2")

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def retention_days(self) -> int:
        return self._retention_days

    def __enter__(self) -> MirrorStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def upsert_account(
        self,
        account: str,
        user_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        is_premium: bool | int = False,
        updated_at: str | None = None,
    ) -> None:
        now = updated_at or _utc_now()
        clean_account = sanitize_name(account)
        clean_username = _clean_username(username)
        clean_name = sanitize_name(name)
        premium_int = 1 if bool(is_premium) else 0
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO accounts (account, user_id, username, name, is_premium, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account) DO UPDATE SET
                        user_id = COALESCE(excluded.user_id, accounts.user_id),
                        username = COALESCE(excluded.username, accounts.username),
                        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE accounts.name END,
                        is_premium = excluded.is_premium,
                        updated_at = excluded.updated_at
                    """,
                    (clean_account, user_id, clean_username, clean_name, premium_int, now),
                )

    def upsert_chats(
        self, account: str, chats: Iterable[Mapping[str, Any]], *, complete_dialogs: bool = False
    ) -> int:
        clean_account = sanitize_name(account)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for item in chats:
            chat_id = item.get("chat_id")
            if chat_id is None:
                chat_id = item.get("id")
            if chat_id is None:
                continue
            chat_type = sanitize_name(item.get("chat_type")) or None
            is_bot_val = _opt_int_bool(item.get("is_bot"))
            if chat_type == "bot":
                is_bot_val = 1
            rows.append(
                (
                    clean_account,
                    int(chat_id),
                    chat_type,
                    sanitize_name(item.get("title")),
                    _clean_username(item.get("username")),
                    _opt_int_bool(item.get("is_forum")),
                    _opt_int_bool(item.get("is_archived")),
                    _opt_int_bool(item.get("is_muted")),
                    _opt_int(item.get("unread_count")),
                    _opt_int(item.get("last_msg_id")),
                    item.get("last_msg_at"),
                    _opt_int_bool(item.get("last_msg_out")),
                    _clean_opt_text(item.get("about")),
                    _to_json_field(item, "folder_ids_json", "folder_ids"),
                    is_bot_val,
                    _opt_int_bool(item.get("is_pinned")),
                    _opt_int_bool(item.get("unread_mark")),
                    _opt_int(item.get("unread_mentions_count")),
                    _opt_int(item.get("unread_reactions_count")),
                    _opt_int(item.get("read_inbox_max_id")),
                    _opt_int(item.get("read_outbox_max_id")),
                    _opt_int(item.get("raw_dialog_unread_count")),
                    _opt_int_bool(item.get("view_forum_as_messages")),
                    _opt_int(item.get("synced_messages_count")),
                    _opt_int(item.get("oldest_synced_msg_id")),
                    item.get("oldest_synced_date_utc"),
                    _opt_int_bool(item.get("history_complete")),
                    item.get("last_backfill_at"),
                    _opt_int_bool(item.get("in_dialogs", True if complete_dialogs else None)),
                    _opt_int_bool(item.get("is_saved_messages")),
                    _opt_int_bool(item.get("is_monoforum")),
                    _opt_int(item.get("migrated_to")),
                    item.get("updated_at") or now,
                )
            )
        if not rows and not complete_dialogs:
            return 0
        with self._lock:
            with self._conn:
                if complete_dialogs:
                    self._conn.execute(
                        "UPDATE chats SET in_dialogs=0 WHERE account=? AND in_dialogs=1", (clean_account,)
                    )
                self._conn.executemany(
                    """
                    INSERT INTO chats (
                        account, chat_id, chat_type, title, username,
                        is_forum, is_archived, is_muted, unread_count,
                        last_msg_id, last_msg_at, last_msg_out,
                        about, folder_ids_json,
                        is_bot, is_pinned, unread_mark,
                        unread_mentions_count, unread_reactions_count,
                        read_inbox_max_id, read_outbox_max_id,
                        raw_dialog_unread_count, view_forum_as_messages,
                        synced_messages_count, oldest_synced_msg_id,
                        oldest_synced_date_utc, history_complete, last_backfill_at,
                        in_dialogs,is_saved_messages,is_monoforum,migrated_to,updated_at
                    )
                    SELECT
                        v.account,
                        v.chat_id,
                        v.chat_type,
                        v.title,
                        v.username,
                        COALESCE(v.is_forum, e.is_forum, 0),
                        COALESCE(v.is_archived, e.is_archived, 0),
                        COALESCE(v.is_muted, e.is_muted, 0),
                        COALESCE(v.unread_count, e.unread_count, 0),
                        COALESCE(v.last_msg_id, e.last_msg_id),
                        COALESCE(v.last_msg_at, e.last_msg_at),
                        COALESCE(v.last_msg_out, e.last_msg_out),
                        COALESCE(v.about, e.about),
                        COALESCE(v.folder_ids_json, e.folder_ids_json, '[]'),
                        COALESCE(v.is_bot, e.is_bot, 0),
                        COALESCE(v.is_pinned, e.is_pinned, 0),
                        COALESCE(v.unread_mark, e.unread_mark, 0),
                        COALESCE(v.unread_mentions_count, e.unread_mentions_count, 0),
                        COALESCE(v.unread_reactions_count, e.unread_reactions_count, 0),
                        COALESCE(v.read_inbox_max_id, e.read_inbox_max_id),
                        COALESCE(v.read_outbox_max_id, e.read_outbox_max_id),
                        COALESCE(v.raw_dialog_unread_count, e.raw_dialog_unread_count),
                        COALESCE(v.view_forum_as_messages, e.view_forum_as_messages, 0),
                        COALESCE(v.synced_messages_count, e.synced_messages_count,
                            (SELECT COUNT(*) FROM messages WHERE account=v.account AND chat_id=v.chat_id AND is_deleted=0)),
                        COALESCE(v.oldest_synced_msg_id, e.oldest_synced_msg_id,
                            (SELECT MIN(msg_id) FROM messages WHERE account=v.account AND chat_id=v.chat_id AND is_deleted=0)),
                        COALESCE(v.oldest_synced_date_utc, e.oldest_synced_date_utc,
                            (SELECT MIN(NULLIF(date_utc,'')) FROM messages WHERE account=v.account AND chat_id=v.chat_id AND is_deleted=0)),
                        CASE WHEN v.last_msg_id > e.backfill_msg_id THEN 0
                            ELSE COALESCE(v.history_complete, e.history_complete, 0) END,
                        COALESCE(v.last_backfill_at, e.last_backfill_at),
                        COALESCE(v.in_dialogs,e.in_dialogs,0),
                        COALESCE(v.is_saved_messages,e.is_saved_messages,0),
                        COALESCE(v.is_monoforum,e.is_monoforum,0),
                        COALESCE(v.migrated_to,e.migrated_to),
                        v.updated_at
                    FROM (
                        SELECT
                            ? AS account, ? AS chat_id, ? AS chat_type, ? AS title, ? AS username,
                            ? AS is_forum, ? AS is_archived, ? AS is_muted, ? AS unread_count,
                            ? AS last_msg_id, ? AS last_msg_at, ? AS last_msg_out,
                            ? AS about, ? AS folder_ids_json,
                            ? AS is_bot, ? AS is_pinned, ? AS unread_mark,
                            ? AS unread_mentions_count, ? AS unread_reactions_count,
                            ? AS read_inbox_max_id, ? AS read_outbox_max_id,
                            ? AS raw_dialog_unread_count, ? AS view_forum_as_messages,
                            ? AS synced_messages_count, ? AS oldest_synced_msg_id,
                            ? AS oldest_synced_date_utc, ? AS history_complete, ? AS last_backfill_at,
                            ? AS in_dialogs, ? AS is_saved_messages, ? AS is_monoforum, ? AS migrated_to, ? AS updated_at
                    ) AS v
                    LEFT JOIN chats AS e
                        ON e.account = v.account AND e.chat_id = v.chat_id
                    WHERE true
                    ON CONFLICT(account, chat_id) DO UPDATE SET
                        chat_type = COALESCE(excluded.chat_type, chats.chat_type),
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE chats.title END,
                        username = excluded.username,
                        is_forum = COALESCE(excluded.is_forum, chats.is_forum),
                        is_archived = COALESCE(excluded.is_archived, chats.is_archived),
                        is_muted = COALESCE(excluded.is_muted, chats.is_muted),
                        unread_count = COALESCE(excluded.unread_count, chats.unread_count),
                        last_msg_id = COALESCE(excluded.last_msg_id, chats.last_msg_id),
                        last_msg_at = COALESCE(excluded.last_msg_at, chats.last_msg_at),
                        last_msg_out = COALESCE(excluded.last_msg_out, chats.last_msg_out),
                        about = COALESCE(excluded.about, chats.about),
                        folder_ids_json = COALESCE(excluded.folder_ids_json, chats.folder_ids_json),
                        is_bot = COALESCE(excluded.is_bot, chats.is_bot),
                        is_pinned = COALESCE(excluded.is_pinned, chats.is_pinned),
                        unread_mark = COALESCE(excluded.unread_mark, chats.unread_mark),
                        unread_mentions_count = COALESCE(excluded.unread_mentions_count, chats.unread_mentions_count),
                        unread_reactions_count = COALESCE(excluded.unread_reactions_count, chats.unread_reactions_count),
                        read_inbox_max_id = COALESCE(excluded.read_inbox_max_id, chats.read_inbox_max_id),
                        read_outbox_max_id = COALESCE(excluded.read_outbox_max_id, chats.read_outbox_max_id),
                        raw_dialog_unread_count = COALESCE(excluded.raw_dialog_unread_count, chats.raw_dialog_unread_count),
                        view_forum_as_messages = COALESCE(excluded.view_forum_as_messages, chats.view_forum_as_messages),
                        synced_messages_count = COALESCE(excluded.synced_messages_count, chats.synced_messages_count),
                        oldest_synced_msg_id = COALESCE(excluded.oldest_synced_msg_id, chats.oldest_synced_msg_id),
                        oldest_synced_date_utc = COALESCE(excluded.oldest_synced_date_utc, chats.oldest_synced_date_utc),
                        history_complete = COALESCE(excluded.history_complete, chats.history_complete),
                        last_backfill_at = COALESCE(excluded.last_backfill_at, chats.last_backfill_at),
                        in_dialogs=excluded.in_dialogs,
                        is_saved_messages=excluded.is_saved_messages,
                        is_monoforum=excluded.is_monoforum,
                        migrated_to=excluded.migrated_to,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
        return len(rows)

    def resolve_chat_username(self, account: str, username: str) -> int | None:
        """Resolve a chat username (case-insensitive) to a mirrored chat_id for an account."""
        clean_account = sanitize_name(account)
        clean_username = _clean_username(username)
        if not clean_username:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT chat_id
                FROM chats
                WHERE account = ? AND username IS NOT NULL AND LOWER(username) = LOWER(?)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_account, clean_username),
            ).fetchone()
            return int(row["chat_id"]) if row is not None else None

    def touch_chat_last_message(
        self,
        account: str,
        chat_id: int,
        msg_id: int,
        date_utc: str,
        out: bool | int,
        *,
        chat_type: str | None = None,
        title: str | None = None,
        username: str | None = None,
        is_forum: bool | None = None,
        topic_id: int | None = None,
        mentioned: bool = False,
    ) -> None:
        """Advance a chat's last_msg_* fields on live incoming/outgoing messages without clobbering metadata."""
        clean_account = sanitize_name(account)
        now = _utc_now()
        out_int = 1 if bool(out) else 0
        mid = int(msg_id)
        clean_title = sanitize_name(title)
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE chats
                    SET last_msg_id = CASE
                            WHEN last_msg_id IS NULL OR ? >= last_msg_id THEN ?
                            ELSE last_msg_id
                        END,
                        last_msg_at = CASE
                            WHEN last_msg_id IS NULL OR ? >= last_msg_id THEN ?
                            ELSE last_msg_at
                        END,
                        last_msg_out = CASE
                            WHEN last_msg_id IS NULL OR ? >= last_msg_id THEN ?
                            ELSE last_msg_out
                        END,
                        unread_count = CASE
                            WHEN ? = 0 AND (last_msg_id IS NULL OR ? > last_msg_id)
                                THEN COALESCE(unread_count, 0) + 1
                            ELSE unread_count
                        END,
                        is_bot = CASE WHEN ?='bot' OR chat_type='bot' THEN 1 ELSE is_bot END,
                        is_forum=COALESCE(?,is_forum),
                        title = CASE
                            WHEN (title IS NULL OR title = '') AND ? != '' THEN ?
                            ELSE title
                        END,
                        updated_at = ?
                    WHERE account = ? AND chat_id = ?
                    """,
                    (
                        mid,
                        mid,
                        mid,
                        date_utc,
                        mid,
                        out_int,
                        out_int,
                        mid,
                        chat_type,
                        _opt_int_bool(is_forum),
                        clean_title,
                        clean_title,
                        now,
                        clean_account,
                        int(chat_id),
                    ),
                )
                if cur.rowcount == 0:
                    self._conn.execute(
                        """
                        INSERT INTO chats (
                            account, chat_id, chat_type, title, username,
                            unread_count, last_msg_id, last_msg_at, last_msg_out,
                            is_bot, is_forum,
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account, chat_id) DO NOTHING
                        """,
                        (
                            clean_account,
                            int(chat_id),
                            sanitize_name(chat_type) or None,
                            clean_title,
                            _clean_username(username),
                            1 if out_int == 0 else 0,
                            mid,
                            date_utc,
                            out_int,
                            int(chat_type == "bot"),
                            int(bool(is_forum)),
                            now,
                        ),
                    )
                    self._conn.execute(
                        COVERAGE_SQL + " WHERE account=? AND chat_id=?", (clean_account, int(chat_id))
                    )

                if is_forum:
                    self._advance_topic(
                        clean_account, int(chat_id), topic_id, mid, date_utc, bool(out), mentioned
                    )

    def _advance_topic(
        self,
        account: str,
        cid: int,
        tid: int | None,
        mid: int,
        date: str,
        out: bool,
        mentioned: bool,
    ) -> None:
        """Advance a known topic in the same transaction, without renewing snapshot freshness."""
        row = self._conn.execute(
            "SELECT top_message_id,read_inbox_max_id FROM topics WHERE account=? AND chat_id=? AND topic_id=?",
            (account, cid, tid),
        ).fetchone()
        key = f"topics:{account}:{cid}"
        if row is None:
            # Unknown or structural event. Only Telegram knows the new set of topics.
            self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
            return
        if mid > (row["top_message_id"] or 0):
            unread = not out and mid > (row["read_inbox_max_id"] or 0)
            self._conn.execute(
                """
                UPDATE topics SET top_message_id=?, last_activity_utc=?,
                    unread_count=COALESCE(unread_count,0)+?,
                    unread_mentions_count=COALESCE(unread_mentions_count,0)+?
                WHERE account=? AND chat_id=? AND topic_id=?
                """,
                (mid, date, int(unread), int(unread and mentioned), account, cid, tid),
            )
        if self.get_sync_state(key):
            self.reconcile_forum_unread(account, cid)

    def upsert_topics(
        self,
        account: str,
        topics: Iterable[Mapping[str, Any]],
        *,
        chat_id: int | None = None,
        complete: bool = False,
    ) -> int:
        clean_account = sanitize_name(account)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for item in topics:
            cid = item.get("chat_id", chat_id)
            tid = item.get("topic_id")
            if tid is None:
                tid = item.get("id")
            if cid is None or tid is None:
                continue
            rows.append(
                (
                    clean_account,
                    int(cid),
                    int(tid),
                    sanitize_name(item.get("title")),
                    _opt_int_bool(item.get("is_closed")),
                    _opt_int_bool(item.get("is_pinned")),
                    _opt_int(item.get("unread_count")),
                    _opt_int(item.get("unread_mentions_count")),
                    _opt_int(item.get("unread_reactions_count")),
                    _opt_int(item.get("read_inbox_max_id")),
                    _opt_int_bool(item.get("is_muted")),
                    _opt_int_bool(item.get("is_hidden")),
                    _opt_int(item.get("top_message_id")),
                    item.get("last_activity_utc"),
                    item.get("updated_at") or now,
                )
            )
        if complete and (chat_id is None or any(row[1] != chat_id for row in rows)):
            raise ValueError("A complete topic snapshot belongs to exactly one chat.")
        if not rows and not complete:
            return 0
        with self._lock:
            with self._conn:
                if complete:
                    # Replace the entire snapshot so deleted topics cannot contribute to unread sums.
                    self._conn.execute(
                        "DELETE FROM topics WHERE account=? AND chat_id=?", (clean_account, chat_id)
                    )
                    self._conn.execute(
                        "INSERT OR REPLACE INTO sync_state(key,value,updated_at) VALUES (?, '1', ?)",
                        (f"topics:{clean_account}:{chat_id}", now),
                    )
                else:
                    self._conn.executemany(
                        "DELETE FROM sync_state WHERE key=?",
                        [(f"topics:{clean_account}:{cid}",) for cid in {r[1] for r in rows}],
                    )
                self._conn.executemany(
                    """
                    INSERT INTO topics (
                        account, chat_id, topic_id, title,
                        is_closed, is_pinned, unread_count,
                        unread_mentions_count, unread_reactions_count,
                        read_inbox_max_id, is_muted, is_hidden,
                        top_message_id, last_activity_utc, updated_at
                    )
                    SELECT
                        v.account,
                        v.chat_id,
                        v.topic_id,
                        v.title,
                        COALESCE(v.is_closed, e.is_closed, 0),
                        COALESCE(v.is_pinned, e.is_pinned, 0),
                        COALESCE(v.unread_count, e.unread_count, 0),
                        COALESCE(v.unread_mentions_count, e.unread_mentions_count, 0),
                        COALESCE(v.unread_reactions_count, e.unread_reactions_count, 0),
                        COALESCE(v.read_inbox_max_id, e.read_inbox_max_id),
                        COALESCE(v.is_muted, e.is_muted, 0),
                        COALESCE(v.is_hidden, e.is_hidden, 0),
                        COALESCE(v.top_message_id, e.top_message_id),
                        COALESCE(v.last_activity_utc, e.last_activity_utc),
                        v.updated_at
                    FROM (
                        SELECT
                            ? AS account, ? AS chat_id, ? AS topic_id, ? AS title,
                            ? AS is_closed, ? AS is_pinned, ? AS unread_count,
                            ? AS unread_mentions_count, ? AS unread_reactions_count,
                            ? AS read_inbox_max_id, ? AS is_muted, ? AS is_hidden,
                            ? AS top_message_id, ? AS last_activity_utc, ? AS updated_at
                    ) AS v
                    LEFT JOIN topics AS e
                        ON e.account = v.account AND e.chat_id = v.chat_id AND e.topic_id = v.topic_id
                    WHERE true
                    ON CONFLICT(account, chat_id, topic_id) DO UPDATE SET
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE topics.title END,
                        is_closed = COALESCE(excluded.is_closed, topics.is_closed),
                        is_pinned = COALESCE(excluded.is_pinned, topics.is_pinned),
                        unread_count = COALESCE(excluded.unread_count, topics.unread_count),
                        unread_mentions_count = COALESCE(excluded.unread_mentions_count, topics.unread_mentions_count),
                        unread_reactions_count = COALESCE(excluded.unread_reactions_count, topics.unread_reactions_count),
                        read_inbox_max_id = COALESCE(excluded.read_inbox_max_id, topics.read_inbox_max_id),
                        is_muted = COALESCE(excluded.is_muted, topics.is_muted),
                        is_hidden = COALESCE(excluded.is_hidden, topics.is_hidden),
                        top_message_id = COALESCE(excluded.top_message_id, topics.top_message_id),
                        last_activity_utc = COALESCE(excluded.last_activity_utc, topics.last_activity_utc),
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
        return len(rows)

    def upsert_messages(
        self,
        account: str,
        messages: Iterable[Mapping[str, Any]],
        *,
        chat_id: int | None = None,
        complete_pins: bool = False,
    ) -> int:
        clean_account = sanitize_name(account)
        rows: list[dict[str, Any]] = []
        for item in messages:
            cid = item.get("chat_id", chat_id)
            mid = item.get("msg_id", item.get("id"))
            if cid is None or mid is None:
                continue
            row: dict[str, Any] = {
                "account": clean_account,
                "chat_id": int(cid),
                "msg_id": int(mid),
                "snapshot": bool(item.get("snapshot")),
                "sender_name": sanitize_name(item.get("sender_name")),
                "sender_username": _clean_username(item.get("sender_username")),
                "date_utc": item.get("date_utc"),
                "edit_date_utc": item.get("edit_date_utc"),
                "text": sanitize_text(item.get("text")) if "text" in item else None,
                "media_type": sanitize_name(item.get("media_type")) or None,
                "links_json": _to_json_list_field(item, "links_json", "links"),
                "custom_emojis_json": _to_json_list_field(item, "custom_emojis_json", "custom_emojis"),
                "action_json": _to_json_field(item, "action_json", "action"),
                "forwarded_from_json": _to_json_field(item, "forwarded_from_json", "forwarded_from"),
                "reply_quote": _clean_opt_text(item.get("reply_quote")),
                "filename": _clean_opt_name(item.get("filename")),
                "mime_type": _clean_opt_name(item.get("mime_type")),
                "duration": item.get("duration"),
            }
            for field in (
                "topic_id",
                "sender_id",
                "reply_to_id",
                "views",
                "forwards",
                "grouped_id",
                "file_size",
                "comments_count",
                "discussion_chat_id",
                "saved_peer_id",
            ):
                row[field] = _opt_int(item.get(field))
            for flag in ("out", "is_pinned", "is_deleted", "mentioned", "media_unread"):
                row[flag] = _opt_int_bool(item.get(flag))
            if row["media_unread"] and not row["media_type"]:
                row["media_unread"] = 0
            for key, _ in MESSAGE_FIELDS:
                if key.endswith("_json"):
                    row[key] = _to_json_field(item, key, key.removesuffix("_json"))
            rows.append(row)
        if complete_pins and (chat_id is None or any(row["chat_id"] != chat_id for row in rows)):
            raise ValueError("A full pin list belongs to exactly one chat.")
        if not rows and not complete_pins:
            return 0
        with self._lock, self._conn:
            if complete_pins:
                self._conn.execute(
                    "UPDATE messages SET is_pinned=0 WHERE account=? AND chat_id=? AND is_pinned=1",
                    (clean_account, chat_id),
                )
            self._conn.executemany(UPSERT_MESSAGE_SQL, rows)
            self._conn.executemany(
                COVERAGE_SQL + " WHERE account=? AND chat_id=?",
                [(clean_account, cid) for cid in {r["chat_id"] for r in rows}],
            )
        return len(rows)

    def update_reactions(
        self,
        account: str,
        chat_id: int,
        msg_id: int,
        reactions: list[dict[str, Any]],
        recent: list[dict[str, Any]],
        *,
        as_tags: bool = False,
    ) -> None:
        """A raw reaction update is not a message edit. Never manufacture a message or a new date."""
        with self._lock, self._conn:
            for entry in recent:
                if entry.get("peer_id") and not entry.get("name"):
                    peer = self.get_contact_info(account, entry["peer_id"])
                    if peer and peer.get("name"):
                        entry["name"] = peer["name"]
            self._conn.execute(
                """
                UPDATE messages SET reactions_json=?,recent_reactions_json=?,
                    saved_tags_json=CASE WHEN ? OR saved_tags_json IS NOT NULL THEN ? ELSE NULL END
                WHERE account=? AND chat_id=? AND msg_id=?
            """,
                (
                    json.dumps(reactions, ensure_ascii=False),
                    json.dumps(recent, ensure_ascii=False),
                    as_tags,
                    json.dumps([r["emoji"] for r in reactions], ensure_ascii=False),
                    sanitize_name(account),
                    int(chat_id),
                    int(msg_id),
                ),
            )

    def mark_messages_deleted(
        self,
        account: str,
        chat_id: int | None,
        msg_ids: Iterable[int],
    ) -> int:
        clean_account = sanitize_name(account)
        ids = [int(mid) for mid in msg_ids]
        if not ids:
            return 0
        updated = 0
        affected = set()
        with self._lock, self._conn:
            if chat_id is not None:
                # The event can remove an unread or the top message even outside cached history.
                self._conn.execute(
                    "DELETE FROM sync_state WHERE key=?", (f"topics:{clean_account}:{chat_id}",)
                )
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                peer_filter = "chat_id = ?" if chat_id is not None else "chat_id > -1000000000000"
                params = [clean_account]
                if chat_id is not None:
                    params.append(int(chat_id))
                rows = self._conn.execute(
                    f"UPDATE messages SET is_deleted=1 WHERE account=? AND {peer_filter} AND msg_id IN ({placeholders}) RETURNING chat_id",
                    [*params, *chunk],
                ).fetchall()
                affected.update((clean_account, r[0]) for r in rows)
                updated += len(rows)
            self._conn.executemany(COVERAGE_SQL + " WHERE account=? AND chat_id=?", affected)
            self._conn.executemany(
                "UPDATE chats SET history_complete=0 WHERE account=? AND chat_id=? AND synced_messages_count=0",
                affected,
            )
        return updated

    # Alias matching SPEC.md summary wording
    mark_deleted = mark_messages_deleted

    def upsert_contacts(self, account: str, contacts: Iterable[Mapping[str, Any]]) -> int:
        clean_account = sanitize_name(account)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for item in contacts:
            uid = item.get("user_id")
            if uid is None:
                uid = item.get("id")
            if uid is None:
                continue
            raw_alias = item.get("alias")
            clean_alias = sanitize_name(raw_alias) if raw_alias else None
            rows.append(
                (
                    clean_account,
                    int(uid),
                    _clean_username(item.get("username")),
                    _clean_opt_name(item.get("first_name")),
                    _clean_opt_name(item.get("last_name")),
                    _clean_opt_name(item.get("phone")),
                    1 if bool(item.get("is_bot", False)) else 0,
                    clean_alias or None,
                    item.get("last_interaction_at"),
                    item.get("updated_at") or now,
                )
            )
        if not rows:
            return 0
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO contacts (
                        account, user_id, username, first_name, last_name,
                        phone, is_bot, alias, last_interaction_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account, user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, contacts.username),
                        first_name = COALESCE(excluded.first_name, contacts.first_name),
                        last_name = COALESCE(excluded.last_name, contacts.last_name),
                        phone = COALESCE(excluded.phone, contacts.phone),
                        is_bot = excluded.is_bot,
                        alias = COALESCE(excluded.alias, contacts.alias),
                        last_interaction_at = COALESCE(excluded.last_interaction_at, contacts.last_interaction_at),
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
        return len(rows)

    def replace_drafts_for_account(
        self,
        account: str,
        drafts: Iterable[Mapping[str, Any]],
    ) -> int:
        clean_account = sanitize_name(account)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for item in drafts:
            cid = item.get("chat_id")
            if cid is None:
                continue
            text = sanitize_text(item.get("text"))
            topic_id = int(item.get("topic_id") or 0)
            reply_to_id = _opt_int(item.get("reply_to_id"))
            chat_title = sanitize_name(item.get("chat_title")) or None
            chat_username = _clean_username(item.get("chat_username"))
            chat_type = sanitize_name(item.get("chat_type")) or None
            rows.append(
                (
                    clean_account,
                    int(cid),
                    topic_id,
                    text,
                    reply_to_id,
                    item.get("date_utc"),
                    chat_title,
                    chat_username,
                    chat_type,
                    item.get("updated_at") or now,
                )
            )
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM drafts WHERE account = ?", (clean_account,))
                if rows:
                    self._conn.executemany(
                        """
                        INSERT INTO drafts (
                            account, chat_id, topic_id, text,
                            reply_to_id, date_utc,
                            chat_title, chat_username, chat_type, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account, chat_id, topic_id) DO UPDATE SET
                            text = excluded.text,
                            reply_to_id = excluded.reply_to_id,
                            date_utc = excluded.date_utc,
                            chat_title = COALESCE(excluded.chat_title, drafts.chat_title),
                            chat_username = COALESCE(excluded.chat_username, drafts.chat_username),
                            chat_type = COALESCE(excluded.chat_type, drafts.chat_type),
                            updated_at = excluded.updated_at
                        """,
                        rows,
                    )
        return len(rows)

    def upsert_draft(
        self,
        account: str,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
        reply_to_id: int | None = None,
        date_utc: str | None = None,
        updated_at: str | None = None,
        *,
        chat_title: str | None = None,
        chat_username: str | None = None,
        chat_type: str | None = None,
    ) -> None:
        clean_account = sanitize_name(account)
        now = updated_at or _utc_now()
        tid = int(topic_id or 0)
        clean_text = sanitize_text(text)
        clean_title = sanitize_name(chat_title) or None
        clean_uname = _clean_username(chat_username)
        clean_type = sanitize_name(chat_type) or None
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO drafts (
                        account, chat_id, topic_id, text, reply_to_id, date_utc,
                        chat_title, chat_username, chat_type, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account, chat_id, topic_id) DO UPDATE SET
                        text = excluded.text,
                        reply_to_id = excluded.reply_to_id,
                        date_utc = COALESCE(excluded.date_utc, drafts.date_utc),
                        chat_title = COALESCE(excluded.chat_title, drafts.chat_title),
                        chat_username = COALESCE(excluded.chat_username, drafts.chat_username),
                        chat_type = COALESCE(excluded.chat_type, drafts.chat_type),
                        updated_at = excluded.updated_at
                    """,
                    (
                        clean_account,
                        int(chat_id),
                        tid,
                        clean_text,
                        int(reply_to_id) if reply_to_id is not None else None,
                        date_utc or now,
                        clean_title,
                        clean_uname,
                        clean_type,
                        now,
                    ),
                )

    def delete_draft(
        self,
        account: str,
        chat_id: int,
        topic_id: int | None = None,
    ) -> int:
        clean_account = sanitize_name(account)
        tid = int(topic_id or 0)
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM drafts WHERE account = ? AND chat_id = ? AND topic_id = ?",
                    (clean_account, int(chat_id), tid),
                )
                return max(0, cur.rowcount)

    def set_alias(
        self,
        account: str,
        user_id: int,
        alias: str,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        replace_existing: bool = True,
    ) -> None:
        clean_account = sanitize_name(account)
        clean_alias = sanitize_name(alias)
        if not clean_alias:
            raise ValueError("Alias must not be empty.")
        now = _utc_now()
        uid = int(user_id)
        with self._lock:
            with self._conn:
                # The transaction rolls back on conflict, including the tentative UPDATE.
                matches = self._conn.execute(
                    """
                    UPDATE contacts
                    SET alias = NULL, updated_at = ?
                    WHERE account = ? AND user_id != ? AND alias IS NOT NULL AND casefold(alias) = casefold(?)
                    """,
                    (now, clean_account, uid, clean_alias),
                )
                if matches.rowcount and not replace_existing:
                    raise ValueError("Alias already assigned.")
                self._conn.execute(
                    """
                    INSERT INTO contacts (
                        account, user_id, username, first_name, last_name, alias, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account, user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, contacts.username),
                        first_name = COALESCE(excluded.first_name, contacts.first_name),
                        last_name = COALESCE(excluded.last_name, contacts.last_name),
                        alias = excluded.alias,
                        updated_at = excluded.updated_at
                    """,
                    (
                        clean_account,
                        uid,
                        _clean_username(username),
                        _clean_opt_name(first_name),
                        _clean_opt_name(last_name),
                        clean_alias,
                        now,
                    ),
                )

    def delete_alias(
        self,
        account: str,
        target: int | str | None = None,
        *,
        user_id: int | None = None,
        alias: str | None = None,
    ) -> int:
        clean_account = sanitize_name(account)
        if target is not None:
            if isinstance(target, int) and not isinstance(target, bool):
                user_id = target
            elif isinstance(target, str):
                alias = target
        now = _utc_now()
        with self._lock:
            with self._conn:
                if user_id is not None:
                    cur = self._conn.execute(
                        """
                        UPDATE contacts
                        SET alias = NULL, updated_at = ?
                        WHERE account = ? AND user_id = ? AND alias IS NOT NULL
                        """,
                        (now, clean_account, int(user_id)),
                    )
                    return max(0, cur.rowcount)
                if alias is not None:
                    clean_alias = sanitize_name(alias)
                    if not clean_alias:
                        return 0
                    cur = self._conn.execute(
                        """
                        UPDATE contacts
                        SET alias = NULL, updated_at = ?
                        WHERE account = ? AND alias IS NOT NULL AND casefold(alias) = casefold(?)
                        """,
                        (now, clean_account, clean_alias),
                    )
                    return max(0, cur.rowcount)
        return 0

    def resolve_alias(self, account: str, alias: str) -> int | None:
        clean_account = sanitize_name(account)
        clean_alias = sanitize_name(alias)
        if not clean_alias:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT user_id
                FROM contacts
                WHERE account = ? AND alias IS NOT NULL AND casefold(alias) = casefold(?)
                LIMIT 1
                """,
                (clean_account, clean_alias),
            ).fetchone()
            return int(row["user_id"]) if row is not None else None

    def get_alias(self, account: str, user_id: int) -> str | None:
        clean_account = sanitize_name(account)
        with self._lock:
            row = self._conn.execute(
                "SELECT alias FROM contacts WHERE account = ? AND user_id = ? LIMIT 1",
                (clean_account, int(user_id)),
            ).fetchone()
            if row is None or not row["alias"]:
                return None
            return str(row["alias"])

    def list_aliases(self, account: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if account is not None:
                rows = self._conn.execute(
                    """
                    SELECT account, user_id, alias, username, first_name, last_name,
                           phone, is_bot, last_interaction_at, updated_at
                    FROM contacts
                    WHERE account = ? AND alias IS NOT NULL AND alias != ''
                    ORDER BY LOWER(alias), user_id
                    """,
                    (sanitize_name(account),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT account, user_id, alias, username, first_name, last_name,
                           phone, is_bot, last_interaction_at, updated_at
                    FROM contacts
                    WHERE alias IS NOT NULL AND alias != ''
                    ORDER BY account, LOWER(alias), user_id
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_transcript(
        self,
        account: str,
        chat_id: int,
        msg_id: int,
        *,
        prefer_telegram: bool = False,
        with_segments: bool = True,
    ) -> dict[str, Any] | None:
        clean_account = sanitize_name(account)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT account, chat_id, msg_id, model, text, created_at, source_id, origin,
                       CASE WHEN ? THEN segments_json END AS segments_json,
                       CASE WHEN ? THEN telegram_text END AS telegram_text
                FROM transcripts
                WHERE account = ? AND chat_id = ? AND msg_id = ?
                LIMIT 1
                """,
                (with_segments, prefer_telegram, clean_account, int(chat_id), int(msg_id)),
            ).fetchone()
            if row is None or not (row["text"] or "").strip():
                return None
            raw_source_id = row["source_id"]
            clean_source_id = sanitize_name(raw_source_id) if isinstance(raw_source_id, str) else ""
            alternate = row["telegram_text"]
            return {
                "account": row["account"],
                "chat_id": row["chat_id"],
                "msg_id": row["msg_id"],
                "model": "telegram" if alternate else row["model"],
                "origin": "telegram" if alternate else row["origin"],
                "text": alternate or row["text"],
                "created_at": row["created_at"],
                "segments": [] if alternate else parse_segments_json(row["segments_json"]),
                "source_id": clean_source_id or None,
            }

    def save_transcript(
        self,
        account: str,
        chat_id: int,
        msg_id: int,
        model: str,
        text: str,
        created_at: str | None = None,
        *,
        segments: object = None,
        source_id: str | None = None,
        origin: Literal["external", "telegram"] = "external",
    ) -> str | None:
        """Store speech and return any provider text that won a race with a native request."""
        clean_account = sanitize_name(account)
        clean_model = sanitize_name(model)
        clean_text = sanitize_text(text).strip()
        if not clean_text:
            return
        segments_json = serialize_segments(segments)
        clean_source_id = (sanitize_name(source_id) if isinstance(source_id, str) else "") or None
        now = created_at or _utc_now()
        with self._lock:
            with self._conn:
                # Keep one searchable row per message. A late Telegram reply may only
                # fill the alternate text when the provider already saved this document.
                if origin == "telegram":
                    if not clean_source_id:
                        return
                    existing = self._conn.execute(
                        """UPDATE transcripts SET telegram_text=?
                           WHERE account=? AND chat_id=? AND msg_id=? AND source_id=? AND origin='external'
                           RETURNING text""",
                        (clean_text, clean_account, int(chat_id), int(msg_id), clean_source_id),
                    ).fetchone()
                    if existing is not None:
                        return existing["text"]
                self._conn.execute(
                    """
                    INSERT INTO transcripts (
                        account, chat_id, msg_id, model, text, created_at, segments_json, source_id, origin
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account, chat_id, msg_id) DO UPDATE SET
                        telegram_text = CASE
                            WHEN excluded.origin='external' AND excluded.source_id=transcripts.source_id
                            THEN CASE WHEN transcripts.origin='telegram' THEN transcripts.text
                                      ELSE transcripts.telegram_text END
                        END,
                        origin = excluded.origin,
                        model = excluded.model,
                        text = excluded.text,
                        created_at = excluded.created_at,
                        segments_json = excluded.segments_json,
                        source_id = excluded.source_id
                    """,
                    (
                        clean_account,
                        int(chat_id),
                        int(msg_id),
                        clean_model,
                        clean_text,
                        now,
                        segments_json,
                        clean_source_id,
                        origin,
                    ),
                )
        return None

    def set_sync_state(self, key: str, value: str, updated_at: str | None = None) -> None:
        clean_key = sanitize_name(key)
        clean_val = sanitize_text(value)
        now = updated_at or _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO sync_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (clean_key, clean_val, now),
                )

    def get_sync_state(self, key: str) -> str | None:
        clean_key = sanitize_name(key)
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM sync_state WHERE key = ? LIMIT 1",
                (clean_key,),
            ).fetchone()
            return str(row["value"]) if row is not None and row["value"] is not None else None

    def prune_old(self, retention_days: int | None = None) -> int:
        days = self._retention_days if retention_days is None else max(1, int(retention_days))
        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock, self._conn:
            expired = "date_utc IS NOT NULL AND date_utc != '' AND date_utc < ?"
            pairs = self._conn.execute(
                f"SELECT DISTINCT account,chat_id FROM messages WHERE {expired}", (cutoff,)
            ).fetchall()
            self._conn.execute(
                f"""DELETE FROM transcripts WHERE
                (account,chat_id,msg_id) IN (SELECT account,chat_id,msg_id FROM messages WHERE {expired})
                OR created_at < ? AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.account=transcripts.account
                    AND m.chat_id=transcripts.chat_id AND m.msg_id=transcripts.msg_id)""",
                (cutoff, cutoff),
            )
            cur = self._conn.execute(f"DELETE FROM messages WHERE {expired}", (cutoff,))
            self._conn.executemany(COVERAGE_SQL + ", history_complete=0 WHERE account=? AND chat_id=?", pairs)
            return max(0, cur.rowcount)

    def replace_folders_for_account(
        self,
        account: str,
        folders: Iterable[Mapping[str, Any]],
        *,
        membership: tuple[int, int | None, bool] | None = None,
    ) -> int:
        clean_account = sanitize_name(account)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for item in folders:
            fid = item.get("folder_id")
            if fid is None:
                fid = item.get("id")
            if fid is None:
                continue
            rows.append(
                (
                    clean_account,
                    int(fid),
                    sanitize_name(item.get("title")),
                    1 if bool(item.get("is_chatlist", False)) else 0,
                    _to_json_obj_field(item, "filter_json", "filter"),
                    item.get("updated_at") or now,
                )
            )
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM folders WHERE account = ?", (clean_account,))
                if rows:
                    self._conn.executemany(
                        """
                        INSERT INTO folders (
                            account, folder_id, title, is_chatlist, filter_json, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account, folder_id) DO UPDATE SET
                            title = excluded.title,
                            is_chatlist = excluded.is_chatlist,
                            filter_json = excluded.filter_json,
                            updated_at = excluded.updated_at
                        """,
                        rows,
                    )
                if membership is not None:
                    # Only a deleted folder changes membership for every chat.
                    folder_id, cid, include = membership
                    self._conn.execute(
                        """
                        UPDATE chats SET folder_ids_json=(
                            SELECT json_group_array(value) FROM (
                                SELECT value FROM json_each(
                                    CASE WHEN json_valid(folder_ids_json) THEN folder_ids_json ELSE '[]' END
                                ) WHERE value != ?
                                UNION ALL SELECT ? WHERE ?
                            )
                        )
                        WHERE account=? AND (? IS NULL OR chat_id=?)
                        """,
                        (folder_id, folder_id, include, clean_account, cid, cid),
                    )
        return len(rows)

    def list_folders(self, account: str) -> list[dict[str, Any]]:
        clean_account = sanitize_name(account)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT account, folder_id, title, is_chatlist, filter_json, updated_at
                FROM folders
                WHERE account = ?
                ORDER BY folder_id ASC
                """,
                (clean_account,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_chat_coverage(
        self,
        account: str,
        chat_id: int,
        *,
        history_complete: bool | None = None,
        last_backfill_at: str | None = None,
        backfill_msg_id: int | None = None,
        backfill_before_id: int | None = None,
    ) -> dict[str, Any]:
        """Recompute synced message coverage metrics for a chat and persist them on `chats`."""
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        now = _utc_now()
        hc_val = _opt_int_bool(history_complete)
        with self._lock:
            with self._conn:
                agg = self._conn.execute(
                    """
                    SELECT
                        COUNT(*) AS cnt,
                        MIN(msg_id) AS oldest_id,
                        MIN(CASE WHEN date_utc IS NOT NULL AND date_utc != '' THEN date_utc END) AS oldest_date
                    FROM messages
                    WHERE account = ? AND chat_id = ? AND is_deleted = 0
                    """,
                    (clean_account, cid),
                ).fetchone()
                cnt = int(agg["cnt"]) if agg is not None else 0
                oldest_id = (
                    int(agg["oldest_id"]) if agg is not None and agg["oldest_id"] is not None else None
                )
                oldest_date = (
                    str(agg["oldest_date"]) if agg is not None and agg["oldest_date"] is not None else None
                )
                self._conn.execute(
                    """
                    UPDATE chats
                    SET synced_messages_count = ?,
                        oldest_synced_msg_id = ?,
                        oldest_synced_date_utc = ?,
                        history_complete = CASE WHEN ?=0 THEN 0 ELSE COALESCE(?, history_complete) END,
                        backfill_msg_id=COALESCE(?,backfill_msg_id),
                        backfill_before_id=CASE WHEN ?=1 THEN NULL WHEN ? IS NOT NULL THEN ?
                            ELSE backfill_before_id END,
                        last_backfill_at = COALESCE(?, last_backfill_at),
                        updated_at = ?
                    WHERE account = ? AND chat_id = ?
                    """,
                    (
                        cnt,
                        oldest_id,
                        oldest_date,
                        cnt,
                        hc_val,
                        backfill_msg_id,
                        hc_val,
                        backfill_msg_id,
                        backfill_before_id,
                        last_backfill_at,
                        now,
                        clean_account,
                        cid,
                    ),
                )
                meta_row = self._conn.execute(
                    """
                    SELECT history_complete, last_backfill_at
                    FROM chats
                    WHERE account = ? AND chat_id = ?
                    LIMIT 1
                    """,
                    (clean_account, cid),
                ).fetchone()
                return {
                    "chat_id": cid,
                    "synced_messages_count": cnt,
                    "oldest_synced_msg_id": oldest_id,
                    "oldest_synced_date_utc": oldest_date,
                    "history_complete": (
                        bool(meta_row["history_complete"])
                        if meta_row is not None
                        else bool(history_complete or False)
                    ),
                    "last_backfill_at": (
                        meta_row["last_backfill_at"] if meta_row is not None else last_backfill_at
                    ),
                }

    def reconcile_forum_unread(
        self,
        account: str,
        chat_id: int,
        *,
        topics_complete: bool = True,
    ) -> dict[str, int]:
        """Reconcile a forum chat's unread counters from its topics table."""
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        now = _utc_now()
        with self._lock:
            with self._conn:
                agg = self._conn.execute(
                    """
                    SELECT
                        COUNT(*) AS topic_count,
                        COALESCE(SUM(COALESCE(unread_count, 0)), 0) AS unread_count,
                        COALESCE(SUM(COALESCE(unread_mentions_count, 0)), 0) AS unread_mentions_count,
                        COALESCE(SUM(unread_reactions_count), 0) AS unread_reactions_count
                    FROM topics
                    WHERE account = ? AND chat_id = ?
                    """,
                    (clean_account, cid),
                ).fetchone()
                topic_count = int(agg["topic_count"]) if agg is not None else 0
                unread_sum = int(agg["unread_count"]) if agg is not None else 0
                mentions_sum = int(agg["unread_mentions_count"]) if agg is not None else 0
                if topics_complete:
                    self._conn.execute(
                        """
                        UPDATE chats
                        SET raw_dialog_unread_count = COALESCE(raw_dialog_unread_count, unread_count),
                            unread_count = ?,
                            unread_mentions_count = ?,
                            unread_reactions_count = ?,
                            updated_at = ?
                        WHERE account = ? AND chat_id = ?
                        """,
                        (
                            unread_sum,
                            mentions_sum,
                            int(agg["unread_reactions_count"]),
                            now,
                            clean_account,
                            cid,
                        ),
                    )
                return {
                    "unread_count": unread_sum,
                    "unread_mentions_count": mentions_sum,
                    "topic_count": topic_count,
                }

    def history_windows(self, account: str, chat_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Read the pre-refresh watermarks in one consistent, bounded query."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT chat_id, history_complete, backfill_msg_id, backfill_before_id, last_backfill_at
                FROM chats WHERE account=? AND chat_id IN (SELECT value FROM json_each(?))""",
                (sanitize_name(account), json.dumps(chat_ids)),
            )
            return {row["chat_id"]: dict(row) for row in rows}

    def get_chat_sync_meta(self, account: str, chat_id: int) -> dict[str, Any] | None:
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    last_msg_id, in_dialogs, backfill_msg_id, backfill_before_id, oldest_synced_date_utc,
                    synced_messages_count,
                    oldest_synced_msg_id,
                    history_complete,
                    last_backfill_at,
                    is_forum,
                    unread_count,
                    raw_dialog_unread_count
                FROM chats
                WHERE account = ? AND chat_id = ?
                LIMIT 1
                """,
                (clean_account, cid),
            ).fetchone()
            if row is None:
                return None
            return {
                "last_msg_id": row["last_msg_id"],
                "in_dialogs": bool(row["in_dialogs"]),
                "backfill_msg_id": row["backfill_msg_id"],
                "backfill_before_id": row["backfill_before_id"],
                "oldest_synced_date_utc": row["oldest_synced_date_utc"],
                "synced_messages_count": int(row["synced_messages_count"] or 0),
                "oldest_synced_msg_id": row["oldest_synced_msg_id"],
                "history_complete": bool(row["history_complete"]),
                "last_backfill_at": row["last_backfill_at"],
                "is_forum": bool(row["is_forum"]),
                "unread_count": int(row["unread_count"] or 0),
                "raw_dialog_unread_count": row["raw_dialog_unread_count"],
            }

    def get_chat_info(self, account: str, chat_id: int) -> dict[str, Any] | None:
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT chat_type, title, username, is_forum
                FROM chats
                WHERE account = ? AND chat_id = ?
                LIMIT 1
                """,
                (clean_account, cid),
            ).fetchone()
            if row is None:
                return None
            return {
                "chat_type": str(row["chat_type"] or "unknown"),
                "title": str(row["title"] or ""),
                "username": row["username"],
                "is_forum": bool(row["is_forum"]),
            }

    def get_contact_info(self, account: str, user_id: int) -> dict[str, Any] | None:
        clean_account = sanitize_name(account)
        uid = int(user_id)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT first_name, last_name, username, is_bot
                FROM contacts
                WHERE account = ? AND user_id = ?
                LIMIT 1
                """,
                (clean_account, uid),
            ).fetchone()
            if row is not None:
                first = str(row["first_name"] or "")
                last = str(row["last_name"] or "")
                full = " ".join(part for part in (first, last) if part).strip()
                return {
                    "name": sanitize_name(full or (row["username"] or "")),
                    "username": row["username"],
                    "is_bot": bool(row["is_bot"]),
                }
            chat_row = self._conn.execute(
                """
                SELECT title, username, chat_type
                FROM chats
                WHERE account = ? AND chat_id = ?
                LIMIT 1
                """,
                (clean_account, uid),
            ).fetchone()
            if chat_row is not None:
                return {
                    "name": sanitize_name(str(chat_row["title"] or chat_row["username"] or "")),
                    "username": chat_row["username"],
                    "is_bot": str(chat_row["chat_type"] or "") == "bot",
                }
            return None

    def get_message_topic_id(self, account: str, chat_id: int, msg_id: int) -> int | None:
        clean_account = sanitize_name(account)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT topic_id
                FROM messages
                WHERE account = ? AND chat_id = ? AND msg_id = ?
                LIMIT 1
                """,
                (clean_account, int(chat_id), int(msg_id)),
            ).fetchone()
            if row is None or row["topic_id"] is None:
                return None
            return int(row["topic_id"])

    def get_cached_topics(
        self,
        account: str,
        chat_id: int,
        *,
        max_age_sec: float | None = None,
        require_complete: bool = False,
    ) -> list[dict[str, Any]]:
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        with self._lock:
            if require_complete:
                stamp = self._conn.execute(
                    "SELECT updated_at FROM sync_state WHERE key=? AND value='1'",
                    (f"topics:{clean_account}:{cid}",),
                ).fetchone()
                if stamp is None:
                    return []
                if max_age_sec is not None:
                    epoch = _parse_utc_epoch(stamp[0])
                    if epoch is None or epoch < datetime.now(UTC).timestamp() - max_age_sec:
                        return []
            rows = self._conn.execute(
                """
                SELECT
                    account, chat_id, topic_id, title,
                    is_closed, is_pinned, unread_count,
                    unread_mentions_count, unread_reactions_count,
                    read_inbox_max_id, is_muted, is_hidden,
                    top_message_id, last_activity_utc, updated_at
                FROM topics
                WHERE account = ? AND chat_id = ?
                ORDER BY
                    is_pinned DESC,
                    COALESCE(last_activity_utc, '') DESC,
                    COALESCE(top_message_id, 0) DESC,
                    topic_id ASC
                """,
                (clean_account, cid),
            ).fetchall()
        if not rows:
            return []
        if max_age_sec is not None:
            if max_age_sec <= 0:
                return []
            cutoff_epoch = datetime.now(UTC).timestamp() - float(max_age_sec)
            for row in rows:
                ts = _parse_utc_epoch(row["updated_at"])
                if ts is None or ts < cutoff_epoch:
                    return []
        return [dict(r) for r in rows]

    def mark_chat_read(self, account: str, chat_id: int, max_id: int) -> None:
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        mid = int(max_id)
        now = _utc_now()
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    """
                    SELECT last_msg_id, read_inbox_max_id
                    FROM chats
                    WHERE account = ? AND chat_id = ?
                    LIMIT 1
                    """,
                    (clean_account, cid),
                ).fetchone()
                if row is None:
                    return
                prev_read = row["read_inbox_max_id"]
                new_read_max_id = max(mid, int(prev_read)) if prev_read is not None else mid
                last_msg_id = row["last_msg_id"]
                if last_msg_id is not None and int(last_msg_id) <= new_read_max_id:
                    new_unread = 0
                else:
                    cnt_row = self._conn.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM messages
                        WHERE account = ? AND chat_id = ? AND is_deleted = 0 AND out = 0 AND msg_id > ?
                        """,
                        (clean_account, cid, new_read_max_id),
                    ).fetchone()
                    new_unread = int(cnt_row["n"]) if cnt_row is not None else 0
                self._conn.execute(
                    """
                    UPDATE chats
                    SET read_inbox_max_id = ?,
                        unread_count = ?,
                        unread_mark = 0,
                        updated_at = ?
                    WHERE account = ? AND chat_id = ?
                    """,
                    (new_read_max_id, new_unread, now, clean_account, cid),
                )

                # A partially read topic needs a fresh server count, even if the
                # chat's last message is present in our sparse local history.
                self._conn.execute(
                    """
                    DELETE FROM sync_state WHERE key=? AND EXISTS(
                        SELECT 1 FROM topics WHERE account=? AND chat_id=? AND unread_count>0
                        AND COALESCE(read_inbox_max_id,0) < ? AND (top_message_id IS NULL OR top_message_id>?)
                    )
                    """,
                    (f"topics:{clean_account}:{cid}", clean_account, cid, new_read_max_id, new_read_max_id),
                )
                self._conn.execute(
                    """
                    UPDATE topics SET read_inbox_max_id = MAX(COALESCE(read_inbox_max_id, 0), ?),
                        unread_count = CASE WHEN top_message_id <= ? THEN 0 ELSE unread_count END
                    WHERE account = ? AND chat_id = ?
                    """,
                    (new_read_max_id, new_read_max_id, clean_account, cid),
                )

    def mark_topic_read(self, account: str, chat_id: int, topic_id: int, max_id: int) -> None:
        clean_account = sanitize_name(account)
        cid = int(chat_id)
        tid = int(topic_id)
        mid = int(max_id)
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    """
                    SELECT read_inbox_max_id, top_message_id, unread_count
                    FROM topics
                    WHERE account = ? AND chat_id = ? AND topic_id = ?
                    LIMIT 1
                    """,
                    (clean_account, cid, tid),
                ).fetchone()
                key = f"topics:{clean_account}:{cid}"
                if row is None:
                    self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
                    return
                prev_read = row["read_inbox_max_id"]
                if (
                    row["unread_count"]
                    and mid > (prev_read or 0)
                    and (row["top_message_id"] is None or mid < row["top_message_id"])
                ):
                    self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
                new_read_max_id = max(mid, int(prev_read)) if prev_read is not None else mid
                self._conn.execute(
                    """
                    UPDATE topics
                    SET read_inbox_max_id = ?,
                        unread_count = CASE
                            WHEN top_message_id IS NOT NULL AND top_message_id <= ? THEN 0
                            ELSE unread_count
                        END
                    WHERE account = ? AND chat_id = ? AND topic_id = ?
                    """,
                    (new_read_max_id, new_read_max_id, clean_account, cid, tid),
                )
                if self.get_sync_state(key):
                    self.reconcile_forum_unread(clean_account, cid)

    def apply_triage(
        self, account: str, chat_id: int, topic_id: int | None, action: str, value: str | bool | int
    ) -> None:
        """Apply an acknowledged change only to rows that already exist in the mirror."""
        account = sanitize_name(account)
        key = f"topics:{account}:{chat_id}"
        with self._lock, self._conn:
            if action == "create_topic":
                self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
                return
            if action == "join":
                self._conn.execute(
                    "UPDATE chats SET in_dialogs=1, updated_at=? WHERE account=? AND chat_id=?",
                    (_utc_now(), account, chat_id),
                )
                return
            if action == "leave":
                self._conn.execute(
                    "UPDATE chats SET in_dialogs=0, is_pinned=0, is_archived=0, unread_mark=0, updated_at=? "
                    "WHERE account=? AND chat_id=?",
                    (_utc_now(), account, chat_id),
                )
                self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
                return
            column = {
                "mute": "is_muted",
                "unread_mark": "unread_mark",
                "archive": "is_archived",
                "pin_dialog": "is_pinned",
                "pin_topic": "is_pinned",
                "close_topic": "is_closed",
                "rename_topic": "title",
                "mentions": "unread_mentions_count",
                "reactions": "unread_reactions_count",
            }[action]
            if topic_id is None:
                self._conn.execute(
                    f"UPDATE chats SET {column}=?,updated_at=? WHERE account=? AND chat_id=?",
                    (value, _utc_now(), account, chat_id),
                )
                if action in {"mentions", "reactions"}:
                    self._conn.execute(
                        f"UPDATE topics SET {column}=? WHERE account=? AND chat_id=?",
                        (value, account, chat_id),
                    )
            else:
                changed = self._conn.execute(
                    f"UPDATE topics SET {column}=? WHERE account=? AND chat_id=? AND topic_id=?",
                    (value, account, chat_id, topic_id),
                )
                if not changed.rowcount:
                    self._conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
                elif action in {"mentions", "reactions"} and self.get_sync_state(key):
                    self.reconcile_forum_unread(account, chat_id)

    def set_chat_unread_mark(self, account: str, chat_id: int, unread_mark: bool) -> None:
        clean_account = sanitize_name(account)
        now = _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE chats
                    SET unread_mark = ?, updated_at = ?
                    WHERE account = ? AND chat_id = ?
                    """,
                    (1 if bool(unread_mark) else 0, now, clean_account, int(chat_id)),
                )

    def update_chat_mute(self, account: str, chat_id: int, is_muted: bool) -> None:
        clean_account = sanitize_name(account)
        now = _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE chats
                    SET is_muted = ?, updated_at = ?
                    WHERE account = ? AND chat_id = ?
                    """,
                    (1 if bool(is_muted) else 0, now, clean_account, int(chat_id)),
                )

    def find_message_chats(self, account: str, msg_ids: Iterable[int]) -> dict[int, int]:
        """Map non-channel `msg_id -> chat_id` for an account (excludes marked channel IDs)."""
        clean_account = sanitize_name(account)
        ids = [int(mid) for mid in msg_ids]
        if not ids:
            return {}
        result: dict[int, int] = {}
        chunk_size = 500
        with self._lock:
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT msg_id, chat_id
                    FROM messages
                    WHERE account = ? AND chat_id > -1000000000000 AND msg_id IN ({placeholders})
                    """,
                    [clean_account, *chunk],
                ).fetchall()
                for row in rows:
                    result[int(row["msg_id"])] = int(row["chat_id"])
        return result

    def _per_account_stats_unlocked(self) -> dict[str, dict[str, Any]]:
        stats_map: dict[str, dict[str, int]] = {}

        def _ensure(acc: str) -> dict[str, int]:
            entry = stats_map.get(acc)
            if entry is None:
                entry = {
                    "chats": 0,
                    "forums": 0,
                    "topics": 0,
                    "messages": 0,
                    "contacts": 0,
                    "drafts": 0,
                    "folders": 0,
                    "history_complete_chats": 0,
                }
                stats_map[acc] = entry
            return entry

        for row in self._conn.execute("SELECT account FROM accounts").fetchall():
            _ensure(str(row["account"]))

        for row in self._conn.execute(
            """
            SELECT
                account,
                COUNT(*) AS chats,
                COALESCE(SUM(CASE WHEN is_forum = 1 THEN 1 ELSE 0 END), 0) AS forums,
                COALESCE(SUM(CASE WHEN history_complete = 1 THEN 1 ELSE 0 END), 0) AS history_complete_chats
            FROM chats
            GROUP BY account
            """
        ).fetchall():
            entry = _ensure(str(row["account"]))
            entry["chats"] = int(row["chats"])
            entry["forums"] = int(row["forums"])
            entry["history_complete_chats"] = int(row["history_complete_chats"])

        for table in ("topics", "messages", "contacts", "drafts", "folders"):
            for row in self._conn.execute(
                f"SELECT account, COUNT(*) AS n FROM {table} GROUP BY account"
            ).fetchall():
                entry = _ensure(str(row["account"]))
                entry[table] = int(row["n"])

        return {acc: stats_map[acc] for acc in sorted(stats_map)}

    def per_account_stats(self) -> dict[str, dict[str, Any]]:
        """Return per-account mirror coverage and entity counts."""
        with self._lock:
            return self._per_account_stats_unlocked()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, int] = {}
            for table in (
                "accounts",
                "chats",
                "topics",
                "messages",
                "contacts",
                "drafts",
                "transcripts",
                "folders",
            ):
                row = self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                counts[table] = int(row["n"]) if row is not None else 0

            alias_row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM contacts WHERE alias IS NOT NULL AND alias != ''"
            ).fetchone()
            date_row = self._conn.execute(
                "SELECT MIN(date_utc) AS oldest, MAX(date_utc) AS newest FROM messages WHERE date_utc IS NOT NULL AND date_utc != ''"
            ).fetchone()
            per_account = self._per_account_stats_unlocked()

        size_bytes = 0
        for p in (self._db_path, Path(f"{self._db_path}-wal"), Path(f"{self._db_path}-shm")):
            try:
                if p.exists():
                    size_bytes += p.stat().st_size
            except OSError:
                pass

        return {
            "db_path": str(self._db_path),
            "db_size_bytes": size_bytes,
            "retention_days": self._retention_days,
            **counts,
            "aliases": int(alias_row["n"]) if alias_row is not None else 0,
            "oldest_message_utc": date_row["oldest"] if date_row is not None else None,
            "newest_message_utc": date_row["newest"] if date_row is not None else None,
            "per_account": per_account,
        }
