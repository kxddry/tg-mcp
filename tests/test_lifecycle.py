"""A local update controls only its own standalone HTTP server."""

import json
import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

from gramgrep import lifecycle
from gramgrep.config import load_config
from gramgrep.lifecycle import LifecycleError, maintenance, register, stop_server
from gramgrep.models import GramgrepError
from gramgrep.security import PathSandbox


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    for key in ("INVOCATION_ID", "NOTIFY_SOCKET", "JOURNAL_STREAM"):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / "private.env"
    env.write_text("TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=test\nTELEGRAM_SESSION_NAME=test\n")
    return load_config(env, environ={})


def test_stop_refuses_ambiguous_or_starting_servers(config, tmp_path):
    with register(config, "INFO") as state:
        with maintenance(tmp_path) as directory:
            with pytest.raises(LifecycleError, match="still starting"):
                stop_server(directory)
            with pytest.raises(LifecycleError, match="in progress"), register(config, "INFO"):
                pytest.fail("Started a server during an upgrade")
        with register(config, "INFO"), maintenance(tmp_path) as directory:
            with pytest.raises(LifecycleError, match="Several"):
                stop_server(directory)
            assert not state.with_suffix(".stop").exists()
    assert stop_server(directory) is None


@pytest.mark.parametrize("kind", ["stdio", "service"])
def test_clients_and_managers_own_their_servers(config, tmp_path, monkeypatch, kind):
    if kind == "service":
        monkeypatch.setenv("INVOCATION_ID", "managed")
    else:
        config = replace(config, http=replace(config.http, transport="stdio"))
    with register(config, "INFO") as state, maintenance(tmp_path) as directory:
        assert state is None
        with pytest.raises(LifecycleError, match=kind):
            stop_server(directory)
        assert not list(directory.glob("*.stop"))


def test_stale_registration_cannot_stop_a_process(config, tmp_path):
    with register(config, "INFO") as state:
        data = state.read_bytes()
    state.write_bytes(data)
    other = state.parent / "other.json"
    other.write_text("unrelated")
    with maintenance(tmp_path) as directory:
        assert stop_server(directory) is None
    assert not state.exists()
    assert other.read_text() == "unrelated"


def test_control_files_stay_private_and_changed_overrides_abort(config, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", "private-override")
    with register(config, "INFO") as state, maintenance(tmp_path) as directory:
        state.with_suffix(".ready").touch()
        assert "private-override" not in state.read_text()
        sandbox = PathSandbox([tmp_path])
        with pytest.raises(GramgrepError, match="Server state"):
            sandbox.open_upload(state)
        with pytest.raises(GramgrepError, match="Server state"):
            sandbox.check_transfer(state.with_suffix(".stop"))
        monkeypatch.delenv("TELEGRAM_MCP_HTTP_TOKEN")
        with pytest.raises(LifecycleError, match="same Telegram"):
            stop_server(directory)
        assert not state.with_suffix(".stop").exists()


def test_timeout_leaves_no_pending_stop(config, tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "_STOP_TIMEOUT", 0)
    with register(config, "INFO") as state, maintenance(tmp_path) as directory:
        state.with_suffix(".ready").touch()
        with pytest.raises(LifecycleError, match="Timed out"):
            stop_server(directory)
        assert not state.with_suffix(".stop").exists()


def test_cannot_relaunch_without_token_or_configuration(config, tmp_path, monkeypatch):
    with register(config, "INFO") as state:
        launch = lifecycle.Launch(**json.loads(state.read_text())["launch"])
    with pytest.raises(LifecycleError, match="non-loopback"):
        replace(launch, host="0.0.0.0").validate()
    monkeypatch.setenv(lifecycle._START_ID, state.stem)
    monkeypatch.setenv(lifecycle._REQUIRE_TOKEN, "1")
    with pytest.raises(LifecycleError, match="authentication"), register(config, "INFO"):
        pytest.fail("Lost authentication during restart")
    config.env_file.unlink()
    with pytest.raises(LifecycleError, match="configuration file"):
        launch.validate()


@pytest.mark.parametrize("exited", [True, False])
def test_unconfirmed_launch_is_not_success(config, tmp_path, monkeypatch, exited):
    with register(config, "INFO") as state:
        launch = lifecycle.Launch(**json.loads(state.read_text())["launch"])
    child = Mock()
    child.poll.return_value = 1 if exited else None
    monkeypatch.setattr(lifecycle.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(lifecycle, "_START_TIMEOUT", 0)
    with pytest.raises(LifecycleError, match="HTTP startup"):
        launch.start(tmp_path / "gramgrep", tmp_path)
