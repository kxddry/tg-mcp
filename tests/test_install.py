"""Exercise the piped installer without a terminal, network, or real uv installation."""

import json
import multiprocessing
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from gramgrep.updates import REPOSITORY

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Bash installer for macOS and Linux")

SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"
COMMIT = "a3" * 20
STABLE = [{"name": "v1.10.0", "commit": {"sha": COMMIT}}]


def install(home, *args, refs=STABLE, version="1.10.0", bootstrap=False, **env):
    commands = home / "bin"
    commands.mkdir(exist_ok=True)
    (home / "tool bin").mkdir(exist_ok=True)
    (home / "calls").write_text("")

    def stub(name, body):
        executable = commands / name
        executable.write_text("#!/bin/bash\nset -euo pipefail\n" + body + "\n")
        executable.chmod(0o700)

    stub("curl", '[[ "$*" == *"/tags?per_page=100" ]] && printf "%s" "$REFS"')
    stub("git", "exit 1")
    stub(
        "uv",
        """
case "$*" in
    "run "*) exec "$PYTHON_EXE" -ISB -c "${!#}" ;;
    "tool dir") echo "$HOME/tools" ;;
    "tool dir --bin") echo "$HOME/tool bin" ;;
    "tool install "*)
        echo "$*" >> "$HOME/calls"
        mkdir -p "$HOME/tools/gramgrep/bin"
        ln -s "$PYTHON_EXE" "$HOME/tools/gramgrep/bin/python"
        cat > "$HOME/tools/gramgrep/uv-receipt.toml" <<RECEIPT
[tool]
requirements = [{name="gramgrep", url="https://github.com/kxddry/gramgrep/archive/$REVISION.tar.gz"}]
python = "3.13"
entrypoints = [{name="gramgrep", install-path="$HOME/tool bin/gramgrep", from="gramgrep"}]
RECEIPT
        cp "$HOME/bin/cli" "$HOME/tools/gramgrep/bin/gramgrep"
        ln -s "$HOME/tools/gramgrep/bin/gramgrep" "$HOME/tool bin/gramgrep"
        ;;
    "tool uninstall --quiet --offline --no-config gramgrep")
        echo "$*" >> "$HOME/calls"
        if [[ -z "${LEAVE_TOOL:-}" ]]; then
            unlink "$HOME/tool bin/gramgrep"
            mv "$HOME/tools/gramgrep" "$HOME/uninstalled"
        fi
        ;;
    *) exit 1 ;;
esac""",
    )
    if bootstrap:
        (commands / "uv").replace(commands / "uv-template")
        stub(
            "curl",
            """
if [[ "$*" == *"/tags?per_page=100" ]]; then printf "%s" "$REFS"; exit; fi
echo download >> "$HOME/calls"
cat <<'UV'
set -eu
test "$UV_NO_MODIFY_PATH" = 1
mkdir -p "$UV_INSTALL_DIR"
cp "$HOME/bin/uv-template" "$UV_INSTALL_DIR/uv"
UV
exit "${DOWNLOAD_EXIT:-0}"
""",
        )
    stub(
        "cli",
        """
echo "$*" >> "$HOME/calls"
case "$1" in
    --version) echo "gramgrep $VERSION" ;;
    --help) echo "${HELP_TEXT:-legacy}" ;;
    doctor) [[ "$PWD" == "$HOME/.config/gramgrep" ]] ;;
    config|setup) exit 0 ;;
    stop) exit "${STOP_EXIT:-0}" ;;
    *) exit 1 ;;
esac""",
    )
    result = subprocess.run(
        ["/bin/bash", "-s", "--", *args],
        input=SCRIPT.read_text(),
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": f"{commands}:/usr/bin:/bin",
            "REFS": json.dumps(refs),
            "VERSION": version,
            "REVISION": COMMIT,
            "PYTHON_EXE": sys.executable,
            **env,
        },
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result, (home / "calls").read_text().splitlines()


def test_install_pins_latest_stable_commit_without_a_terminal(tmp_path):
    refs = [
        {"name": "v2.0.0-rc.1", "commit": {"sha": "b" * 40}},
        {"name": "v1.9.9", "commit": {"sha": "d" * 40}},
        *STABLE,
    ]
    result, calls = install(tmp_path, refs=refs)
    assert result.returncode == 0, result.stderr
    assert calls[0].endswith(f"gramgrep @ {REPOSITORY}/archive/{COMMIT}.tar.gz")
    assert calls[1:] == ["--version", "--help"]
    assert "same command" in result.stdout and "cd " not in result.stdout


@pytest.mark.parametrize(
    "refs", [[], [{"name": "v1.0.0-beta"}], [{"name": "v1.2.3", "commit": {"sha": "bad"}}]]
)
def test_install_rejects_missing_or_invalid_stable_ref(tmp_path, refs):
    result, calls = install(tmp_path, refs=refs)
    assert result.returncode != 0
    assert not calls


def test_install_checks_version_even_without_setup(tmp_path):
    result, calls = install(tmp_path, "--no-setup", version="1.9.9")
    assert result.returncode != 0
    assert calls[-2:] == ["--version", "tool uninstall --quiet --offline --no-config gramgrep"]
    assert not (tmp_path / "tools/gramgrep").exists()
    assert not (tmp_path / ".config").exists()
    assert install(tmp_path, "--no-setup")[0].returncode == 0


def test_install_refuses_unrelated_executable(tmp_path):
    executable = tmp_path / "tool bin/gramgrep"
    executable.parent.mkdir()
    executable.write_text('#!/bin/bash\nset -euo pipefail\necho ran >> "$HOME/calls"\n')
    executable.chmod(0o700)
    result, calls = install(tmp_path)
    assert result.returncode != 0
    assert not calls
    assert not executable.is_symlink()


def test_install_skips_another_uv_package_with_the_same_name(tmp_path):
    result, _ = install(tmp_path, "--no-setup")
    assert result.returncode == 0, result.stderr
    receipt = tmp_path / "tools/gramgrep/uv-receipt.toml"
    receipt.write_text(receipt.read_text().replace("kxddry", "other"))
    result, calls = install(tmp_path)
    assert result.returncode != 0
    assert not calls


def test_install_preserves_existing_config_and_skips_login(tmp_path):
    config = tmp_path / ".config/gramgrep/.env"
    config.parent.mkdir(parents=True)
    config.write_text("TELEGRAM_API_HASH=keep-me\n")
    session = config.with_name("personal.session")
    session.write_bytes(b"existing")
    result, calls = install(tmp_path, "--no-setup")
    assert result.returncode == 0, result.stderr
    assert calls[1:] == ["--version"]
    result, calls = install(tmp_path)
    assert result.returncode == 0, result.stderr
    assert not any(call.startswith("tool install") for call in calls)
    assert not any(call.startswith("init") for call in calls)
    assert [call.split()[0] for call in calls[-2:]] == ["doctor", "config"]
    assert "--offline" in calls[-2] and "--mode stdio" in calls[-1]
    assert config.read_text() == "TELEGRAM_API_HASH=keep-me\n"
    assert session.read_bytes() == b"existing"
    assert "keep-me" not in result.stdout + result.stderr


def test_preview_install_and_remove_are_read_only(tmp_path):
    result, calls = install(tmp_path, "--dry-run", "--client", "codex", refs="")
    assert result.returncode == 0 and not calls
    assert "codex" in result.stdout and "Would install" in result.stdout
    assert "\033" not in result.stdout
    assert not (tmp_path / "tools").exists()
    assert not (tmp_path / ".config").exists()
    result, calls = install(tmp_path, "--uninstall", refs="")
    assert result.returncode == 0 and not calls
    assert "already absent" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ("--client",),
        ("--client", "invalid"),
        ("--no-setup", "--client", "cursor"),
        ("--uninstall", "--no-setup"),
        ("--uninstall", "--client", "t3-code"),
        ("--uninstall", "--unknown"),
    ],
)
def test_invalid_options_leave_installation_alone(tmp_path, args):
    result, calls = install(tmp_path, *args)
    assert result.returncode != 0 and not calls


def test_uninstall_preserves_accounts_and_database(tmp_path):
    assert install(tmp_path, "--no-setup")[0].returncode == 0
    prefix = tmp_path / "tools/gramgrep"
    (prefix / ".gramgrep-runtime").mkdir()
    data = tmp_path / ".config/gramgrep"
    for name in (
        ".env",
        "personal.session",
        "data/mirror.sqlite3",
        "data/mirror.sqlite3-wal",
        "other.txt",
        "clients.json",
    ):
        item = data / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"keep-me")
    result, calls = install(tmp_path, "--uninstall", "--dry-run", refs="")
    assert result.returncode == 0 and not calls
    assert "Would remove" in result.stdout and str(prefix) in result.stdout
    assert "stop" in result.stdout and "keep-me" not in result.stdout
    result, calls = install(tmp_path, "--uninstall", refs="", STOP_EXIT="1")
    assert result.returncode and calls == ["stop"]
    assert prefix.exists()
    result, calls = install(tmp_path, "--uninstall", refs="")
    assert result.returncode == 0, result.stderr
    assert calls == [
        "stop",
        "setup --disconnect all",
        "tool uninstall --quiet --offline --no-config gramgrep",
    ]
    assert "Uninstalled" in result.stdout and "keep-me" not in result.stdout
    assert not prefix.exists() and not (tmp_path / "tool bin/gramgrep").is_symlink()
    assert [p.read_bytes() for p in data.rglob("*") if p.is_file()] == [b"keep-me"] * 6
    result, calls = install(tmp_path, "--uninstall")
    assert result.returncode == 0 and not calls


@pytest.mark.parametrize("damage", ["fork", "entry", "extra", "missing", "link", "malformed"])
def test_uninstall_and_reinstall_refuse_damaged_tool(tmp_path, damage):
    assert install(tmp_path, "--no-setup")[0].returncode == 0
    prefix = tmp_path / "tools/gramgrep"
    entry = tmp_path / "tool bin/gramgrep"
    receipt = prefix / "uv-receipt.toml"
    if damage == "fork":
        receipt.write_text(receipt.read_text().replace("kxddry", "other"))
    if damage == "entry":
        receipt.write_text(receipt.read_text().replace("tool bin", "another bin"))
    if damage == "extra":
        receipt.write_text(receipt.read_text().replace("}]", '}, {name="extra"}]', 1))
    if damage == "missing":
        entry.unlink()
    if damage == "link":
        prefix.rename(tmp_path / "other")
        prefix.symlink_to(tmp_path / "other")
    if damage == "malformed":
        receipt.write_text("invalid-secret-receipt")
    for args in (("--uninstall",), ()):
        result, calls = install(tmp_path, *args)
        assert result.returncode and not calls and prefix.exists()
        assert "invalid-secret-receipt" not in result.stdout + result.stderr


def test_false_success_and_wrong_commit_are_rejected(tmp_path):
    result, calls = install(tmp_path, REVISION="b" * 40)
    assert result.returncode and len(calls) == 1
    assert "revision" in result.stderr
    result, calls = install(tmp_path, "--uninstall", LEAVE_TOOL="1")
    assert result.returncode and "Uninstalled" not in result.stdout
    assert "incomplete" in result.stderr


def test_dependency_overrides_and_unsafe_config(tmp_path):
    result, calls = install(tmp_path, UV_CONSTRAINT="untrusted")
    assert result.returncode and not calls
    config = tmp_path / ".config/gramgrep"
    config.mkdir(parents=True)
    (config / ".env").symlink_to(tmp_path / "other")
    result, calls = install(tmp_path)
    assert result.returncode and calls[1:] == ["--version"]
    assert not (tmp_path / "other").exists()


def test_client_selection_for_both_generations(tmp_path):
    (tmp_path / ".config/gramgrep").mkdir(parents=True)
    (tmp_path / ".config/gramgrep/.env").touch()
    legacy = "  init     Interactive Telegram login wizard and .env setup\n  auth     Alias for init"
    result, calls = install(tmp_path, "--client", "t3-code", HELP_TEXT=legacy)
    assert (
        result.returncode == 0
        and calls[-1] == f"config --mode stdio --client t3-code --env-file {tmp_path}/.config/gramgrep/.env"
    )
    result, calls = install(tmp_path, "--client", "codex", HELP_TEXT="  setup    Sign in")
    assert result.returncode == 0 and calls == ["--version", "--help", "setup --client codex"]


def test_missing_uv_never_bootstraps_on_preview_or_uninstall(tmp_path):
    result, calls = install(tmp_path, "--dry-run", bootstrap=True)
    assert result.returncode == 0 and not calls and "Would install uv" in result.stdout
    result, calls = install(tmp_path, "--uninstall", bootstrap=True)
    assert result.returncode and not calls and "Cannot locate uv" in result.stderr
    uv = tmp_path / ".local/bin/uv"
    result, calls = install(tmp_path, "--no-setup", bootstrap=True, DOWNLOAD_EXIT="18")
    assert result.returncode and calls == ["download"] and not uv.exists()
    result, calls = install(tmp_path, "--no-setup", bootstrap=True)
    assert result.returncode == 0 and calls[0] == "download" and uv.exists()
    result, calls = install(tmp_path, "--uninstall", bootstrap=True, refs="")
    assert result.returncode == 0 and calls == ["tool uninstall --quiet --offline --no-config gramgrep"]
    assert uv.exists() and not (tmp_path / ".config").exists()


def test_same_piped_command_reopens_setup_and_confirms_removal(tmp_path):
    # pexpect calls forkpty, which requires a single-threaded parent on macOS.
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as worker:
        worker.submit(_terminal_flow, tmp_path).result()


def _terminal_flow(tmp_path):
    import pexpect

    # The installer arrives via a pipe. Only the operator's answers come from /dev/tty.
    assert install(tmp_path, "--no-setup")[0].returncode == 0
    other = tmp_path / "unrelated project"
    other.mkdir()
    (other / ".env").write_text("leave this alone")
    config = tmp_path / ".config/gramgrep"
    config.mkdir(parents=True)
    (config / ".env").write_text("session settings")

    def rerun(action, confirmation=None):
        with pexpect.spawn(
            "/bin/bash",
            ["-c", 'cat "$1" | /bin/bash', "bash", str(SCRIPT)],
            cwd=str(other),
            env={"HOME": str(tmp_path), "PATH": f"{tmp_path}/bin:/usr/bin:/bin", "VERSION": "1.10.0"},
            encoding="utf-8",
            timeout=10,
        ) as child:
            child.expect_exact("Choose [1]")
            child.sendline(action)
            if confirmation is not None:
                child.expect_exact("Uninstall gramgrep? [y/N]")
                child.sendline(confirmation)
            child.expect(pexpect.EOF)
        assert child.exitstatus == 0

    exe = tmp_path / "tool bin/gramgrep"
    rerun("")
    assert f"doctor --offline --env-file {config}/.env" in (tmp_path / "calls").read_text()
    rerun("2", "")
    assert exe.exists()
    rerun("2", "y")
    assert not exe.is_symlink()
    assert (config / ".env").read_text() == "session settings"
    assert (other / ".env").read_text() == "leave this alone"
