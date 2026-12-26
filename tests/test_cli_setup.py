"""Guided setup with the actual doctor and a local stand-in for Telegram."""

import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from rich.console import Console

from gramgrep import cli, cli_setup, cli_wizard
from tests.test_cli_wizard import _FakeInitClient, _setup_healthy_env


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in os.environ:
        if key.startswith(("TELEGRAM_", "TG_", "MCP_")):
            monkeypatch.delenv(key)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path / ".config/gramgrep"


def test_setup_resumes_without_a_tty(home, monkeypatch, capsys):
    login = AsyncMock()
    monkeypatch.setattr(cli_setup, "run_init", login)
    monkeypatch.setenv("FORCE_COLOR", "1")
    cli.main(["setup", "--client", "codex"])
    output = capsys.readouterr().out
    assert "gramgrep setup --client codex" in output and "\033" not in output
    assert not home.exists()
    login.assert_not_awaited()


@pytest.mark.parametrize("http", [True, False])
def test_print_only_the_selected_client_on_rerun(home, monkeypatch, capsys, http):
    home.mkdir(parents=True)
    env, session, *_ = _setup_healthy_env(home)
    if not http:
        with env.open("a") as f:
            f.write("MCP_TRANSPORT=stdio\n")
    snapshot = env.read_bytes(), session.read_bytes()
    login = AsyncMock()
    monkeypatch.setattr(cli_setup, "run_init", login)
    monkeypatch.setenv("COLUMNS", "36")
    monkeypatch.setenv("NO_COLOR", "1")
    cli.main(["setup", "--client", "t3-code"])
    output = capsys.readouterr().out
    assert "\033" not in output and "never_leak" not in output
    assert "T3 Code" in output and "Cursor" not in output
    snippet, _ = json.JSONDecoder().raw_decode(output[output.index("{") :])
    server = snippet["mcpServers"]["telegram"]
    if http:
        assert server["type"] == "http" and "<YOUR_HTTP_TOKEN>" in server["headers"]["Authorization"]
        assert "gramgrep serve --transport http" in output
    else:
        assert server["type"] == "stdio" and server["args"][-1] == str(env.resolve())
        assert "gramgrep serve" not in output
    assert (env.read_bytes(), session.read_bytes()) == snapshot
    login.assert_not_awaited()


@pytest.mark.parametrize("damage", ["missing_session", "invalid_config"])
def test_failed_checks_stop_before_client_setup(home, capsys, damage):
    home.mkdir(parents=True)
    env, session, *_ = _setup_healthy_env(home)
    if damage == "missing_session":
        session.unlink()
    else:
        env.write_text("TELEGRAM_API_ID=private_id\nTELEGRAM_API_HASH=x\nTELEGRAM_SESSION_NAME=personal")
    with pytest.raises(SystemExit) as exc:
        cli.main(["setup"])
    output = capsys.readouterr().out
    assert exc.value.code == 1
    assert "gramgrep doctor --offline" in output and "Connect your client" not in output
    assert "never_leak" not in output and "private_id" not in output


def test_interactive_login_and_selection(home, monkeypatch):
    from gramgrep import registration_t3

    answers = iter(["1234", "qr", "n", "invalid", "T3 Code", "n"])
    monkeypatch.setattr(
        registration_t3.subprocess, "check_output", lambda *a, **k: b'{"url":"http://localhost:3000/mcp"}'
    )
    stream = io.StringIO()
    console = Console(file=stream, force_terminal=True, width=80, markup=False, highlight=False)
    monkeypatch.setattr(
        console, "input", lambda prompt, password=False: "private_hash" if password else next(answers)
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli_wizard, "_default_init_client_factory", _FakeInitClient)
    assert cli_setup._setup(console, None, home / ".env") == 0
    output = stream.getvalue()
    assert "█" in output and "tg://login" not in output
    assert "private_hash" not in output and "Next steps" not in output
    assert "Choose a number" in output and "## T3 Code" in output and "## Codex" not in output
    assert (home / "personal.session").exists() and (home / ".env").exists()


@pytest.mark.parametrize("error, code", [(EOFError(), 130), (ValueError("secret_code_do_not_print"), 1)])
def test_setup_errors_are_safe_to_retry(home, capsys, monkeypatch, error, code):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli_setup, "run_init", AsyncMock(side_effect=error))
    assert cli_setup.run_setup_cli([]) == code
    output = capsys.readouterr().out
    assert "gramgrep setup" in output and "secret_code_do_not_print" not in output
    assert not (home / ".env").exists()


@pytest.mark.parametrize("concurrent", [True, False])
async def test_interrupted_setup_never_publishes_partial_credentials(home, monkeypatch, concurrent):
    env_file = home / ".env"

    def interrupt(staged, updates):
        staged.write_text("partial")
        if concurrent:
            env_file.write_text("created elsewhere")
        else:
            raise OSError("out of space")

    monkeypatch.setattr(cli_wizard, "_update_env_file", interrupt)
    with pytest.raises(OSError):
        await cli_wizard.run_init(
            account="personal",
            env_file=env_file,
            non_interactive=True,
            guided=True,
            environ={"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "hash"},
            client_factory=lambda *args: _FakeInitClient(*args, already_authorized=True),
        )
    if concurrent:
        assert env_file.read_text() == "created elsewhere"
    else:
        assert not env_file.exists()
    assert not list(home.glob("*/.env"))
