"""Tests for configuration loading, chat/topic policy, path sandbox, and audit log."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from gramgrep.audit import AuditLogger
from gramgrep.config import ALL_TOOLS, READ_TOOLS, load_config, parse_exposed_tools, parse_tool_prefix
from gramgrep.models import GramgrepError
from gramgrep.security import (
    ChatAccessPolicy,
    PathSandbox,
    require_tool_enabled,
    sanitize_name,
    sanitize_text,
    verify_bearer_token,
)


class TestExposedToolsParsing:
    def test_default_and_all(self) -> None:
        tools, dl, sf = parse_exposed_tools(None)
        assert tools == READ_TOOLS
        assert dl is False
        assert sf is False
        assert parse_exposed_tools("   ") == (READ_TOOLS, False, False)

        tools2, dl2, sf2 = parse_exposed_tools("all")
        assert tools2 == ALL_TOOLS
        assert dl2 is True
        assert sf2 is True

    def test_read_only(self) -> None:
        tools, dl, sf = parse_exposed_tools("read-only")
        assert tools == READ_TOOLS
        assert dl is False
        assert sf is False
        assert "send" not in tools
        assert "draft" not in tools

    def test_legacy_read_only_plus_spec(self) -> None:
        raw = "read-only+download_media,send_file,send_message,save_draft,clear_draft"
        tools, dl, sf = parse_exposed_tools(raw)
        assert tools == READ_TOOLS | {"draft", "send"}
        assert "watch" not in tools
        assert dl is True
        assert sf is True

    def test_legacy_send_message_without_send_file(self) -> None:
        tools, dl, sf = parse_exposed_tools("read-only+send_message,save_draft")
        assert tools == READ_TOOLS | {"send", "draft"}
        assert dl is False
        assert sf is False

    def test_explicit_subset_always_includes_health(self) -> None:
        tools, dl, sf = parse_exposed_tools("chats,messages")
        assert tools == frozenset({"chats", "messages", "health"})
        assert dl is False
        assert sf is False

    def test_accepts_canonical_legacy_tg_prefix_and_custom_prefix(self) -> None:
        tools_new, dl_new, sf_new = parse_exposed_tools("read-only+draft,watch,media,send")
        assert tools_new == READ_TOOLS | {"draft", "watch", "send"}
        assert dl_new is True
        assert sf_new is True

        tools_tg, dl_tg, sf_tg = parse_exposed_tools("read-only+tg_draft,tg_watch,tg_media,tg_send")
        assert tools_tg == READ_TOOLS | {"draft", "watch", "send"}
        assert dl_tg is True
        assert sf_tg is True

        tools_sub, dl_sub, sf_sub = parse_exposed_tools("tg_chats,tg_messages")
        assert tools_sub == frozenset({"chats", "messages", "health"})
        assert dl_sub is False
        assert sf_sub is False

        tools_custom, dl_custom, sf_custom = parse_exposed_tools(
            "read-only+my_draft,my_media", tool_prefix="my_"
        )
        assert tools_custom == READ_TOOLS | {"draft"}
        assert dl_custom is True
        assert sf_custom is False

    def test_tool_prefix_validation(self) -> None:
        assert parse_tool_prefix(None) == ""
        assert parse_tool_prefix("") == ""
        assert parse_tool_prefix("   ") == ""
        assert parse_tool_prefix("tg_") == "tg_"
        assert parse_tool_prefix("custom-1_") == "custom-1_"
        with pytest.raises(ValueError, match="Invalid TG_TOOL_PREFIX"):
            parse_tool_prefix("bad prefix!")
        with pytest.raises(ValueError, match="Invalid TG_TOOL_PREFIX"):
            parse_tool_prefix("a" * 33)

    def test_legacy_get_drafts_and_forward_message_do_not_grant_write_tools(self) -> None:
        tools_drafts, dl1, sf1 = parse_exposed_tools("read-only+get_drafts")
        assert tools_drafts == READ_TOOLS
        assert "draft" not in tools_drafts
        assert dl1 is False
        assert sf1 is False

        tools_fwd, dl2, sf2 = parse_exposed_tools("read-only+forward_message")
        assert tools_fwd == READ_TOOLS
        assert "send" not in tools_fwd
        assert dl2 is False
        assert sf2 is False

        tools_reply, dl3, sf3 = parse_exposed_tools("read-only+reply_to_message")
        assert tools_reply == READ_TOOLS | {"send"}
        assert dl3 is False
        assert sf3 is False


class TestLoadConfig:
    def test_multi_account_discovery_and_expected_usernames(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "TELEGRAM_API_ID=10001",
                    "TELEGRAM_API_HASH=shared_hash",
                    "TELEGRAM_SESSION_NAME_PERSONAL=sessions/personal",
                    "TELEGRAM_EXPECTED_USERNAME_PERSONAL=@Alice_Dev",
                    "TELEGRAM_SESSION_STRING_WORK=1BVtsOH0Bu...",
                    "TELEGRAM_API_ID_WORK=20002",
                    "TELEGRAM_API_HASH_WORK=work_hash",
                    "TELEGRAM_EXPECTED_USERNAME_WORK=work_bot",
                    "TELEGRAM_EXPOSED_TOOLS=read-only+download_media,send_file,send_message,save_draft,clear_draft",
                    "TELEGRAM_ALLOWED_CHAT_IDS=-100123456:42,@team_chat",
                    f"TELEGRAM_ALLOWED_ROOTS={tmp_path / 'root1'},{tmp_path / 'root2'}",
                    "TELEGRAM_DOWNLOAD_SUBDIR=downloads",
                    "TELEGRAM_MCP_HTTP_TOKEN=env_token_from_file",
                    "MCP_HOST=127.0.0.1",
                    "MCP_PORT=8899",
                    "MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*",
                    "MCP_ALLOWED_ORIGINS=http://127.0.0.1:*,http://localhost:*",
                    "TELEGRAM_TRANSCRIBE_OPENAI_API_KEY=sk-test",
                    "TELEGRAM_TRANSCRIBE_OPENAI_URL=https://stt.example/v1/",
                    "TELEGRAM_TRANSCRIBE_OPENAI_MODEL=whisper-large-v3",
                    f"TG_DATA_DIR={tmp_path / 'data'}",
                    "TG_DEFAULT_ACCOUNT=work",
                ]
            ),
            encoding="utf-8",
        )

        # Process environ overrides .env file values.
        cfg = load_config(
            env_file=env_file,
            environ={"TELEGRAM_MCP_HTTP_TOKEN": "override_token"},
        )

        assert [a.label for a in cfg.accounts] == ["personal", "work"]
        assert cfg.default_account == "work"

        acct_map = cfg.account_map()
        personal = acct_map["personal"]
        assert personal.api_id == 10001
        assert personal.api_hash == "shared_hash"
        assert personal.session_path == (tmp_path / "sessions" / "personal")
        assert personal.session_string is None
        assert personal.expected_username == "Alice_Dev"

        work = acct_map["work"]
        assert work.api_id == 20002
        assert work.api_hash == "work_hash"
        assert work.session_string == "1BVtsOH0Bu..."
        assert work.session_path is None
        assert work.expected_username == "work_bot"

        assert cfg.security.exposed_tools == READ_TOOLS | {"draft", "send"}
        assert cfg.tool_prefix == ""
        assert cfg.tool_name("chats") == "chats"
        assert cfg.security.allow_media_download is True
        assert cfg.security.allow_file_send is True
        assert cfg.security.allowed_chat_rules == ("-100123456:42", "@team_chat")
        assert cfg.security.allowed_roots == (
            (tmp_path / "root1").resolve(),
            (tmp_path / "root2").resolve(),
        )
        assert cfg.security.download_subdir == "downloads"
        assert cfg.security.audit_log_path == (tmp_path / "data" / "audit.jsonl").resolve()

        assert cfg.mirror.db_path == (tmp_path / "data" / "mirror.sqlite3").resolve()
        assert cfg.http.http_token == "override_token"
        assert cfg.http.port == 8899
        assert cfg.transcribe.configured is True
        assert cfg.transcribe.api_url == "https://stt.example/v1"
        assert cfg.transcribe.model == "whisper-large-v3"

    def test_single_unlabeled_default_account(self, tmp_path: Path) -> None:
        cfg = load_config(
            environ={
                "TELEGRAM_API_ID": "12345",
                "TELEGRAM_API_HASH": "abc123",
                "TELEGRAM_SESSION_NAME": "my_acct",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_EXPECTED_USERNAME": "@solo_user",
                "TG_DEFAULT_ACCOUNT": "nonexistent",
            }
        )
        assert len(cfg.accounts) == 1
        assert cfg.accounts[0].label == "default"
        assert cfg.accounts[0].session_path == tmp_path.resolve() / "my_acct"
        assert cfg.accounts[0].expected_username == "solo_user"
        assert cfg.default_account == "default"

    def test_missing_accounts_raises(self) -> None:
        with pytest.raises(ValueError, match="No Telegram accounts configured"):
            load_config(environ={"TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": "hash"})

    def test_missing_api_credentials_raises(self) -> None:
        with pytest.raises(ValueError, match="Missing TELEGRAM_API_ID/TELEGRAM_API_HASH"):
            load_config(environ={"TELEGRAM_SESSION_NAME_MAIN": "main"})

    def test_blank_session_vars_ignored_during_discovery(self, tmp_path: Path) -> None:
        cfg = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_SESSION_NAME_MAIN": "main_sess",
                "TELEGRAM_SESSION_STRING_BACKUP": "",
                "TELEGRAM_SESSION_NAME_EMPTY": "   ",
                "TELEGRAM_SESSION_STRING": "",
                "TELEGRAM_SESSION_NAME": "  ",
            }
        )
        assert [a.label for a in cfg.accounts] == ["main"]

    def test_duplicate_session_file_path_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="same Telethon session file"):
            load_config(
                environ={
                    "TELEGRAM_API_ID": "10",
                    "TELEGRAM_API_HASH": "hash",
                    "TELEGRAM_SESSION_DIR": str(tmp_path),
                    "TELEGRAM_SESSION_NAME_A": "shared",
                    "TELEGRAM_SESSION_NAME_B": "shared.session",
                }
            )

        with pytest.raises(ValueError, match="same Telethon session file"):
            load_config(
                environ={
                    "TELEGRAM_API_ID": "10",
                    "TELEGRAM_API_HASH": "hash",
                    "TELEGRAM_SESSION_DIR": str(tmp_path),
                    "TELEGRAM_SESSION_NAME_A": "sub/../shared",
                    "TELEGRAM_SESSION_NAME_B": "shared",
                }
            )

    def test_default_account_priority_prefers_personal_then_default_then_first(self, tmp_path: Path) -> None:
        # 1. Prefers "personal" over earlier accounts when TG_DEFAULT_ACCOUNT is unset.
        cfg_personal = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_SESSION_NAME_AGENCY": "agency_sess",
                "TELEGRAM_SESSION_NAME_PERSONAL": "personal_sess",
                "TELEGRAM_SESSION_NAME_WORK": "work_sess",
            }
        )
        assert [a.label for a in cfg_personal.accounts] == ["agency", "personal", "work"]
        assert cfg_personal.default_account == "personal"

        # 2. Also falls back to "personal" if TG_DEFAULT_ACCOUNT points to an unknown label.
        cfg_invalid = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_SESSION_NAME_AGENCY": "agency_sess",
                "TELEGRAM_SESSION_NAME_PERSONAL": "personal_sess",
                "TG_DEFAULT_ACCOUNT": "ghost",
            }
        )
        assert cfg_invalid.default_account == "personal"

        # 3. Prefers "default" when "personal" is absent.
        cfg_default = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_SESSION_NAME_WORK": "work_sess",
                "TELEGRAM_SESSION_NAME": "unlabeled_sess",
            }
        )
        assert [a.label for a in cfg_default.accounts] == ["work", "default"]
        assert cfg_default.default_account == "default"

        # 4. Falls back to accounts[0].label when neither "personal" nor "default" exists.
        cfg_first = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_SESSION_NAME_AGENCY": "agency_sess",
                "TELEGRAM_SESSION_NAME_WORK": "work_sess",
            }
        )
        assert [a.label for a in cfg_first.accounts] == ["agency", "work"]
        assert cfg_first.default_account == "agency"


class TestChatAccessPolicy:
    @pytest.mark.parametrize("rule", ["-123:", "@test: ", "-123:-5", "-123:0", "@:5", ":7", "123:2147483648"])
    def test_incomplete_scope_never_grants_full_peer(self, rule: str) -> None:
        with pytest.raises(ValueError, match="TELEGRAM_ALLOWED_CHAT_IDS"):
            ChatAccessPolicy([rule])

    def test_disabled_allows_everything(self) -> None:
        policy = ChatAccessPolicy([])
        assert policy.enabled is False
        assert policy.is_chat_allowed(chat_id=-1001) is True
        assert policy.allowed_topics_for(chat_id=-1001) is None
        policy.check_access(chat_id=-1001, topic_id=None)
        policy.check_access(chat_id=-1001, topic_id=999)

    def test_chat_id_and_topic_id_rules(self) -> None:
        policy = ChatAccessPolicy(["-100111", "-100222:10", "-100222:20", "@AllowedGroup", "@ForumGrp:7"])
        assert policy.enabled is True

        # Whole chat allowed
        assert policy.is_chat_allowed(chat_id=-100111) is True
        assert policy.allowed_topics_for(chat_id=-100111) is None
        policy.check_access(chat_id=-100111, topic_id=None)
        policy.check_access(chat_id=-100111, topic_id=555)

        # Topic-scoped numeric chat
        assert policy.is_chat_allowed(chat_id=-100222) is True
        assert policy.allowed_topics_for(chat_id=-100222) == {10, 20}
        policy.check_access(chat_id=-100222, topic_id=10)
        policy.check_access(chat_id=-100222, topic_id=20)

        with pytest.raises(GramgrepError) as exc_missing:
            policy.check_access(chat_id=-100222, topic_id=None)
        assert exc_missing.value.code == "TOPIC_ACCESS_DENIED"
        assert exc_missing.value.detail == {"allowed_topics": [10, 20]}

        with pytest.raises(GramgrepError) as exc_wrong_topic:
            policy.check_access(chat_id=-100222, topic_id=99)
        assert exc_wrong_topic.value.code == "TOPIC_ACCESS_DENIED"

        # Disallowed chat
        assert policy.is_chat_allowed(chat_id=-100999) is False
        with pytest.raises(GramgrepError) as exc_denied:
            policy.check_access(chat_id=-100999)
        assert exc_denied.value.code == "CHAT_ACCESS_DENIED"

        # Case-insensitive username & topic-scoped username
        policy.check_access(username="allowedgroup")
        policy.check_access(username="@FORUMGRP", topic_id=7)
        with pytest.raises(GramgrepError) as exc_user_topic:
            policy.check_access(username="forumgrp", topic_id=8)
        assert exc_user_topic.value.code == "TOPIC_ACCESS_DENIED"

    def test_whole_chat_rule_supersedes_topic_rule(self) -> None:
        policy = ChatAccessPolicy(["-100555:12", "-100555"])
        assert policy.allowed_topics_for(chat_id=-100555) is None
        policy.check_access(chat_id=-100555, topic_id=999)


class TestPathSandbox:
    def test_unconfigured_roots_rejected(self, tmp_path: Path) -> None:
        sandbox = PathSandbox([])
        f = tmp_path / "a.txt"
        f.write_text("hi", encoding="utf-8")

        with pytest.raises(GramgrepError) as exc1:
            sandbox.validate_read_path(f)
        assert exc1.value.code == "FILE_ROOTS_UNCONFIGURED"

        with pytest.raises(GramgrepError) as exc2:
            sandbox.resolve_download_dir()
        assert exc2.value.code == "FILE_ROOTS_UNCONFIGURED"

    def test_valid_read_and_directory_rejected(self, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        good_file = allowed / "report.pdf"
        good_file.write_bytes(b"%PDF-1.4")

        sandbox = PathSandbox([allowed])
        assert sandbox.validate_read_path(good_file) == good_file.resolve()

        with pytest.raises(GramgrepError) as exc_dir:
            sandbox.validate_read_path(allowed)
        assert exc_dir.value.code == "NOT_A_FILE"

    def test_traversal_escape_blocked(self, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        nested = allowed / "sub"
        nested.mkdir(parents=True)
        secret = tmp_path / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")

        sandbox = PathSandbox([allowed])
        traversal_path = nested / ".." / ".." / "secret.txt"
        with pytest.raises(GramgrepError) as exc:
            sandbox.validate_read_path(traversal_path)
        assert exc.value.code == "PATH_OUTSIDE_ROOTS"

    def test_symlink_escape_blocked_on_read_and_download(self, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        outside = tmp_path / "outside"
        allowed.mkdir()
        outside.mkdir()
        secret_file = outside / "credentials.txt"
        secret_file.write_text("secret", encoding="utf-8")

        # Symlink inside allowed root pointing to outside file
        link_file = allowed / "innocent.txt"
        os.symlink(secret_file, link_file)

        # Symlink directory inside allowed root pointing to outside dir
        link_dir = allowed / "escape_dir"
        os.symlink(outside, link_dir)

        sandbox = PathSandbox([allowed])

        with pytest.raises(GramgrepError) as exc_file:
            sandbox.validate_read_path(link_file)
        assert exc_file.value.code == "PATH_OUTSIDE_ROOTS"

        with pytest.raises(GramgrepError) as exc_dir:
            sandbox.resolve_download_dir(subdir="escape_dir")
        assert exc_dir.value.code == "PATH_OUTSIDE_ROOTS"

    def test_download_subdir_traversal_and_valid_creation(self, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        sandbox = PathSandbox([allowed], download_subdir="tg_files")

        with pytest.raises(GramgrepError) as exc:
            sandbox.resolve_download_dir(subdir="../escape")
        assert exc.value.code == "INVALID_SUBDIR"

        target = sandbox.resolve_download_dir(subdir="2026/photos")
        assert target == (allowed / "tg_files" / "2026" / "photos").resolve()
        assert target.is_dir()

    def test_read_path_no_existence_oracle_and_missing_file(self, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        outside = tmp_path / "outside"
        allowed.mkdir()
        outside.mkdir()
        existing_outside = outside / "exists.txt"
        existing_outside.write_text("secret", encoding="utf-8")

        sandbox = PathSandbox([allowed])

        # Existing AND non-existing outside paths must both fail with PATH_OUTSIDE_ROOTS (no oracle).
        with pytest.raises(GramgrepError) as exc_exists:
            sandbox.validate_read_path(existing_outside)
        assert exc_exists.value.code == "PATH_OUTSIDE_ROOTS"

        with pytest.raises(GramgrepError) as exc_missing_outside:
            sandbox.validate_read_path(outside / "does_not_exist.txt")
        assert exc_missing_outside.value.code == "PATH_OUTSIDE_ROOTS"

        # Dangling symlink inside allowed pointing outside must also return PATH_OUTSIDE_ROOTS.
        dangling_escape = allowed / "dangling_out.txt"
        os.symlink(outside / "ghost.txt", dangling_escape)
        with pytest.raises(GramgrepError) as exc_dangling_out:
            sandbox.validate_read_path(dangling_escape)
        assert exc_dangling_out.value.code == "PATH_OUTSIDE_ROOTS"

        # Missing file INSIDE allowed root returns FILE_NOT_FOUND.
        with pytest.raises(GramgrepError) as exc_missing_inside:
            sandbox.validate_read_path(allowed / "missing.txt")
        assert exc_missing_inside.value.code == "FILE_NOT_FOUND"

        # Dangling symlink staying inside allowed root returns FILE_NOT_FOUND.
        dangling_inside = allowed / "dangling_in.txt"
        os.symlink(allowed / "nope.txt", dangling_inside)
        with pytest.raises(GramgrepError) as exc_dangling_in:
            sandbox.validate_read_path(dangling_inside)
        assert exc_dangling_in.value.code == "FILE_NOT_FOUND"

    def test_download_dir_blocks_symlink_escape_to_sibling_allowed_root(self, tmp_path: Path) -> None:
        root1 = tmp_path / "root1"
        root2 = tmp_path / "root2"
        dl_base = root1 / "downloads"
        dl_base.mkdir(parents=True)
        root2.mkdir()

        # Symlink inside download_subdir pointing to sibling allowed root2
        os.symlink(root2, dl_base / "to_root2")
        # Symlink inside download_subdir pointing to parent root1
        os.symlink(root1, dl_base / "to_parent")

        sandbox = PathSandbox([root1, root2], download_subdir="downloads")

        with pytest.raises(GramgrepError) as exc_sibling:
            sandbox.resolve_download_dir(subdir="to_root2")
        assert exc_sibling.value.code == "PATH_OUTSIDE_ROOTS"

        with pytest.raises(GramgrepError) as exc_parent:
            sandbox.resolve_download_dir(subdir="to_parent")
        assert exc_parent.value.code == "PATH_OUTSIDE_ROOTS"

        # download_subdir itself symlinking to sibling allowed root must also be blocked
        os.symlink(root2, root1 / "bad_dl_link")
        sandbox_bad_base = PathSandbox([root1, root2], download_subdir="bad_dl_link")
        with pytest.raises(GramgrepError) as exc_bad_base:
            sandbox_bad_base.resolve_download_dir()
        assert exc_bad_base.value.code == "PATH_OUTSIDE_ROOTS"


class TestSecurityHelpersAndAuditLogger:
    def test_sanitizers(self) -> None:
        dirty = "Hello\x00\u202eWorld\x07\nLine2\tOK"
        assert sanitize_text(dirty) == "HelloWorld\nLine2\tOK"
        assert sanitize_text(None) == ""

        long_name = "Alice\nBob\u2066 " + ("x" * 250)
        cleaned = sanitize_name(long_name)
        assert "\n" not in cleaned
        assert "\u2066" not in cleaned
        assert len(cleaned) == 200

    def test_verify_bearer_token_and_require_tool_enabled(self, tmp_path: Path) -> None:
        assert verify_bearer_token(None, None) is True
        assert verify_bearer_token("abc", "abc") is True
        assert verify_bearer_token("abd", "abc") is False
        assert verify_bearer_token(None, "abc") is False
        assert verify_bearer_token("", "abc") is False

        cfg = load_config(
            environ={
                "TELEGRAM_API_ID": "1",
                "TELEGRAM_API_HASH": "h",
                "TELEGRAM_SESSION_NAME": "s",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "TELEGRAM_EXPOSED_TOOLS": "read-only",
            }
        )
        require_tool_enabled(cfg.security, "chats")
        with pytest.raises(GramgrepError) as exc:
            require_tool_enabled(cfg.security, "send")
        assert exc.value.code == "TOOL_DISABLED"

    def test_audit_logger_jsonl_and_thread_safety(self, tmp_path: Path) -> None:
        log_path = tmp_path / "nested" / "audit.jsonl"
        audit = AuditLogger(log_path)
        assert audit.path == log_path

        audit.log(
            tool="send",
            action="send_message",
            account="personal",
            chat_id=-100123,
            ok=True,
            detail={"msg_id": 55, "has_file": False},
        )
        audit.log(
            tool="draft",
            action="clear",
            account="work",
            chat_id=42,
            ok=False,
            detail={"error": "CHAT_ACCESS_DENIED"},
        )

        # Concurrent writes from multiple threads must remain valid JSON lines.
        def _worker(idx: int) -> None:
            for j in range(10):
                audit.log(
                    tool="send",
                    action="send_message",
                    account="personal",
                    chat_id=idx * 100 + j,
                    ok=True,
                )

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 42

        first = json.loads(lines[0])
        assert first["tool"] == "send"
        assert first["action"] == "send_message"
        assert first["account"] == "personal"
        assert first["chat_id"] == -100123
        assert first["ok"] is True
        assert first["detail"] == {"msg_id": 55, "has_file": False}
        assert "ts" in first

        second = json.loads(lines[1])
        assert second["ok"] is False
        assert second["detail"] == {"error": "CHAT_ACCESS_DENIED"}


def test_webhook_settings_cannot_expand_explicit_exposure():
    cfg = load_config(
        environ={
            "TELEGRAM_SESSION_NAME": "test",
            "TELEGRAM_API_ID": "1",
            "TELEGRAM_API_HASH": "test",
            "TELEGRAM_EXPOSED_TOOLS": "read-only",
            "TG_WEBHOOK_ENABLED": "true",
        }
    )
    assert cfg.security.exposed_tools == READ_TOOLS


async def test_attempt_audit_refuses_symlink_and_redacts_path(tmp_path):
    destination = tmp_path / "secret"
    destination.write_text("unchanged")
    link = tmp_path / "audit"
    link.symlink_to(destination)
    with pytest.raises(GramgrepError) as err:
        await AuditLogger(link).record(tool="send", action="test", account="a", chat_id=1, ok=None)
    assert err.value.code == "AUDIT_UNAVAILABLE" and str(destination) not in str(err.value)
    assert destination.read_text() == "unchanged"


def test_read_only_server_does_not_open_existing_watches(tmp_path):
    from gramgrep.server import build_server

    cfg = load_config(
        environ={
            "TELEGRAM_SESSION_NAME": "test",
            "TELEGRAM_API_ID": "1",
            "TELEGRAM_API_HASH": "test",
            "TG_MIRROR_DB_PATH": str(tmp_path / "mirror.db"),
            "TG_WATCH_DB_PATH": str(tmp_path / "watches.db"),
            "TELEGRAM_EXPOSED_TOOLS": "read-only",
            "TG_WEBHOOK_ENABLED": "true",
        }
    )
    _, ctx = build_server(cfg)
    assert ctx.webhooks is None and not (tmp_path / "watches.db").exists()
    ctx.mirror.close()


def _storage_config(tmp_path, **extra):
    return load_config(
        environ={
            "TELEGRAM_API_ID": "1",
            "TELEGRAM_API_HASH": "test",
            "TELEGRAM_SESSION_DIR": str(tmp_path),
            "TELEGRAM_SESSION_NAME": "main",
            "TG_DATA_DIR": str(tmp_path),
            "TELEGRAM_ALLOWED_ROOTS": str(tmp_path),
            "TELEGRAM_EXPOSED_TOOLS": "all",
            **extra,
        }
    )


@pytest.mark.parametrize(
    "filename", ["watches.sqlite3", "audit.jsonl", "main.session", "main.session-wal", "watches.sqlite3-shm"]
)
def test_storage_collisions_refused_before_any_file_is_created(tmp_path, filename):
    from gramgrep.server import build_server

    config = _storage_config(tmp_path, TG_MIRROR_DB_PATH=str(tmp_path / filename))
    with pytest.raises(ValueError, match="distinct files"):
        build_server(config)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("hardlink", [True, False])
def test_same_state_file_reached_via_another_name_is_still_refused(tmp_path, hardlink):
    from gramgrep.server import build_server

    mirror = tmp_path / "mirror.sqlite3"
    other = tmp_path / "main.session"
    mirror.write_bytes(b"untouched")
    if hardlink:
        other.hardlink_to(mirror)
    else:
        other.symlink_to(mirror)
    with pytest.raises(ValueError, match="distinct files"):
        build_server(_storage_config(tmp_path))
    assert mirror.read_bytes() == b"untouched"


def test_storage_not_transferable_inside_overbroad_root(tmp_path):
    from gramgrep.server import build_server
    from gramgrep.tools.media_tools import _commit_download_safely

    env = tmp_path / "private.env"
    env.write_text("SECRET=secret")
    session = tmp_path / "main.session"
    session.write_bytes(b"private session")
    alias = tmp_path / "user-document"
    alias.hardlink_to(session)
    config = _storage_config(tmp_path, TG_ENV_FILE=str(env))
    _, ctx = build_server(config)
    try:
        if os.name == "posix":
            for name in ("mirror.sqlite3", "watches.sqlite3", "mirror.sqlite3-wal", "watches.sqlite3-shm"):
                assert (tmp_path / name).stat().st_mode & 0o077 == 0
        for path in (
            env,
            session,
            alias,
            tmp_path / "mirror.sqlite3",
            tmp_path / "watches.sqlite3",
            tmp_path / "mirror.sqlite3-wal",
        ):
            with pytest.raises(GramgrepError) as err:
                ctx.sandbox.open_upload(path)
            assert err.value.code == "PROTECTED_FILE"
        data = tmp_path / "normal.txt"
        data.write_bytes(b"safe")
        other = tmp_path / "other.txt"
        other.hardlink_to(data)
        with ctx.sandbox.open_upload(other) as f:
            assert f.read() == b"safe"
        with pytest.raises(GramgrepError) as err:
            _commit_download_safely(data, tmp_path, session.name, ctx.sandbox)
        assert err.value.code == "PROTECTED_FILE" and session.read_bytes() == b"private session"
    finally:
        ctx.webhooks.store.close()
        ctx.mirror.close()


@pytest.mark.parametrize(
    "store,table",
    [("mirror", "sessions"), ("mirror", "watches"), ("watch", "messages"), ("watch", "sessions")],
)
def test_wrong_private_database_is_never_migrated(tmp_path, store, table):
    import sqlite3
    from contextlib import closing

    from gramgrep.mirror import MirrorStore
    from gramgrep.webhooks import WatchStore

    path = tmp_path / "existing.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"CREATE TABLE {table}(secret TEXT)")
        db.execute(f"INSERT INTO {table} VALUES ('private')")
        db.commit()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="different store"):
        (MirrorStore if store == "mirror" else WatchStore)(path)
    assert path.read_bytes() == before


def test_audit_symlink_cannot_be_resolved_away_by_configuration(tmp_path):
    from gramgrep.server import build_server

    private = tmp_path / "other"
    private.write_bytes(b"untouched")
    log = tmp_path / "audit"
    log.symlink_to(private)
    cfg = _storage_config(tmp_path, TG_AUDIT_LOG_PATH=str(log))
    assert cfg.security.audit_log_path == log
    with pytest.raises(ValueError, match="symbolic link"):
        build_server(cfg)
    assert private.read_bytes() == b"untouched"
