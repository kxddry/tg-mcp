"""Unit tests for gramgrep.sql_guard.execute_readonly_sql."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gramgrep.mirror import MirrorStore
from gramgrep.models import GramgrepError
from gramgrep.security import ChatAccessPolicy
from gramgrep.sql_guard import execute_readonly_sql


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "Иван #1 100%" / "mirror.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_account("main", user_id=1, username="ivan", name="Ivan")
        store.upsert_chats(
            "main",
            [
                {
                    "chat_id": 100,
                    "chat_type": "user",
                    "title": "Алексей",
                    "username": "alexey",
                    "last_msg_id": 3,
                    "last_msg_at": "2026-12-14T12:00:00Z",
                }
            ],
        )
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": 100,
                    "msg_id": 1,
                    "sender_id": 200,
                    "sender_name": "Алексей Иванов",
                    "date_utc": "2026-12-14T10:00:00Z",
                    "text": "Привет! Обсудим бюджет и релиз завтра.",
                    "links": ["https://example.org/spec"],
                },
                {
                    "chat_id": 100,
                    "msg_id": 2,
                    "sender_id": 1,
                    "sender_name": "Ivan",
                    "out": True,
                    "date_utc": "2026-12-14T11:00:00Z",
                    "text": "Sounds great, let's check the deployment pipeline.",
                },
                {
                    "chat_id": 100,
                    "msg_id": 3,
                    "sender_id": 200,
                    "sender_name": "Алексей Иванов",
                    "date_utc": "2026-12-14T12:00:00Z",
                    "text": "Договорились, созвон в 15:00 по Москве.",
                },
            ],
        )
    return db_path


def test_select_params_comments_and_semicolon_in_string(seeded_db: Path) -> None:
    res = execute_readonly_sql(
        seeded_db,
        """
        -- leading comment ; ignored
        SELECT msg_id, '; literal ;' AS marker, text
        FROM messages
        WHERE chat_id = ? AND msg_id >= ? /* inline ; comment */
        ORDER BY msg_id; -- trailing comment
        """,
        [100, 2],
    )
    assert res["columns"] == ["msg_id", "marker", "text"]
    assert res["returned"] == 2
    assert res["truncated"] is False
    assert res["rows"][0][0] == 2
    assert res["rows"][0][1] == "; literal ;"

    named = execute_readonly_sql(
        seeded_db,
        "SELECT title FROM chats WHERE account = :acc AND chat_id = :cid",
        {"acc": "main", "cid": 100},
    )
    assert named["rows"] == [["Алексей"]]


def test_fts5_cyrillic_and_english_search_under_authorizer(seeded_db: Path) -> None:
    ru = execute_readonly_sql(
        seeded_db,
        """
        SELECT m.msg_id,
               snippet(messages_fts, 0, '[', ']', '...', 8) AS snip,
               bm25(messages_fts) AS score
        FROM messages_fts
        JOIN messages m ON m.rowid = messages_fts.rowid
        WHERE messages_fts MATCH ?
        ORDER BY rank
        """,
        ["бюджет"],
    )
    assert ru["returned"] == 1
    assert ru["truncated"] is False
    assert ru["rows"][0][0] == 1
    assert "[бюджет]" in ru["rows"][0][1]

    # Prefix & sender_name Cyrillic search
    prefix = execute_readonly_sql(
        seeded_db,
        """
        SELECT m.msg_id
        FROM messages_fts
        JOIN messages m ON m.rowid = messages_fts.rowid
        WHERE messages_fts MATCH 'sender_name:алексей AND созв*'
        """,
    )
    assert prefix["rows"] == [[3]]

    # English + json_each
    en = execute_readonly_sql(
        seeded_db,
        """
        SELECT m.msg_id, j.value
        FROM messages m, json_each(m.links_json) j
        WHERE m.links_json IS NOT NULL
        """,
    )
    assert en["rows"] == [[1, "https://example.org/spec"]]


def test_allowlist_policy_refuses_sql(seeded_db: Path) -> None:
    active_policy = ChatAccessPolicy(["100"])
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, "SELECT 1", policy=active_policy)
    assert exc_info.value.code == "SQL_DISABLED_WITH_CHAT_ALLOWLIST"

    # Also support SPEC.md keyword name allowed_chat_policy
    with pytest.raises(GramgrepError) as exc_info2:
        execute_readonly_sql(seeded_db, "SELECT 1", allowed_chat_policy=active_policy)
    assert exc_info2.value.code == "SQL_DISABLED_WITH_CHAT_ALLOWLIST"

    # Disabled policy allows SQL
    open_policy = ChatAccessPolicy([])
    res = execute_readonly_sql(seeded_db, "SELECT 1 AS ok", policy=open_policy)
    assert res["rows"] == [[1]]


@pytest.mark.parametrize(
    "attack_sql",
    [
        "INSERT INTO sync_state VALUES ('k', 'v', 't')",
        "UPDATE messages SET text = 'pwned'",
        "DELETE FROM messages",
        "DROP TABLE messages",
        "CREATE TABLE evil(x INT)",
        "ALTER TABLE messages ADD COLUMN evil TEXT",
        "ATTACH DATABASE ':memory:' AS aux",
        "DETACH DATABASE main",
        "PRAGMA query_only = OFF",
        "PRAGMA table_info(messages)",
        "PRAGMA table_xinfo(messages)",
        "PRAGMA data_version",
        "VACUUM",
        "ANALYZE",
        "REINDEX",
        "BEGIN TRANSACTION",
        "SAVEPOINT sp1",
        "SELECT * FROM pragma_database_list",
        "SELECT * FROM pragma_compile_options",
        "SELECT * FROM pragma_data_version",
        "WITH cte AS (SELECT 1) DELETE FROM messages",
        "WITH cte AS (SELECT 1) INSERT INTO sync_state VALUES ('a', 'b', 'c')",
    ],
)
def test_authorizer_blocks_mutations_and_pragmas(seeded_db: Path, attack_sql: str) -> None:
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, attack_sql)
    assert exc_info.value.code == "SQL_FORBIDDEN"

    # Verify DB remains intact
    check = execute_readonly_sql(seeded_db, "SELECT COUNT(*) FROM messages")
    assert check["rows"] == [[3]]


@pytest.mark.parametrize(
    "multi_sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE messages",
        "SELECT 1; /* comment */ SELECT 2",
        "SELECT 1;;",
    ],
)
def test_rejects_multi_statement_sql(seeded_db: Path, multi_sql: str) -> None:
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, multi_sql)
    assert exc_info.value.code == "SQL_MULTI_STATEMENT"


@pytest.mark.parametrize("empty_sql", ["", "   \n\t ", "-- only a comment", "/* only block */", ";"])
def test_rejects_empty_sql(seeded_db: Path, empty_sql: str) -> None:
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, empty_sql)
    assert exc_info.value.code == "SQL_INVALID"


def test_recursive_cte_dos_hits_step_limit(seeded_db: Path) -> None:
    dos_sql = """
    WITH RECURSIVE cnt(x) AS (
        SELECT 1
        UNION ALL
        SELECT x + 1 FROM cnt
    )
    SELECT SUM(x) FROM cnt
    """
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, dos_sql, step_limit=5_000)
    assert exc_info.value.code == "SQL_STEP_LIMIT"


def test_row_and_byte_truncation(tmp_path: Path) -> None:
    db_path = tmp_path / "bulk.sqlite3"
    with MirrorStore(db_path) as store:
        store.upsert_messages(
            "main",
            [
                {
                    "chat_id": 1,
                    "msg_id": i,
                    "date_utc": "2026-12-14T10:00:00Z",
                    "text": f"Строка номер {i:03d} " + ("я" * 80),
                }
                for i in range(1, 26)
            ],
        )

    # Exact row count -> truncated=False
    exact = execute_readonly_sql(db_path, "SELECT msg_id FROM messages ORDER BY msg_id", max_rows=25)
    assert exact["returned"] == 25
    assert exact["truncated"] is False

    # Row cap cut -> truncated=True
    row_cut = execute_readonly_sql(db_path, "SELECT msg_id FROM messages ORDER BY msg_id", max_rows=10)
    assert row_cut["returned"] == 10
    assert row_cut["truncated"] is True

    # UTF-8 byte budget cut -> truncated=True and serialized output <= max_bytes
    byte_limit = 900
    byte_cut = execute_readonly_sql(
        db_path,
        "SELECT msg_id, text FROM messages ORDER BY msg_id",
        max_rows=200,
        max_bytes=byte_limit,
    )
    assert byte_cut["truncated"] is True
    assert 0 < byte_cut["returned"] < 25
    encoded_len = len(json.dumps(byte_cut, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert encoded_len <= byte_limit


def test_blob_values_and_missing_db(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent.sqlite3"
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(missing, "SELECT 1")
    assert exc_info.value.code == "MIRROR_UNAVAILABLE"

    db_path = tmp_path / "blob.sqlite3"
    with MirrorStore(db_path):
        pass
    res = execute_readonly_sql(db_path, "SELECT X'DEADBEEF' AS raw_bytes")
    assert res["returned"] == 1
    assert isinstance(res["rows"][0][0], str)
    json.dumps(res)  # Must be JSON-serializable


@pytest.mark.parametrize(
    "dos_sql",
    [
        "SELECT zeroblob(50000000)",
        "SELECT ZEROBLOB(16)",
        "SELECT randomblob(50000000)",
        "SELECT RandomBlob(16)",
    ],
)
def test_authorizer_blocks_zeroblob_and_randomblob(seeded_db: Path, dos_sql: str) -> None:
    with pytest.raises(GramgrepError) as exc_info:
        execute_readonly_sql(seeded_db, dos_sql)
    assert exc_info.value.code == "SQL_FORBIDDEN"


def test_sqlite_memory_dos_printf_string_doubling_and_like_limits(seeded_db: Path) -> None:
    # SQLite versions differ on oversized printf results: SQL error or NULL.
    # Measure inside SQLite so the response size cap cannot hide an oversized allocation.
    try:
        result = execute_readonly_sql(seeded_db, "SELECT length(printf('%5000000c', 'a'))")
    except GramgrepError as exc:
        assert exc.code == "SQL_ERROR"
    else:
        assert result["rows"] == [[None]]

    # Recursive string doubling (execute-time aggregation) fails cleanly via SQLITE_LIMIT_LENGTH
    doubling_agg = """
    WITH RECURSIVE s(x) AS (
        SELECT 'aaaaaaaa'
        UNION ALL
        SELECT x || x FROM s
    )
    SELECT MAX(length(x)) FROM s
    """
    with pytest.raises(GramgrepError) as exc_double_agg:
        execute_readonly_sql(seeded_db, doubling_agg)
    assert exc_double_agg.value.code == "SQL_ERROR"

    # Recursive string doubling (fetchone-time streaming) also fails cleanly with GramgrepError
    doubling_stream = """
    WITH RECURSIVE s(x) AS (
        SELECT 'aaaaaaaa'
        UNION ALL
        SELECT x || x FROM s
    )
    SELECT length(x) FROM s
    """
    with pytest.raises(GramgrepError) as exc_double_stream:
        execute_readonly_sql(seeded_db, doubling_stream)
    assert exc_double_stream.value.code == "SQL_ERROR"

    # LIKE pattern exceeding SQLITE_LIMIT_LIKE_PATTERN_LENGTH (512) fails cleanly
    huge_pattern = "a" * 600
    with pytest.raises(GramgrepError) as exc_like:
        execute_readonly_sql(seeded_db, "SELECT 'abc' LIKE ?", [huge_pattern])
    assert exc_like.value.code == "SQL_ERROR"


def test_pragma_table_info_and_xinfo_allowed_while_sensitive_pragmas_blocked(
    seeded_db: Path,
) -> None:
    info = execute_readonly_sql(seeded_db, "SELECT name, type FROM pragma_table_info('messages')")
    col_names = [row[0] for row in info["rows"]]
    assert "msg_id" in col_names
    assert "grouped_id" in col_names
    assert "forwarded_from_json" in col_names

    info_param = execute_readonly_sql(
        seeded_db,
        "SELECT name FROM pragma_table_info(?)",
        ["chats"],
    )
    chat_cols = [row[0] for row in info_param["rows"]]
    assert "synced_messages_count" in chat_cols
    assert "raw_dialog_unread_count" in chat_cols

    xinfo = execute_readonly_sql(
        seeded_db,
        "SELECT name, hidden FROM pragma_table_xinfo('topics')",
    )
    topic_cols = [row[0] for row in xinfo["rows"]]
    assert "top_message_id" in topic_cols
    assert "last_activity_utc" in topic_cols

    # Sensitive pragma virtual tables remain strictly blocked
    for forbidden in (
        "SELECT * FROM pragma_database_list",
        "SELECT * FROM pragma_compile_options",
        "PRAGMA table_info(messages)",
        "PRAGMA table_xinfo(messages)",
    ):
        with pytest.raises(GramgrepError) as exc_info:
            execute_readonly_sql(seeded_db, forbidden)
        assert exc_info.value.code == "SQL_FORBIDDEN"


def test_fts5_syntax_error_includes_quoting_hint(seeded_db: Path) -> None:
    expected_hint = (
        "Hint: wrap FTS5 terms containing -, @, :, / or + in double quotes (e.g. MATCH '\"gramgrep\"')."
    )

    # Unquoted hyphen triggers "no such column: mcp" on an FTS query -> includes hint
    with pytest.raises(GramgrepError) as exc_hyphen:
        execute_readonly_sql(
            seeded_db,
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'gramgrep-mcp'",
        )
    assert exc_hyphen.value.code == "SQL_ERROR"
    assert expected_hint in exc_hyphen.value.message

    # Unquoted @ triggers "fts5: syntax error" -> includes hint
    with pytest.raises(GramgrepError) as exc_at:
        execute_readonly_sql(
            seeded_db,
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?",
            ["@alexey"],
        )
    assert exc_at.value.code == "SQL_ERROR"
    assert expected_hint in exc_at.value.message

    # transcripts_fts query with slash -> includes hint
    with pytest.raises(GramgrepError) as exc_tr:
        execute_readonly_sql(
            seeded_db,
            "SELECT rowid FROM transcripts_fts WHERE transcripts_fts MATCH 'a/b'",
        )
    assert exc_tr.value.code == "SQL_ERROR"
    assert expected_hint in exc_tr.value.message

    # Non-FTS query with "no such column" must NOT add the FTS5 hint
    with pytest.raises(GramgrepError) as exc_plain:
        execute_readonly_sql(seeded_db, "SELECT nonexistent_column FROM messages")
    assert exc_plain.value.code == "SQL_ERROR"
    assert expected_hint not in exc_plain.value.message
