"""Client changes are exercised only in isolated profiles, with synthetic sessions."""

import json
import os
import shutil
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from gramgrep import cli_setup, registration_t3
from gramgrep import registration as reg
from tests.test_cli_wizard import _setup_healthy_env


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home = tmp_path / "MCP тест"
    for name in tuple(os.environ):
        if (
            name.startswith(("MCP_", "TG_", "TELEGRAM_", "XDG_", "OPENCLAW_"))
            or name.endswith(("_HOME", "_DIR"))
            and name.split("_")[0] in ("GROK", "CODEX", "KIMI", "CLINE", "JUNIE", "HERMES", "COPILOT", "PI")
        ):
            monkeypatch.delenv(name)
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    folder = home / ".config/gramgrep"
    folder.mkdir(parents=True)
    env, *_ = _setup_healthy_env(folder)
    return env


def test_toml_changes_preserve_comments_and_manual_entries(profile):
    path = Path.home() / ".codex/config.toml"
    path.parent.mkdir()
    original = '# my defaults\nmodel = "test"  # inline\n\n[mcp_servers.extra]\ncommand = "elsewhere"\n'
    path.write_text(original)
    client = reg.Client(
        "codex",
        "Codex",
        str(path),
        ["mcp_servers", "telegram"],
        "toml",
        reg.server_spec(profile, "stdio"),
        True,
    )
    driver = reg.Registry(profile.parent, [])

    def apply(remove=False):
        return reg.change(profile, client, "stdio", remove=remove, registry=driver)

    assert apply() == "added"
    installed = path.read_text(encoding="utf-8")
    assert "# my defaults" in installed and "# inline" in installed
    assert tomllib.loads(installed)["mcp_servers"]["telegram"] == client.entry
    assert apply() == "present"
    assert apply(True) == "removed"
    assert tomllib.loads(path.read_text(encoding="utf-8")) == tomllib.loads(original)
    assert "# my defaults" in path.read_text(encoding="utf-8")
    path.write_text(installed, encoding="utf-8")
    assert apply() == "present" and apply(True) == "unmanaged"
    assert path.read_text(encoding="utf-8") == installed


@pytest.mark.skipif(os.environ.get("TEST_ADD_MCP") != "1", reason="opt-in pinned npm package integration")
def test_registered_clients(profile, monkeypatch):
    # The real add-mcp package handles each target's path and schema.
    assert shutil.which("npm")
    monkeypatch.setenv("TELEGRAM_API_HASH", "test-secret")
    with reg.registry() as driver:
        targets = driver.clients(reg.server_spec(profile, "stdio"))
        assert len(targets) == 28 and "t3-code" not in targets
        for client in targets.values():
            path = Path(client.path)
            assert path.is_relative_to(Path.home()), client.id
            assert reg.change(profile, client, "stdio", remove=False, registry=driver) == "added", client.id
            assert "test-secret" not in path.read_text(encoding="utf-8")
            assert reg.change(profile, client, "stdio", remove=True, registry=driver) == "removed", client.id
        assert not profile.with_name("clients.json").exists()
        cursor = targets["cursor"]
        path = Path(cursor.path)
        path.write_text('{\n // Keep this comment\n "mcpServers": {"other": {"command":"safe"}}\n}')
        assert reg.change(profile, cursor, "stdio", remove=False, registry=driver) == "added"
        assert "// Keep this comment" in path.read_text(encoding="utf-8")
        assert reg.change(profile, cursor, "stdio", remove=True, registry=driver) == "removed"
        assert "// Keep this comment" in path.read_text(encoding="utf-8") and "safe" in path.read_text(
            encoding="utf-8"
        )
        for content in (
            '{"mcpServers":{"telegram":{"command":"other"}}}',
            '{"mcpServers":',
            '{"mcpServers":{},"mcpServers":{}}',
        ):
            path.write_text(content)
            with pytest.raises(reg.RegistrationError):
                reg.change(profile, cursor, "stdio", remove=False, registry=driver)
            assert path.read_text(encoding="utf-8") == content
        path.write_text("{}")
    assert cli_setup.run_setup_cli(["--connect", "cursor"]) == 0
    data = json.loads(path.read_text(encoding="utf-8"))
    entry = data["mcpServers"]["telegram"]
    assert entry["args"][0] == "proxy" and "never_leak" not in str(entry)
    assert "never_leak" not in profile.with_name("clients.json").read_text()
    path.write_text('{"mcpServers":{"telegram":{"command":"changed"}}}')
    assert cli_setup.run_setup_cli(["--disconnect", "all"]) == 1
    assert "changed" in path.read_text(encoding="utf-8")
    path.write_text(json.dumps(data))
    profile.unlink()
    assert cli_setup.run_setup_cli(["--disconnect", "all"]) == 0
    assert "telegram" not in path.read_text(encoding="utf-8")


def test_refuse_redirected_client_and_late_edits(tmp_path):
    path = tmp_path / "client"
    path.write_bytes(b"private")
    linked = tmp_path / "linked"
    os.link(path, linked)
    with pytest.raises(reg.RegistrationError):
        reg._read(linked)
    linked.unlink()
    with pytest.raises(reg.RegistrationError):
        reg._publish(path, b"stale", b"new")
    assert path.read_bytes() == b"private"


def test_t3_registration_independent_of_node(profile, monkeypatch):
    mock = Mock(side_effect=["added", "removed"])
    monkeypatch.setattr(registration_t3, "edit_t3", mock)
    monkeypatch.setattr(
        registration_t3.subprocess, "check_output", lambda *a, **kw: b'{"url":"http://localhost:3000/mcp"}'
    )
    monkeypatch.setattr(reg, "registry", lambda: pytest.fail("unexpected npm install"))
    assert cli_setup.run_setup_cli(["--connect", "t3-code"]) == 0
    assert mock.call_args.args[0].entry["args"] == ["proxy", "--env-file", str(profile.resolve())]
    assert cli_setup.run_setup_cli(["--disconnect", "all"]) == 0
    assert mock.call_args.kwargs["remove"] and mock.call_count == 2


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/mcp",
        "file:///mcp",
        "https://u:pass@bad.example/mcp",
        "https://host/mcp?token=private",
    ],
)
def test_t3_rejects_bad_endpoint(monkeypatch, url):
    monkeypatch.setattr(registration_t3.subprocess, "check_output", lambda *a, **kw: json.dumps({"url": url}))
    with pytest.raises(reg.RegistrationError):
        registration_t3.t3_client({})
