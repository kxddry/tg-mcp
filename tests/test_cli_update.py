"""Exercise the local update command against disposable, offline installations."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from packaging.version import Version

from gramgrep import __version__, cli, cli_update, updates
from gramgrep.cli_update import UpdateError, apply_release
from gramgrep.updates import Release

NEXT = Release(Version("77.0.0"), "a3" * 20)


@pytest.mark.parametrize(
    "version,status",
    [
        ("1.0.0", "ahead"),
        (__version__, "up_to_date"),
        ("77.0.0", "available"),
    ],
)
def test_check_does_not_install_and_apply_never_downgrades(monkeypatch, capsys, tmp_path, version, status):
    monkeypatch.chdir(tmp_path)
    release = Release(Version(version), NEXT.commit)
    monkeypatch.setattr(updates, "fetch_latest", AsyncMock(return_value=release))
    install = Mock(return_value=None)
    monkeypatch.setattr(cli_update, "apply_release", install)
    cli.main(["update", "--check", "--json"])
    check = json.loads(capsys.readouterr().out)
    assert check["status"] == status and check["current"] == __version__
    cli.main(["update"])
    assert version in capsys.readouterr().out
    install.assert_not_called()
    cli.main(["update", "--apply", "--json"])
    report = json.loads(capsys.readouterr().out)
    if status == "available":
        install.assert_called_once_with(release)
        assert (
            report["status"] == "updated"
            and report["previous"] == __version__
            and report["current"] == version
        )
    else:
        install.assert_not_called()
        assert report["status"] == status
    assert not list(tmp_path.iterdir())


def test_changelog_offline_and_cli_options(monkeypatch, capsys):
    fetch = AsyncMock()
    monkeypatch.setattr(updates, "fetch_latest", fetch)
    cli.main(["update", "--changelog"])
    assert capsys.readouterr().out == updates.changelog()
    cli.main(["update", "--changelog", "--json"])
    assert json.loads(capsys.readouterr().out)["changelog"] == updates.changelog()
    for args in (["--app"], ["--check", "--apply"], ["--apply", "--changelog"], ["--url", "example.com"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["update", *args])
        assert exc.value.code == 2
    fetch.assert_not_awaited()


def test_unavailable_or_unmanaged_fails_closed(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(updates, "fetch_latest", AsyncMock(side_effect=[TimeoutError("secret"), NEXT]))
    monkeypatch.setattr(cli_update, "_installation", lambda: ("manual", tmp_path))
    for status in ("unavailable", "available"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["update", "--apply", "--json"])
        assert exc.value.code == 1
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == status and report["error"] and "secret" not in report["error"]
    assert not list(tmp_path.iterdir())


def test_installer_does_not_pass_telegram_env_or_print_child_output(monkeypatch, tmp_path):
    for name in (
        "TELEGRAM_MCP_HTTP_TOKEN",
        "TELEGRAM_SESSION_STRING",
        "TG_DATA_DIR",
        "MCP_HOST",
        "GIT_DIR",
        "UV_PROJECT_ENVIRONMENT",
    ):
        monkeypatch.setenv(name, "secret")
    assert (
        cli_update._run(
            tmp_path,
            sys.executable,
            "-c",
            "import os; print('secret' in os.environ.values())",
            error="failed",
        )
        == "False"
    )
    with pytest.raises(UpdateError, match="^failed$"):
        cli_update._run(tmp_path, sys.executable, "-c", "import sys; sys.exit('private')", error="failed")


def test_installer_keeps_utf8_paths_and_refuses_undecodable_output(tmp_path):
    def run(raw: bytes) -> str:
        return cli_update._run(
            tmp_path,
            sys.executable,
            "-c",
            f"import sys; sys.stdout.buffer.write({raw!r})",
            error="bad output",
        )

    path = r"C:\Users\Пётр\My Tools"
    assert run(path.encode() + b"\r\n") == path
    with pytest.raises(UpdateError, match="^bad output$"):
        run(b"C:\\Users\\\xff")


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), *args], encoding="utf-8", stderr=subprocess.PIPE
    ).strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    # Two tiny local repositories let Git itself check fast-forwards and tracked files.
    remote, local = tmp_path / "source", tmp_path / "checkout"
    remote.mkdir()
    git(remote, "init", "--initial-branch=main")
    git(remote, "config", "user.name", "test")
    git(remote, "config", "user.email", "test@example.invalid")
    git(remote, "config", "commit.gpgsign", "false")
    git(remote, "config", "tag.gpgsign", "false")
    (remote / ".gitignore").write_text(".env\n.venv/\n")
    (remote / "pyproject.toml").write_text('[project]\nname="gramgrep"\nversion="1.0.0"\n')
    git(remote, "add", ".")
    git(remote, "commit", "-m", "baseline")
    git(tmp_path, "clone", "--no-tags", str(remote), str(local))
    (local / ".venv").mkdir()
    (local / ".env").write_text("private")
    (remote / "pyproject.toml").write_text('[project]\nname="gramgrep"\nversion="77.0.0"\n')
    git(remote, "commit", "-am", "release")
    git(remote, "tag", "-a", NEXT.tag, "-m", NEXT.tag)
    release = Release(NEXT.version, git(remote, "rev-parse", "HEAD"))
    monkeypatch.setattr(cli_update, "_ORIGINS", {git(local, "remote", "get-url", "origin")})
    monkeypatch.setattr(cli_update, "_installation", lambda: ("git", local))
    calls = []
    run = cli_update._run

    def intercept(cwd, *args, **kwargs):
        assert cwd == local
        if args[0] == "git":
            return run(cwd, *args, **kwargs)
        calls.append(args)
        return "gramgrep 77.0.0"

    monkeypatch.setattr(cli_update, "_run", intercept)
    return local, release, calls


def test_checkout_fetches_annotated_tag_and_syncs_lock(checkout, monkeypatch):
    monkeypatch.setattr(cli_update, "_WINDOWS", False)
    local, release, calls = checkout
    apply_release(release)
    assert git(local, "rev-parse", "HEAD") == release.commit
    assert (local / ".env").read_text() == "private"
    assert calls == [
        ("uv", "--version"),
        ("uv", "sync", "--locked", "--inexact"),
        (str(local / ".venv/bin/gramgrep"), "--version"),
    ]


def test_windows_checkout_syncs_after_verified_merge(checkout, monkeypatch):
    monkeypatch.setattr(cli_update, "_WINDOWS", True)
    local, release, calls = checkout
    executable = local / ".venv/Scripts/gramgrep.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"launcher")
    apply_release(release)
    assert git(local, "rev-parse", "HEAD") == release.commit
    assert executable.read_bytes() == b"launcher"
    assert calls == [
        ("uv", "--version"),
        ("uv", "sync", "--locked", "--inexact"),
        (str(executable), "--version"),
    ]


@pytest.mark.parametrize("replacement", [None, b"launcher", b"new launcher"])
def test_windows_launcher_replacement(tmp_path, monkeypatch, replacement):
    monkeypatch.setattr(cli_update, "_WINDOWS", True)
    exe = tmp_path / "gramgrep.exe"
    exe.write_bytes(b"launcher")
    if replacement is None:
        with pytest.raises(UpdateError, match="failed"), cli_update._release_launcher(exe):
            assert not exe.exists()
            raise UpdateError("failed")
    else:
        with cli_update._release_launcher(exe):
            assert not exe.exists()
            exe.write_bytes(replacement)
    assert exe.read_bytes() == (replacement or b"launcher")
    assert list(tmp_path.iterdir()) == [exe]


@pytest.mark.parametrize("change", ["switch", "edit", "move"])
def test_install_rechecks_the_checkout_after_fetch(checkout, change, monkeypatch):
    local, release, calls = checkout
    run = cli_update._run

    def change_during_fetch(cwd, *args, **kwargs):
        response = run(cwd, *args, **kwargs)
        if args[:2] == ("git", "fetch"):
            if change == "switch":
                git(local, "switch", "-c", "feature")
            elif change == "edit":
                (local / "work.txt").write_text("new work")
            else:
                git(local, "merge", "--ff-only", release.commit)
        return response

    monkeypatch.setattr(cli_update, "_run", change_during_fetch)
    with pytest.raises(UpdateError):
        apply_release(release)
    assert not any("sync" in command for command in calls)
    assert (local / ".env").read_text() == "private"
    if change == "switch":
        assert git(local, "branch", "--show-current") == "feature"
    if change == "edit":
        assert (local / "work.txt").read_text() == "new work"


@pytest.mark.parametrize(
    "case", ["branch", "detached", "dirty", "untracked", "remote", "moved", "diverged", "metadata", "ignored"]
)
def test_checkout_refuses_unsafe_upgrade(checkout, case):
    local, release, calls = checkout
    remote = Path(git(local, "remote", "get-url", "origin"))
    if case == "branch":
        git(local, "switch", "-c", "feature")
    elif case == "detached":
        git(local, "switch", "--detach")
    elif case == "dirty":
        (local / "pyproject.toml").write_text("work in progress")
    elif case == "untracked":
        (local / "note").write_text("local")
    elif case == "remote":
        git(local, "remote", "set-url", "origin", "https://github.com.invalid/kxddry/gramgrep")
    elif case == "moved":
        release = NEXT
    elif case == "diverged":
        git(
            local,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "local",
        )
    elif case == "metadata":
        release = Release(Version("78.0.0"), release.commit)
        git(remote, "tag", release.tag)
    elif case == "ignored":
        (remote / ".env").write_text("replacement")
        git(remote, "add", "--force", ".env")
        git(remote, "commit", "-m", "track")
        git(remote, "tag", "--force", release.tag)
        release = Release(release.version, git(remote, "rev-parse", "HEAD"))
    before = git(local, "rev-parse", "HEAD")
    with pytest.raises(UpdateError):
        apply_release(release)
    assert git(local, "rev-parse", "HEAD") == before
    assert (local / ".env").read_text() == "private"
    assert not any("sync" in command for command in calls)


def test_detect_only_the_active_installation(tmp_path, monkeypatch):
    virtualenv = tmp_path / ".venv"
    virtualenv.mkdir()
    monkeypatch.setattr(cli_update, "__file__", str(tmp_path / "gramgrep/cli_update.py"))
    monkeypatch.setattr(sys, "prefix", str(virtualenv))
    assert cli_update._installation() == ("manual", virtualenv)
    (tmp_path / ".git").mkdir()
    assert cli_update._installation() == ("git", tmp_path)
    root = tmp_path / "tools/gramgrep"
    root.mkdir(parents=True)
    (root / "uv-receipt.toml").write_text("[tool]")
    monkeypatch.setattr(sys, "prefix", str(root))
    assert cli_update._installation() == ("manual", root)
    monkeypatch.setattr(cli_update, "__file__", str(root / "lib/site-packages/gramgrep/cli_update.py"))
    assert cli_update._installation() == ("uv-tool", root)


@pytest.mark.parametrize("windows", [True] if sys.platform == "win32" else [True, False])
@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "foreign",
        "other_bin",
        "customized",
        "unverified",
        "stale",
        "archive",
        "foreign_archive",
        "branch_archive",
    ],
)
def test_uv_requires_the_owning_tool_and_pins_the_verified_commit(tmp_path, monkeypatch, case, windows):
    monkeypatch.setattr(cli_update, "_WINDOWS", windows)
    prefix = tmp_path / "tools/gramgrep"
    binary = prefix / ("Scripts/gramgrep.exe" if windows else "bin/gramgrep")
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"launcher")
    (tmp_path / "bin").mkdir()
    executable = tmp_path / "bin" / binary.name
    if windows:
        executable.write_bytes(b"different" if case == "other_bin" else binary.read_bytes())
    elif case != "other_bin":
        executable.symlink_to(binary)
    url = updates.REPOSITORY + ("-fork" if case == "foreign" else ".git")
    extra = ', {name="other"}' if case == "customized" else ""
    source = f'git="{url}?rev=prior"'
    if case.endswith("archive"):
        repository = updates.REPOSITORY + ("-fork" if case == "foreign_archive" else "")
        target = "main" if case == "branch_archive" else "0" * 40
        source = f'url="{repository}/archive/{target}.tar.gz"'
    (prefix / "uv-receipt.toml").write_text(f'[tool]\nrequirements=[{{ name="gramgrep", {source} }}{extra}]')
    monkeypatch.setattr(cli_update, "_installation", lambda: ("uv-tool", prefix))
    commands = []

    def run(cwd, *args, **kwargs):
        assert cwd == prefix
        commands.append(args)
        if args[:3] == ("uv", "tool", "dir"):
            return str(tmp_path / ("bin" if "--bin" in args else "tools"))
        if args[:2] == ("git", "ls-remote"):
            assert args[3] == updates.REPOSITORY
            ref = f"refs/tags/{NEXT.tag}"
            commit = "1" * 40 if case == "unverified" else NEXT.commit
            return f"{'a' * 40}\t{ref}\n{commit}\t{ref}^{{}}"
        if args[0] == str(executable):
            return "gramgrep 1.2.0" if case == "stale" else f"gramgrep {NEXT.version}"
        return ""

    monkeypatch.setattr(cli_update, "_run", run)
    if case in {"ok", "archive"}:
        apply_release(NEXT)
    else:
        with pytest.raises(UpdateError):
            apply_release(NEXT)
    installs = [command for command in commands if "install" in command]
    if case == "archive":
        assert not any(command[0] == "git" for command in commands)
        assert len(installs) == 1
        assert installs[0][-1] == f"gramgrep @ {updates.REPOSITORY}/archive/{NEXT.commit}.tar.gz"
    elif case in {"ok", "stale"}:
        (command,) = installs
        assert command[-1] == f"git+{updates.REPOSITORY}@{NEXT.commit}"
        assert "--force" not in command
        assert commands[-1] == (str(executable), "--version")
    else:
        assert not installs


@pytest.mark.parametrize(
    "options,reply,restarted",
    [
        ([], "", True),
        ([], "n", False),
        (["--restart"], None, True),
        (["--no-restart"], None, False),
        (["--json"], None, True),
        (["--json", "--no-restart"], None, False),
    ],
)
def test_launch_question_after_verified_upgrade(monkeypatch, capsys, tmp_path, options, reply, restarted):
    monkeypatch.setattr(updates, "fetch_latest", AsyncMock(return_value=NEXT))
    launch = Mock()
    monkeypatch.setattr(cli_update, "apply_release", lambda _: (launch, tmp_path / "gramgrep", tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    prompt = Mock(return_value=reply)
    monkeypatch.setattr("builtins.input", prompt)
    cli.main(["update", "--apply", *options])
    if reply is None:
        prompt.assert_not_called()
    else:
        prompt.assert_called_once_with("Launch the server now? [Y/n] ")
    assert launch.start.called is restarted
    out = capsys.readouterr().out
    if "--json" in options:
        assert json.loads(out)["server"] == ("restarted" if restarted else "stopped")


def test_install_and_restart_failures_are_distinct(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(updates, "fetch_latest", AsyncMock(return_value=NEXT))
    launch = Mock()
    launch.start.side_effect = OSError("private")
    monkeypatch.setattr(cli_update, "apply_release", lambda _: (launch, tmp_path / "gramgrep", tmp_path))
    with pytest.raises(SystemExit) as exc:
        cli.main(["update", "--apply", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert exc.value.code == 1 and report["status"] == "updated"
    assert report["server"] == "restart_failed" and "private" not in report["error"]


def test_checkout_preflight_before_shutdown_and_sync_failure(checkout, monkeypatch):
    local, release, _ = checkout
    stop = Mock()
    monkeypatch.setattr(cli_update.lifecycle, "stop_server", stop)
    with pytest.raises(UpdateError):
        apply_release(NEXT)
    stop.assert_not_called()

    run = cli_update._run

    def fail_sync(cwd, *args, **kwargs):
        if args[:2] == ("uv", "sync"):
            raise UpdateError("sync failed")
        return run(cwd, *args, **kwargs)

    monkeypatch.setattr(cli_update, "_run", fail_sync)
    with pytest.raises(UpdateError, match="server is stopped"):
        apply_release(release)
    stop.assert_called_once()
    stop.return_value.start.assert_not_called()
    assert git(local, "rev-parse", "HEAD") == release.commit
