"""Run the Windows installer with offline stand-ins for Git, uv and the Telegram CLI."""

import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install.ps1"
SHELLS = ["powershell.exe", "pwsh.exe"] if os.name == "nt" else ["pwsh"]
SHA = "a3" * 20
REFS = f"{SHA}\trefs/tags/v1.10.0\n"

# Reuse the installed entry point so even the stubs are native Windows executables.
STUB = """
import os
import shutil
import sys
from pathlib import Path

def main():
    home = Path(os.environ["USERPROFILE"])
    bin_dir, tools = home / "bin", home / "tools"
    name, args = Path(sys.argv[0]).stem, sys.argv[1:]
    if name == "git":
        assert args[0] == "ls-remote"
        print(os.environ["REFS"], end="")
        return
    if name == "uv" and args[:2] == ["tool", "dir"]:
        print(bin_dir if "--bin" in args else tools)
        return
    with (home / "calls").open("a", encoding="utf-8") as log:
        print(name, *args, file=log)
    if name == "uv":
        assert args[:2] == ["tool", "install"]
        shutil.copy(tools / "tg-mcp/Scripts/tg-mcp.exe", bin_dir)
    elif name == "tg-mcp" and args == ["--version"]:
        print("tg-mcp", os.environ["VERSION"])
    elif name != "tg-mcp" or args[0] not in ("config", "doctor"):
        return 2
"""


@pytest.fixture(params=SHELLS)
def installer(tmp_path, request):
    shell = shutil.which(request.param)
    if not shell:
        pytest.skip(f"{request.param} unavailable")
    home = tmp_path / "Test пользователь"
    commands = home / "bin"
    commands.mkdir(parents=True)
    other = home / "Other tools"
    other.mkdir()
    package = home / "tg_mcp"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "cli.py").write_text(STUB)
    prefix = home / "tools/tg-mcp"
    scripts = prefix / "Scripts"
    if os.name == "nt":
        venv.create(prefix, with_pip=False)
    else:
        scripts.mkdir(parents=True)
        (scripts / "python.exe").symlink_to(sys.executable)
    launcher = Path(sys.executable).with_name("tg-mcp.exe" if os.name == "nt" else "tg-mcp")
    for destination in (commands / "git.exe", commands / "uv.exe", scripts / "tg-mcp.exe"):
        shutil.copy(launcher, destination)
    # Windows commonly has more than one Git or uv executable on PATH.
    for binary in ("git.exe", "uv.exe"):
        (other / binary).write_bytes(b"Should not run")
        (other / binary).chmod(0o700)
    (prefix / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{name="tg-mcp", git="https://github.com/kxddry/tg-mcp?rev=abc"}]\n'
    )

    def run(*, refs=REFS, version="1.10.0", no_setup=False):
        calls = home / "calls"
        calls.write_text("")
        source = "Get-Content -Raw -LiteralPath $env:INSTALLER"
        command = (
            f"& ([scriptblock]::Create(({source}))) -NoSetup" if no_setup else f"{source} | Invoke-Expression"
        )
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env={
                **os.environ,
                "USERPROFILE": str(home),
                "PATH": os.pathsep.join((str(commands), str(other), os.environ["PATH"])),
                "PYTHONPATH": str(home),
                "INSTALLER": str(SCRIPT),
                "REFS": refs,
                "VERSION": version,
            },
        )
        return result, calls.read_text(encoding="utf-8").splitlines()

    return home, run


def test_select_stable_windows_release_and_preserve_config(installer):
    home, run = installer
    refs = (
        f"{'b' * 40}\trefs/tags/v1.9.9\n"
        f"{SHA}\trefs/tags/v1.10.0^{{}}\n"
        f"{'c' * 40}\trefs/tags/v1.10.0\n"
        f"{'d' * 40}\trefs/tags/v2.0.0-rc.1\n"
    )
    result, calls = run(refs=refs, no_setup=True)
    assert result.returncode == 0, result.stderr
    assert calls[0].endswith(f"git+https://github.com/kxddry/tg-mcp@{SHA}")
    assert calls[1:] == ["tg-mcp --version"]
    config = home / ".config/tg-mcp/.env"
    assert not config.parent.exists()
    result, calls = run()
    assert result.returncode == 0, result.stderr
    assert calls == ["tg-mcp --version"]
    config.write_text("TELEGRAM_API_HASH=keep-me\n")
    result, calls = run()
    assert result.returncode == 0, result.stderr
    assert calls == ["tg-mcp --version", "tg-mcp doctor --offline", "tg-mcp config --mode stdio"]
    assert config.read_text() == "TELEGRAM_API_HASH=keep-me\n"
    assert "keep-me" not in result.stdout + result.stderr


def test_windows_installer_rejects_bad_release(installer):
    _, run = installer
    result, calls = run(refs="bad\trefs/tags/v1.10.0\n")
    assert result.returncode and not calls
    result, calls = run(version="1.9.9")
    assert result.returncode and calls[-1] == "tg-mcp --version"


def test_windows_installer_avoids_pre_windows_tag(installer):
    _, run = installer
    result, calls = run(refs=f"{SHA}\trefs/tags/v1.5.0\n", version="1.5.0", no_setup=True)
    assert result.returncode == 0, result.stderr
    target = calls[0].rsplit("@", 1)[1]
    assert re.fullmatch("[0-9a-f]{40}", target) and target != SHA
    assert "Windows preview" in result.stdout


def test_windows_installer_rejects_foreign_launcher_and_source(installer):
    home, run = installer
    (home / "bin/tg-mcp.exe").write_bytes(b"other")
    result, calls = run()
    assert result.returncode and not calls
    shutil.copy(home / "tools/tg-mcp/Scripts/tg-mcp.exe", home / "bin")
    receipt = home / "tools/tg-mcp/uv-receipt.toml"
    receipt.write_text(receipt.read_text().replace("kxddry", "other"))
    result, calls = run()
    assert result.returncode and not calls
