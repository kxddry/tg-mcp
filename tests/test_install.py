"""Exercise the piped installer without a terminal, network, or real uv installation."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tg_mcp.updates import REPOSITORY

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Bash installer for macOS and Linux")

SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"
COMMIT = "a3" * 20
STABLE = f"{COMMIT}\trefs/tags/v1.10.0\n"


def install(home, *args, refs=STABLE, version="1.10.0"):
    commands = home / "bin"
    commands.mkdir(exist_ok=True)
    (home / "tool bin").mkdir(exist_ok=True)
    (home / "calls").write_text("")

    def stub(name, body):
        executable = commands / name
        executable.write_text("#!/bin/bash\nset -euo pipefail\n" + body + "\n")
        executable.chmod(0o700)

    stub("curl", "exit 1")
    stub("git", '[[ "$1" == ls-remote ]] && printf "%s" "$REFS"')
    stub(
        "uv",
        """
case "$*" in
    "tool dir") echo "$HOME/tools" ;;
    "tool dir --bin") echo "$HOME/tool bin" ;;
    "tool install "*)
        echo "$*" >> "$HOME/calls"
        mkdir -p "$HOME/tools/tg-mcp/bin"
        ln -s "$PYTHON_EXE" "$HOME/tools/tg-mcp/bin/python"
        echo '[tool]' > "$HOME/tools/tg-mcp/uv-receipt.toml"
        echo 'requirements = [{name="tg-mcp", git="https://github.com/kxddry/tg-mcp?rev=abc"}]' >> "$HOME/tools/tg-mcp/uv-receipt.toml"
        cp "$HOME/bin/cli" "$HOME/tools/tg-mcp/bin/tg-mcp"
        ln -s "$HOME/tools/tg-mcp/bin/tg-mcp" "$HOME/tool bin/tg-mcp"
        ;;
    *) exit 1 ;;
esac""",
    )
    stub(
        "cli",
        """
echo "$*" >> "$HOME/calls"
case "$1" in
    --version) echo "tg-mcp $VERSION" ;;
    doctor|config) exit 0 ;;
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
            "REFS": refs,
            "VERSION": version,
            "PYTHON_EXE": sys.executable,
        },
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result, (home / "calls").read_text().splitlines()


@pytest.mark.parametrize("annotated", [False, True])
def test_install_pins_latest_stable_commit_without_a_terminal(tmp_path, annotated):
    refs = f"{'b' * 40}\trefs/tags/v2.0.0-rc.1\n"
    if annotated:
        refs += f"{COMMIT}\trefs/tags/v1.10.0^{{}}\n{'c' * 40}\trefs/tags/v1.10.0\n"
    else:
        refs += STABLE
    refs += f"{'d' * 40}\trefs/tags/v1.9.9\n"
    result, calls = install(tmp_path, refs=refs)
    assert result.returncode == 0, result.stderr
    assert f"git+{REPOSITORY}@{COMMIT}" in calls[0].split()
    assert calls[1:] == ["--version"]
    assert "init" in result.stdout + result.stderr


@pytest.mark.parametrize("refs", ["", f"{COMMIT}\trefs/tags/v1.0.0-beta\n", "bad\trefs/tags/v1.2.3\n"])
def test_install_rejects_missing_or_invalid_stable_ref(tmp_path, refs):
    result, calls = install(tmp_path, refs=refs)
    assert result.returncode != 0
    assert not calls


def test_install_checks_version_even_without_setup(tmp_path):
    result, calls = install(tmp_path, "--no-setup", version="1.9.9")
    assert result.returncode != 0
    assert calls[-1] == "--version"


def test_install_refuses_unrelated_executable(tmp_path):
    executable = tmp_path / "tool bin/tg-mcp"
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
    receipt = tmp_path / "tools/tg-mcp/uv-receipt.toml"
    receipt.write_text(receipt.read_text().replace("kxddry", "other"))
    result, calls = install(tmp_path)
    assert result.returncode != 0
    assert not calls


def test_install_preserves_existing_config_and_skips_login(tmp_path):
    config = tmp_path / ".config/tg-mcp/.env"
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
