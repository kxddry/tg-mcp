"""Comprehensive tests for gramgrep zero-friction CLI subcommands (init/auth, doctor, config, serve)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values
from telethon.errors import SessionPasswordNeededError

import gramgrep.cli as cli_mod
import gramgrep.cli_wizard as wizard_mod
from gramgrep.cli_wizard import (
    SUPPORTED_CLIENTS,
    TOKEN_PLACEHOLDER,
    render_client_config,
    run_config_cli,
    run_doctor,
    run_doctor_cli,
    run_init,
    run_init_cli,
    sanitize_account_label,
)
from gramgrep.config import AccountConfig, load_config


class _FakeUser:
    def __init__(
        self,
        *,
        user_id: int = 1001,
        username: str | None = "alice",
        first_name: str = "Alice",
        last_name: str = "Smith",
    ) -> None:
        self.id = user_id
        self.username = username
        self.first_name = first_name
        self.last_name = last_name
        self.premium = False


class _FakeSentCode:
    def __init__(self, phone_code_hash: str = "hash_abc123") -> None:
        self.phone_code_hash = phone_code_hash


class _FakeQRLogin:
    def __init__(
        self,
        *,
        url: str = "tg://login?token=fake_qr_token_123",
        require_2fa: bool = False,
        timeout_once: bool = False,
    ) -> None:
        self.url = url
        self._require_2fa = require_2fa
        self._timeout_once = timeout_once
        self.recreate_calls = 0
        self.wait_calls = 0

    async def wait(self, timeout: float | None = None) -> None:
        self.wait_calls += 1
        if self._timeout_once and self.wait_calls == 1:
            raise TimeoutError("QR expired")
        if self._require_2fa:
            raise SessionPasswordNeededError(request=None)

    async def recreate(self) -> None:
        self.recreate_calls += 1
        self.url = f"tg://login?token=refreshed_token_{self.recreate_calls}"


class _FakeInitClient:
    """Telethon-compatible fake client for testing `gramgrep init` / `auth`."""

    def __init__(
        self,
        session_stem: str,
        api_id: int,
        api_hash: str,
        *,
        already_authorized: bool = False,
        require_2fa: bool = False,
        qr_timeout_once: bool = False,
        user: _FakeUser | None = None,
        create_session_file: bool = True,
    ) -> None:
        self.session_stem = session_stem
        self.api_id = api_id
        self.api_hash = api_hash
        self._authorized = already_authorized
        self._require_2fa = require_2fa
        self._qr_timeout_once = qr_timeout_once
        self._user = user or _FakeUser()
        self._create_session_file = create_session_file

        self.connected = False
        self.disconnected = False
        self.sent_phones: list[str] = []
        self.sign_in_calls: list[dict[str, Any]] = []
        self.qr_login_obj: _FakeQRLogin | None = None

    async def connect(self) -> None:
        self.connected = True
        if self._create_session_file:
            session_file = Path(f"{self.session_stem}.session")
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_bytes(b"SQLite format 3\x00fake-session")
            if os.name == "posix":
                # Simulate default permissive umask (0644) to verify wizard tightens to 0600.
                os.chmod(session_file, 0o644)

    async def disconnect(self) -> None:
        self.connected = False
        self.disconnected = True

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def send_code_request(self, phone: str) -> _FakeSentCode:
        self.sent_phones.append(phone)
        return _FakeSentCode("code_hash_xyz")

    async def sign_in(
        self,
        phone: str | None = None,
        code: str | None = None,
        *,
        password: str | None = None,
        phone_code_hash: str | None = None,
    ) -> _FakeUser:
        self.sign_in_calls.append(
            {
                "phone": phone,
                "code": code,
                "password": password,
                "phone_code_hash": phone_code_hash,
            }
        )
        if password is not None:
            self._authorized = True
            return self._user
        if self._require_2fa:
            raise SessionPasswordNeededError(request=None)
        self._authorized = True
        return self._user

    async def qr_login(self) -> _FakeQRLogin:
        self.qr_login_obj = _FakeQRLogin(
            require_2fa=self._require_2fa,
            timeout_once=self._qr_timeout_once,
        )
        return self.qr_login_obj

    async def get_me(self) -> _FakeUser:
        return self._user


def _make_inputs(answers: list[str]):
    it = iter(answers)

    def _input(_prompt: str) -> str:
        return next(it)

    return _input


def _create_valid_sqlite_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. `gramgrep init` / `gramgrep auth`
# ---------------------------------------------------------------------------


class TestInitWizard:
    def test_sanitize_account_label(self) -> None:
        assert sanitize_account_label("personal") == "personal"
        assert sanitize_account_label("  Work-Team 2! ") == "work_team_2"
        assert sanitize_account_label("Agency__Ops") == "agency_ops"
        with pytest.raises(ValueError, match="Invalid account label"):
            sanitize_account_label("   !!! ---   ")

    async def test_init_phone_with_http_token_and_0600_perms(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        printed: list[str] = []
        created_clients: list[_FakeInitClient] = []

        def _factory(session_stem: str, api_id: int, api_hash: str) -> _FakeInitClient:
            c = _FakeInitClient(session_stem, api_id, api_hash)
            created_clients.append(c)
            return c

        # Prompts: account label (default personal), API ID, method (phone), phone, enable HTTP (y)
        inputs = _make_inputs(["", "123456", "phone", "+15551234567", "y"])
        secrets_in = _make_inputs(["abcdef1234567890", "123-45"])

        result = await run_init(
            env_file=env_path,
            input_fn=inputs,
            secret_fn=secrets_in,
            print_fn=printed.append,
            client_factory=_factory,
            environ={},
        )

        assert result.account == "personal"
        assert result.method == "phone"
        assert result.user_id == 1001
        assert result.username == "alice"
        assert result.http_token_generated is True
        assert result.env_file == env_path.resolve()
        assert result.session_file == (tmp_path / "personal.session").resolve()

        # Verify client auth calls and cleanup
        assert len(created_clients) == 1
        client = created_clients[0]
        assert client.sent_phones == ["+15551234567"]
        assert client.sign_in_calls == [
            {
                "phone": "+15551234567",
                "code": "12345",
                "password": None,
                "phone_code_hash": "code_hash_xyz",
            }
        ]
        assert client.disconnected is True

        # Verify POSIX 0600 permissions on both .env and .session
        if os.name == "posix":
            assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(result.session_file.stat().st_mode) == 0o600

        # Verify .env contents and load_config compatibility
        env_vals = dotenv_values(env_path)
        assert env_vals["TELEGRAM_API_ID"] == "123456"
        assert env_vals["TELEGRAM_API_HASH"] == "abcdef1234567890"
        assert env_vals["TELEGRAM_SESSION_NAME_PERSONAL"] == "personal"
        assert env_vals["TG_DEFAULT_ACCOUNT"] == "personal"
        assert env_vals["TG_DATA_DIR"] == str(tmp_path / "data")
        assert env_vals["MCP_TRANSPORT"] == "http"
        token = env_vals["TELEGRAM_MCP_HTTP_TOKEN"]
        assert token is not None and len(token) >= 32

        # Token must NOT be echoed to stdout; guidance & next steps MUST be shown
        out_text = "\n".join(printed)
        assert "https://my.telegram.org/apps" in out_text
        assert "gramgrep doctor" in out_text
        assert "gramgrep config" in out_text
        assert token not in out_text

        # Generated .env loads cleanly with load_config
        cfg = load_config(env_file=env_path, environ={})
        assert cfg.default_account == "personal"
        assert [a.label for a in cfg.accounts] == ["personal"]
        assert cfg.http.http_token == token

    async def test_init_phone_with_2fa_password(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        printed: list[str] = []
        created_clients: list[_FakeInitClient] = []

        def _factory(session_stem: str, api_id: int, api_hash: str) -> _FakeInitClient:
            c = _FakeInitClient(session_stem, api_id, api_hash, require_2fa=True)
            created_clients.append(c)
            return c

        # Account & method passed via flags; prompts: API ID, phone, enable HTTP (n)
        inputs = _make_inputs(["654321", "+15559990000", "n"])
        # Secrets: API hash, code, then 2FA password
        secrets_in = _make_inputs(["hash_value_2fa", "98765", "my-cloud-2fa-pass"])

        result = await run_init(
            env_file=env_path,
            account="personal",
            method="phone",
            input_fn=inputs,
            secret_fn=secrets_in,
            print_fn=printed.append,
            client_factory=_factory,
            environ={},
        )

        assert result.http_token_generated is False
        assert len(created_clients[0].sign_in_calls) == 2
        assert created_clients[0].sign_in_calls[1]["password"] == "my-cloud-2fa-pass"
        env_vals = dotenv_values(env_path)
        assert "TELEGRAM_MCP_HTTP_TOKEN" not in env_vals

    async def test_init_qr_login_with_retry_and_2fa(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        printed: list[str] = []
        created_clients: list[_FakeInitClient] = []

        def _factory(session_stem: str, api_id: int, api_hash: str) -> _FakeInitClient:
            c = _FakeInitClient(
                session_stem,
                api_id,
                api_hash,
                require_2fa=True,
                qr_timeout_once=True,
                user=_FakeUser(user_id=2002, username="bob", first_name="Bob", last_name=""),
            )
            created_clients.append(c)
            return c

        # Prompts: API ID, retry after timeout (y), enable HTTP (n)
        inputs = _make_inputs(["777888", "y", "n"])
        # Secrets: API Hash, 2FA password after QR scan
        secrets_in = _make_inputs(["qr_api_hash_value", "qr-2fa-secret"])

        result = await run_init(
            env_file=env_path,
            account="qr_acc",
            method="qr",
            input_fn=inputs,
            secret_fn=secrets_in,
            print_fn=printed.append,
            client_factory=_factory,
            environ={},
            qr_timeout_sec=5.0,
        )

        assert result.account == "qr_acc"
        assert result.method == "qr"
        assert result.username == "bob"
        qr_obj = created_clients[0].qr_login_obj
        assert qr_obj is not None
        assert qr_obj.recreate_calls == 1
        assert qr_obj.wait_calls == 2
        assert created_clients[0].sign_in_calls == [
            {"phone": None, "code": None, "password": "qr-2fa-secret", "phone_code_hash": None}
        ]
        out_text = "\n".join(printed)
        assert "tg://login" not in out_text
        grids = [item for item in printed if "█" in item]
        assert len(grids) == 2 and grids[0] != grids[1]

    async def test_init_multi_account_preserves_comments_and_existing_accounts(
        self,
        tmp_path: Path,
    ) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text(
            "# Custom header comment\n"
            "TELEGRAM_API_ID=111222\n"
            "TELEGRAM_API_HASH=shared_hash_000111\n"
            "# Primary personal account\n"
            "TELEGRAM_SESSION_NAME_PERSONAL=personal\n"
            "TG_DEFAULT_ACCOUNT=personal\n"
            "TELEGRAM_EXPOSED_TOOLS=read-only\n"
            "TELEGRAM_MCP_HTTP_TOKEN=existing-token-keep-me\n",
            encoding="utf-8",
        )
        if os.name == "posix":
            os.chmod(env_path, 0o644)

        printed: list[str] = []

        def _factory(session_stem: str, api_id: int, api_hash: str) -> _FakeInitClient:
            return _FakeInitClient(
                session_stem,
                api_id,
                api_hash,
                user=_FakeUser(user_id=3003, username="workbot", first_name="Work", last_name="Acct"),
            )

        # Press Enter for API ID & Hash to reuse existing defaults; no HTTP prompt since token already set.
        inputs = _make_inputs(["", "+15550001111"])
        secrets_in = _make_inputs(["", "54321"])

        result = await run_init(
            env_file=env_path,
            account="Work-Team!",
            method="phone",
            input_fn=inputs,
            secret_fn=secrets_in,
            print_fn=printed.append,
            client_factory=_factory,
            environ={},
        )

        assert result.account == "work_team"
        assert result.session_file == (tmp_path / "work_team.session").resolve()

        raw_text = env_path.read_text(encoding="utf-8")
        assert "# Custom header comment" in raw_text
        assert "# Primary personal account" in raw_text

        env_vals = dotenv_values(env_path)
        assert env_vals["TELEGRAM_API_ID"] == "111222"
        assert env_vals["TELEGRAM_API_HASH"] == "shared_hash_000111"
        assert env_vals["TELEGRAM_SESSION_NAME_PERSONAL"] == "personal"
        assert env_vals["TELEGRAM_SESSION_NAME_WORK_TEAM"] == "work_team"
        assert env_vals["TG_DEFAULT_ACCOUNT"] == "personal"
        assert env_vals["TELEGRAM_EXPOSED_TOOLS"] == "read-only"
        assert env_vals["TELEGRAM_MCP_HTTP_TOKEN"] == "existing-token-keep-me"

        if os.name == "posix":
            assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(result.session_file.stat().st_mode) == 0o600

        cfg = load_config(env_file=env_path, environ={})
        assert [a.label for a in cfg.accounts] == ["personal", "work_team"]
        assert cfg.default_account == "personal"

    async def test_init_second_account_with_different_api_creds_scopes_keys(
        self,
        tmp_path: Path,
    ) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text(
            "TELEGRAM_API_ID=111222\n"
            "TELEGRAM_API_HASH=first_hash\n"
            "TELEGRAM_SESSION_NAME_PERSONAL=personal\n"
            "TG_DEFAULT_ACCOUNT=personal\n"
            "TELEGRAM_MCP_HTTP_TOKEN=tok\n",
            encoding="utf-8",
        )

        inputs = _make_inputs(["999888", "+15552223333"])
        secrets_in = _make_inputs(["second_account_hash", "11111"])

        await run_init(
            env_file=env_path,
            account="agency",
            method="phone",
            input_fn=inputs,
            secret_fn=secrets_in,
            print_fn=lambda _: None,
            client_factory=lambda s, i, h: _FakeInitClient(s, i, h),
            environ={},
        )

        cfg = load_config(env_file=env_path, environ={})
        acc_map = cfg.account_map()
        assert acc_map["personal"].api_id == 111222
        assert acc_map["personal"].api_hash == "first_hash"
        assert acc_map["agency"].api_id == 999888
        assert acc_map["agency"].api_hash == "second_account_hash"

    async def test_init_non_interactive_with_env_creds_and_session_dir(self, tmp_path: Path) -> None:
        env_path = tmp_path / "Личные данные" / ".env"
        sess_dir = tmp_path / "Maya's sessions"
        proc_env = {
            "TELEGRAM_API_ID": "424242",
            "TELEGRAM_API_HASH": "non_interactive_hash",
            "TELEGRAM_PHONE": "+15558889999",
            "TELEGRAM_CODE": "77777",
        }

        result = await run_init(
            env_file=env_path,
            session_dir=sess_dir,
            account="ci_bot",
            method="phone",
            non_interactive=True,
            print_fn=lambda _: None,
            client_factory=lambda s, i, h: _FakeInitClient(s, i, h),
            environ=proc_env,
        )

        assert result.account == "ci_bot"
        assert result.session_file == (sess_dir / "ci_bot.session").resolve()
        env_vals = dotenv_values(env_path)
        assert env_vals["TELEGRAM_SESSION_DIR"] == str(sess_dir.resolve())
        assert env_vals["TELEGRAM_SESSION_NAME_CI_BOT"] == "ci_bot"
        assert env_vals["TG_DATA_DIR"] == str(env_path.parent.resolve() / "data")
        if os.name == "posix":
            assert stat.S_IMODE(env_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(sess_dir.stat().st_mode) == 0o700

    def test_init_cli_non_interactive_missing_creds_returns_1(self, tmp_path: Path) -> None:
        printed: list[str] = []
        rc = run_init_cli(
            ["--env-file", str(tmp_path / ".env"), "--non-interactive"],
            print_fn=printed.append,
            environ={},
        )
        assert rc == 1
        assert any("Missing TELEGRAM_API_ID" in line for line in printed)

    async def test_init_default_label_writes_unlabeled_key(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        await run_init(
            env_file=env_path,
            account="default",
            method="phone",
            non_interactive=True,
            print_fn=lambda _: None,
            client_factory=lambda s, i, h: _FakeInitClient(s, i, h, already_authorized=True),
            environ={"TELEGRAM_API_ID": "100", "TELEGRAM_API_HASH": "h100"},
        )
        env_vals = dotenv_values(env_path)
        assert env_vals["TELEGRAM_SESSION_NAME"] == "default"
        cfg = load_config(env_file=env_path, environ={})
        assert [a.label for a in cfg.accounts] == ["default"]


# ---------------------------------------------------------------------------
# 2. `gramgrep doctor`
# ---------------------------------------------------------------------------


class _FakePoolClient:
    """Fake Telethon client compatible with ClientPool for direct doctor probe tests."""

    def __init__(
        self,
        *,
        authorized: bool = True,
        user: _FakeUser | None = None,
    ) -> None:
        self._authorized = authorized
        self._user = user or _FakeUser()
        self._connected = False
        self.disconnected = False

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self.disconnected = True

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def get_me(self) -> _FakeUser:
        return self._user


def _setup_healthy_env(tmp_path: Path, *, permissive: bool = False) -> tuple[Path, Path, Path, Path]:
    env_path = tmp_path / ".env"
    session_file = tmp_path / "personal.session"
    data_dir = tmp_path / "data"
    mirror_db = data_dir / "mirror.sqlite3"
    watch_db = data_dir / "watches.sqlite3"

    session_file.write_bytes(b"fake-session-data")
    _create_valid_sqlite_db(mirror_db)
    _create_valid_sqlite_db(watch_db)

    env_path.write_text(
        "TELEGRAM_API_ID=12345\n"
        "TELEGRAM_API_HASH=secret_api_hash_never_leak\n"
        "TELEGRAM_SESSION_NAME_PERSONAL=personal\n"
        "TG_DEFAULT_ACCOUNT=personal\n"
        f"TG_DATA_DIR={data_dir}\n"
        "TELEGRAM_MCP_HTTP_TOKEN=secret_http_token_never_leak\n"
        "TELEGRAM_TRANSCRIBE_OPENAI_API_KEY=sk-secret-stt-never-leak\n",
        encoding="utf-8",
    )
    if os.name == "posix":
        mode = 0o644 if permissive else 0o600
        os.chmod(env_path, mode)
        os.chmod(session_file, mode)
    return env_path, session_file, mirror_db, watch_db


class TestDoctor:
    async def test_doctor_offline_pass(self, tmp_path: Path) -> None:
        config = tmp_path / "Иван 100%#1"
        config.mkdir()
        env_path, _, _, _ = _setup_healthy_env(config, permissive=False)

        report = await run_doctor(
            env_file=env_path,
            offline=True,
            environ={},
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"ffmpeg", "ffprobe"} else None,
        )

        assert report.ok is True
        assert report.status == "PASS"
        assert report.exit_code == 0

        by_name = {c.name: c for c in report.checks}
        assert by_name["python"].status == "PASS"
        assert by_name["packages"].status == "PASS"
        assert by_name["env_file"].status == "PASS"
        assert by_name["config"].status == "PASS"
        assert by_name["sessions"].status == "PASS"
        assert by_name["mirror_db"].status == "PASS"
        assert by_name["watch_db"].status == "PASS"
        assert by_name["ffmpeg"].status == by_name["ffprobe"].status == "PASS"
        assert by_name["transcribe"].status == "PASS"
        assert by_name["connectivity"].status == "PASS"
        assert "offline" in by_name["connectivity"].summary.lower()

    async def test_doctor_checks_state_identity_without_changing_files(self, tmp_path: Path) -> None:
        env, _, mirror, _ = _setup_healthy_env(tmp_path, permissive=False)
        db = sqlite3.connect(mirror)
        try:
            db.execute("CREATE TABLE watches(secret TEXT)")
            db.commit()
        finally:
            db.close()
        before = mirror.read_bytes()
        report = await run_doctor(env_file=env, offline=True, environ={})
        checks = {c.name: c for c in report.checks}
        assert checks["mirror_db"].status == "FAIL" and "different store" in checks["mirror_db"].summary
        assert checks["packages"].details["versions"]["defusedxml"]
        report = await run_doctor(env_file=env, offline=True, environ={"TG_WATCH_DB_PATH": str(mirror)})
        assert any(
            c.name == "config" and c.status == "FAIL" and "distinct files" in c.summary for c in report.checks
        )
        assert mirror.read_bytes() == before

    async def test_doctor_offline_warn_on_permissive_perms_and_missing_optional_tools(
        self,
        tmp_path: Path,
    ) -> None:
        env_path = tmp_path / ".env"
        session_file = tmp_path / "personal.session"
        session_file.write_bytes(b"fake")
        env_path.write_text(
            "TELEGRAM_API_ID=12345\n"
            "TELEGRAM_API_HASH=hash123\n"
            "TELEGRAM_SESSION_NAME_PERSONAL=personal\n"
            f"TG_DATA_DIR={tmp_path / 'data'}\n",
            encoding="utf-8",
        )
        if os.name == "posix":
            os.chmod(env_path, 0o644)
            os.chmod(session_file, 0o644)

        report = await run_doctor(
            env_file=env_path,
            offline=True,
            environ={},
            which_fn=lambda _: None,
        )

        # Warnings keep exit_code == 0
        assert report.ok is True
        assert report.status == "WARN"
        assert report.exit_code == 0

        by_name = {c.name: c for c in report.checks}
        if os.name == "posix":
            assert by_name["env_file"].status == "WARN"
            assert "chmod 600" in by_name["env_file"].summary
            assert by_name["sessions"].status == "WARN"
            assert "chmod 600" in by_name["sessions"].summary
        assert by_name["ffmpeg"].status == by_name["ffprobe"].status == "WARN"
        assert by_name["transcribe"].status == "WARN"

    async def test_doctor_offline_fail_missing_session_and_corrupt_db(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        corrupt_db = data_dir / "mirror.sqlite3"
        corrupt_db.write_bytes(b"not a valid sqlite database at all!!!")

        env_path.write_text(
            "TELEGRAM_API_ID=12345\n"
            "TELEGRAM_API_HASH=hash123\n"
            "TELEGRAM_SESSION_NAME_PERSONAL=missing_sess\n"
            f"TG_DATA_DIR={data_dir}\n",
            encoding="utf-8",
        )
        if os.name == "posix":
            os.chmod(env_path, 0o600)

        report = await run_doctor(
            env_file=env_path,
            offline=True,
            environ={},
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert report.ok is False
        assert report.status == "FAIL"
        assert report.exit_code == 1
        by_name = {c.name: c for c in report.checks}
        assert by_name["sessions"].status == "FAIL"
        assert by_name["mirror_db"].status == "FAIL"

    def test_doctor_cli_json_output_and_no_secret_leakage(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        printed: list[str] = []

        rc = run_doctor_cli(
            ["--env-file", str(env_path), "--offline", "--json"],
            print_fn=printed.append,
            environ={},
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert rc == 0
        raw_output = "\n".join(printed)
        assert "secret_http_token_never_leak" not in raw_output
        assert "secret_api_hash_never_leak" not in raw_output
        assert "sk-secret-stt-never-leak" not in raw_output

        parsed = json.loads(raw_output)
        assert parsed["ok"] is True
        assert parsed["status"] == "PASS"
        assert parsed["offline"] is True
        assert isinstance(parsed["checks"], list)
        assert any(c["name"] == "config" for c in parsed["checks"])

    async def test_doctor_live_http_probe_avoids_session_lock(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)

        captured_requests: list[httpx.Request] = []
        direct_factory_called = False

        def _forbid_direct_client(_acc: AccountConfig) -> Any:
            nonlocal direct_factory_called
            direct_factory_called = True
            raise AssertionError("ClientPool must NOT open .session files when HTTP server is live!")

        def _handler(request: httpx.Request) -> httpx.Response:
            captured_requests.append(request)
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"ok": True})
            if request.url.path == "/mcp":
                assert request.headers.get("authorization") == "Bearer secret_http_token_never_leak"
                health_payload = {
                    "ok": True,
                    "data": {
                        "default_account": "personal",
                        "accounts": [
                            {
                                "account": "personal",
                                "ready": True,
                                "authorized": True,
                                "username": "alice",
                                "error": None,
                            }
                        ],
                    },
                }
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "isError": False,
                            "content": [{"type": "text", "text": json.dumps(health_payload)}],
                        },
                    },
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(_handler)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            client_factory=_forbid_direct_client,
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert direct_factory_called is False
        assert [r.url.path for r in captured_requests] == ["/healthz", "/mcp"]
        assert report.ok is True
        assert report.status == "PASS"

        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "PASS"
        assert conn_check.details["via"] == "http"
        assert "@alice" in conn_check.summary

    async def test_doctor_live_http_401_warns_without_opening_session(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        direct_factory_called = False

        def _forbid_direct_client(_acc: AccountConfig) -> Any:
            nonlocal direct_factory_called
            direct_factory_called = True
            raise AssertionError("Must not open .session files when /healthz succeeded!")

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(401, json={"error": {"code": -32001, "message": "Unauthorized"}})

        transport = httpx.MockTransport(_handler)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            client_factory=_forbid_direct_client,
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert direct_factory_called is False
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "WARN"
        assert "401" in conn_check.summary

    async def test_doctor_live_http_unhealthy_account_fails_without_opening_session(
        self,
        tmp_path: Path,
    ) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        direct_factory_called = False

        def _forbid_direct_client(_acc: AccountConfig) -> Any:
            nonlocal direct_factory_called
            direct_factory_called = True
            raise AssertionError("Must not open .session files when /healthz succeeded!")

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"ok": True})
            health_payload = {
                "ok": True,
                "data": {
                    "accounts": [
                        {
                            "account": "personal",
                            "ready": False,
                            "authorized": False,
                            "username": None,
                            "error": "NOT_AUTHORIZED",
                        }
                    ]
                },
            }
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "content": [{"type": "text", "text": json.dumps(health_payload)}],
                    },
                },
            )

        transport = httpx.MockTransport(_handler)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            client_factory=_forbid_direct_client,
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert direct_factory_called is False
        assert report.ok is False
        assert report.exit_code == 1
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "FAIL"
        assert "NOT_AUTHORIZED" in conn_check.summary

    async def test_doctor_live_http_against_real_asgi_transport(self, tmp_path: Path) -> None:
        from mcp.server import MCPServer

        from gramgrep.config import HttpConfig
        from gramgrep.transport import create_http_app

        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)

        server = MCPServer(name="telegram-doctor-test", version="1.2.0")

        @server.tool()
        def health() -> str:
            """Fake health tool returning healthy account status."""
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "default_account": "personal",
                        "accounts": [
                            {
                                "account": "personal",
                                "ready": True,
                                "authorized": True,
                                "username": "asgi_alice",
                                "error": None,
                            }
                        ],
                    },
                }
            )

        app = create_http_app(server, HttpConfig(http_token="secret_http_token_never_leak"))
        async with app.router.lifespan_context(app):
            report = await run_doctor(
                env_file=env_path,
                offline=False,
                environ={},
                client_factory=lambda _acc: (_ for _ in ()).throw(
                    AssertionError("Must not touch sessions when ASGI /healthz is live")
                ),
                http_client_factory=lambda: httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                ),
                which_fn=lambda _: "/usr/bin/ffmpeg",
            )

        assert report.ok is True
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "PASS"
        assert conn_check.details["via"] == "http"
        assert "@asgi_alice" in conn_check.summary

    async def test_doctor_live_http_honors_tg_tool_prefix(self, tmp_path: Path) -> None:
        from mcp.server import MCPServer

        from gramgrep.config import HttpConfig
        from gramgrep.transport import create_http_app

        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        server = MCPServer(name="telegram-doctor-prefix-test", version="1.2.0")

        @server.tool(name="tg_health")
        def prefixed_health() -> str:
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "default_account": "personal",
                        "accounts": [
                            {
                                "account": "personal",
                                "ready": True,
                                "authorized": True,
                                "username": "prefixed_alice",
                                "error": None,
                            }
                        ],
                    },
                }
            )

        app = create_http_app(server, HttpConfig(http_token="secret_http_token_never_leak"))
        async with app.router.lifespan_context(app):
            report = await run_doctor(
                env_file=env_path,
                offline=False,
                environ={"TG_TOOL_PREFIX": "tg_"},
                client_factory=lambda _acc: (_ for _ in ()).throw(
                    AssertionError("Must not touch sessions when ASGI /healthz is live")
                ),
                http_client_factory=lambda: httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                ),
                which_fn=lambda _: "/usr/bin/ffmpeg",
            )

        assert report.ok is True
        cfg_check = next(c for c in report.checks if c.name == "config")
        assert cfg_check.details["tool_prefix"] == "tg_"
        assert "tg_health" in cfg_check.details["exposed_tools"]
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "PASS"
        assert "@prefixed_alice" in conn_check.summary

    def test_doctor_cli_table_output_format(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        printed: list[str] = []
        rc = run_doctor_cli(
            ["--env-file", str(env_path), "--offline"],
            print_fn=printed.append,
            environ={},
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )
        assert rc == 0
        table = "\n".join(printed)
        assert "STATUS" in table
        assert "CHECK" in table
        assert "PASS" in table
        assert "Summary:" in table
        assert "secret_http_token_never_leak" not in table

    async def test_doctor_live_direct_pool_fallback_when_no_http_server(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)
        created: list[_FakePoolClient] = []

        def _pool_factory(_acc: AccountConfig) -> _FakePoolClient:
            c = _FakePoolClient(authorized=True, user=_FakeUser(username="direct_user"))
            created.append(c)
            return c

        def _refuse_http(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused")

        transport = httpx.MockTransport(_refuse_http)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            client_factory=_pool_factory,
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert len(created) == 1
        assert created[0].disconnected is True
        assert report.ok is True
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "PASS"
        assert conn_check.details["via"] == "direct"
        assert "@direct_user" in conn_check.summary

    async def test_doctor_live_direct_pool_reports_unauthorized_failure(self, tmp_path: Path) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)

        def _refuse_http(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused")

        transport = httpx.MockTransport(_refuse_http)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            client_factory=lambda _acc: _FakePoolClient(authorized=False),
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert report.ok is False
        assert report.exit_code == 1
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "FAIL"
        assert "NOT_AUTHORIZED" in conn_check.summary

    async def test_doctor_direct_check_does_not_create_stray_session_file(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        missing_session = tmp_path / "never_created.session"
        env_path.write_text(
            "TELEGRAM_API_ID=12345\n"
            "TELEGRAM_API_HASH=hash123\n"
            "TELEGRAM_SESSION_NAME_PERSONAL=never_created\n"
            f"TG_DATA_DIR={tmp_path / 'data'}\n",
            encoding="utf-8",
        )

        def _refuse_http(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused")

        transport = httpx.MockTransport(_refuse_http)
        report = await run_doctor(
            env_file=env_path,
            offline=False,
            environ={},
            http_client_factory=lambda: httpx.AsyncClient(transport=transport),
            which_fn=lambda _: "/usr/bin/ffmpeg",
        )

        assert report.ok is False
        assert not missing_session.exists()
        conn_check = next(c for c in report.checks if c.name == "connectivity")
        assert conn_check.status == "FAIL"
        assert "SESSION_FILE_MISSING" in conn_check.summary


# ---------------------------------------------------------------------------
# 3. `gramgrep config`
# ---------------------------------------------------------------------------


def _extract_json_block(text: str) -> dict[str, Any]:
    start = text.index("{")
    end = text.rindex("}") + 1
    return json.loads(text[start:end])


class TestConfigGenerator:
    @pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
    @pytest.mark.parametrize("mode", ["stdio", "http"])
    def test_all_clients_and_modes(self, tmp_path: Path, client: str, mode: str) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text(
            "TELEGRAM_API_ID=123\n"
            "TELEGRAM_API_HASH=real_api_hash_do_not_leak\n"
            "TELEGRAM_MCP_HTTP_TOKEN=real_http_token_do_not_leak\n"
            "TELEGRAM_TRANSCRIBE_OPENAI_API_KEY=sk-real-stt-do-not-leak\n"
            "MCP_HOST=127.0.0.1\n"
            "MCP_PORT=8765\n",
            encoding="utf-8",
        )

        out = render_client_config(
            client=client,
            mode=mode,
            url="http://127.0.0.1:8765/mcp",
            env_file=env_path,
            environ={},
        )

        # Never leak real secrets from .env
        assert "real_http_token_do_not_leak" not in out
        assert "real_api_hash_do_not_leak" not in out
        assert "sk-real-stt-do-not-leak" not in out

        if mode == "http":
            assert "http://127.0.0.1:8765/mcp" in out
            assert TOKEN_PLACEHOLDER in out
        else:
            if client in {"claude-code", "codex"}:
                assert str(env_path.resolve()) in out
            assert "--transport" in out
            assert "stdio" in out
            assert "gramgrep" in out and "uvx" not in out and "git+https" not in out

        if client in {"claude-desktop", "cursor", "t3-code"}:
            parsed = _extract_json_block(out)
            assert "mcpServers" in parsed
            assert "telegram" in parsed["mcpServers"]
            if mode == "stdio":
                assert parsed["mcpServers"]["telegram"]["args"][-1] == str(env_path.resolve())
        elif client == "claude-code":
            assert "claude mcp add" in out
        elif client == "codex":
            assert "codex mcp add" in out
            assert "[mcp_servers.telegram]" in out

    def test_windows_stdio_paths_and_powershell_quoting(self, monkeypatch, tmp_path):
        monkeypatch.setattr(wizard_mod, "_WINDOWS", True)
        scripts = tmp_path / "Scripts"
        scripts.mkdir()
        launcher = scripts / "gramgrep.exe"
        launcher.touch()
        monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
        env = tmp_path / "Иван O’Connor's $work 🚀" / ".env"
        args = ["--transport", "stdio", "--env-file", str(env.resolve())]
        for name in ("claude-desktop", "t3-code", "cursor"):
            out = render_client_config(name, mode="stdio", env_file=env)
            settings = _extract_json_block(out)["mcpServers"]["telegram"]
            assert settings["command"] == str(launcher)
            assert settings["args"] == args
        for name in ("claude-code", "codex"):
            out = render_client_config(name, mode="stdio", env_file=env)
            command = out.splitlines()[1]
            assert f"'{launcher}' --transport stdio --env-file '" in command
            assert "Иван O’’Connor''s $work 🚀" in command
        settings = tomllib.loads(out.split("\n\n")[1])["mcp_servers"]["telegram"]
        assert settings == {"command": str(launcher), "args": args}

    def test_windows_http_command_is_a_single_powershell_line(self, monkeypatch):
        monkeypatch.setattr(wizard_mod, "_WINDOWS", True)
        url = "https://example.test/mcp?x=1&name=O'Connor"
        out = render_client_config("claude-code", mode="http", url=url)
        command = out.splitlines()[1]
        assert "'https://example.test/mcp?x=1&name=O''Connor'" in command
        assert f"--header 'Authorization: Bearer {TOKEN_PLACEHOLDER}'" in command

    def test_config_all_includes_every_client_and_derives_port_from_env(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text(
            "MCP_HOST=0.0.0.0\nMCP_PORT=9876\nTELEGRAM_MCP_HTTP_TOKEN=super-secret-value\n",
            encoding="utf-8",
        )

        printed: list[str] = []
        rc = run_config_cli(
            ["--client", "all", "--mode", "http", "--env-file", str(env_path)],
            print_fn=printed.append,
            environ={},
        )
        assert rc == 0
        out = "\n".join(printed)
        assert "http://127.0.0.1:9876/mcp" in out
        assert "Claude Code" in out
        assert "Claude Desktop" in out
        assert "Cursor" in out
        assert "Codex" in out
        assert "T3 Code" in out
        assert TOKEN_PLACEHOLDER in out
        assert "super-secret-value" not in out


# ---------------------------------------------------------------------------
# 4. `gramgrep serve` & bare-flag CLI dispatch compatibility
# ---------------------------------------------------------------------------


class TestCliDispatchCompatibility:
    def test_serve_and_bare_flags_both_dispatch_server(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "TELEGRAM_API_ID=10\nTELEGRAM_API_HASH=hash\nTELEGRAM_SESSION_NAME=sess\n",
            encoding="utf-8",
        )

        stdio_calls: list[bool] = []
        uvicorn_calls: list[dict[str, Any]] = []

        class _FakeServer:
            async def run_stdio_async(self) -> None:
                stdio_calls.append(True)

        fake_server_mod = types.ModuleType("gramgrep.server")
        fake_server_mod.build_server = lambda cfg: (_FakeServer(), object())  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "gramgrep.server", fake_server_mod)
        monkeypatch.setattr(
            "gramgrep.transport.create_http_app", lambda srv, http_cfg: ("fake_app", srv, http_cfg)
        )
        monkeypatch.setattr(
            cli_mod,
            "_run_http",
            lambda app, **kwargs: uvicorn_calls.append({"app": app, **kwargs}),
        )

        # 1. Explicit `serve` subcommand (HTTP)
        cli_mod.main(
            [
                "serve",
                "--env-file",
                str(env_file),
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "9201",
            ]
        )
        # 2. Bare flags without subcommand (HTTP)
        cli_mod.main(
            [
                "--env-file",
                str(env_file),
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "9202",
            ]
        )
        # 3. Explicit `serve` subcommand (stdio)
        cli_mod.main(["serve", "--env-file", str(env_file), "--transport", "stdio"])

        assert [call["port"] for call in uvicorn_calls] == [9201, 9202]
        assert stdio_calls == [True]

    def test_main_dispatches_config_doctor_and_auth(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_path, _, _, _ = _setup_healthy_env(tmp_path, permissive=False)

        # `gramgrep config`
        cli_mod.main(["config", "--client", "cursor", "--mode", "http", "--env-file", str(env_path)])
        out = capsys.readouterr().out
        assert "Cursor" in out
        assert "secret_http_token_never_leak" not in out

        # `gramgrep doctor --offline --json` (passes -> no SystemExit)
        cli_mod.main(["doctor", "--offline", "--json", "--env-file", str(env_path)])
        doc_data = json.loads(capsys.readouterr().out)
        assert doc_data["ok"] is True

        # `gramgrep doctor` failing on missing explicit .env -> exits with 1
        with pytest.raises(SystemExit) as exc_info:
            cli_mod.main(["doctor", "--offline", "--env-file", str(tmp_path / "does-not-exist.env")])
        assert exc_info.value.code == 1
        capsys.readouterr()

        # `gramgrep auth` alias routes to run_init_cli with prog="gramgrep auth"
        auth_calls: list[tuple[list[str], str]] = []

        def _fake_init_cli(argv: list[str], *, prog: str = "gramgrep init") -> int:
            auth_calls.append((list(argv), prog))
            return 0

        monkeypatch.setattr(wizard_mod, "run_init_cli", _fake_init_cli)
        cli_mod.main(["auth", "--account", "work", "--method", "qr"])
        assert auth_calls == [(["--account", "work", "--method", "qr"], "gramgrep auth")]
