"""Run the Windows installer with offline stand-ins for Git, uv and the Telegram CLI."""

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install.ps1"
SHELLS = ["powershell.exe", "pwsh.exe"] if os.name == "nt" else ["pwsh"]
SHA = "a3" * 20
PREVIEW = "30d5ed091cfa73a05832025de9cc1e866d5942f1"
REFS = [{"name": "v1.10.0", "commit": {"sha": SHA}}]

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
        raise AssertionError("The installer must work without Git.")
    if name == "uv" and args[:2] == ["tool", "dir"]:
        print(bin_dir if "--bin" in args else tools)
        return
    with (home / "calls").open("a", encoding="utf-8") as log:
        print(name, *args, file=log)
    if name == "uv" and args == ["tool", "uninstall", "--quiet", "--offline", "--no-config", "gramgrep"]:
        if not os.environ.get("LEAVE_TOOL"):
            (bin_dir / "gramgrep.exe").unlink()
            shutil.rmtree(tools / "gramgrep")
        return
    if name == "uv":
        assert args[:2] == ["tool", "install"]
        prefix = tools / "gramgrep"
        if prefix.exists():
            shutil.copy(home / "package/uv-receipt.toml", prefix)
        else:
            shutil.copytree(home / "package", prefix, symlinks=True)
        receipt = prefix / "uv-receipt.toml"
        url = args[-1].removeprefix('gramgrep @ ')
        receipt.write_text(receipt.read_text(encoding="utf-8").replace('git = "https://github.com/kxddry/gramgrep?rev=' + os.environ["SHA"], 'url = "' + url), encoding="utf-8")
        shutil.copy(prefix / "Scripts/gramgrep.exe", bin_dir)
        (prefix / "version").write_text(os.environ["VERSION"])
    elif name == "gramgrep" and args == ["--version"]:
        print("gramgrep", (tools / "gramgrep/version").read_text())
    elif name == "gramgrep" and args == ["--help"]:
        print(os.environ.get("HELP_TEXT", "legacy"))
    elif name == "gramgrep" and args == ["stop"]:
        return int(os.environ.get("STOP_EXIT", 0))
    elif name == "gramgrep" and args[0] == "doctor":
        assert Path.cwd().samefile(home / ".config/gramgrep")
    elif name != "gramgrep" or args[0] not in ("config", "doctor", "setup"):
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
    package = home / "gramgrep"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "cli.py").write_text(STUB)
    prefix = home / "package"
    scripts = prefix / "Scripts"
    if os.name == "nt":
        venv.create(prefix, with_pip=False)
    else:
        scripts.mkdir(parents=True)
        (scripts / "python.exe").symlink_to(sys.executable)
    launcher = Path(sys.executable).with_name("gramgrep.exe" if os.name == "nt" else "gramgrep")
    for destination in (commands / "git.exe", commands / "uv.exe", scripts / "gramgrep.exe"):
        shutil.copy(launcher, destination)
    # Windows commonly has more than one Git or uv executable on PATH.
    for binary in ("git.exe", "uv.exe"):
        (other / binary).write_bytes(b"Should not run")
        (other / binary).chmod(0o700)
    executable = json.dumps(str(commands / "gramgrep.exe"))
    (prefix / "uv-receipt.toml").write_text(
        f'[tool]\nrequirements = [{{ name = "gramgrep", git = "https://github.com/kxddry/gramgrep?rev={SHA}" }}]\n'
        'python = "3.13"\n'
        f'entrypoints = [{{ name = "gramgrep.exe", install-path = {executable}, from = "gramgrep" }}]\n',
        encoding="utf-8",
    )

    def run(options="", *, refs=REFS, version="1.10.0", no_setup=False, **env):
        calls = home / "calls"
        calls.write_text("")
        source = "Get-Content -Raw -LiteralPath $env:INSTALLER"
        if no_setup:
            options += " -NoSetup"
        command = (
            f"& ([scriptblock]::Create(({source}))) {options}" if options else f"{source} | Invoke-Expression"
        )
        # Only the public release metadata call is mocked.
        command = "function Invoke-RestMethod { $env:REFS | ConvertFrom-Json }; " + command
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
                "REFS": json.dumps(refs),
                "SHA": SHA,
                "VERSION": version,
                **env,
            },
        )
        return result, calls.read_text(encoding="utf-8").splitlines()

    return home, run


def test_select_stable_windows_release_and_preserve_config(installer):
    home, run = installer
    refs = [
        {"name": "v1.9.9", "commit": {"sha": "b" * 40}},
        *REFS,
        {"name": "v2.0.0-rc.1", "commit": {"sha": "d" * 40}},
    ]
    result, calls = run(refs=refs, no_setup=True)
    assert result.returncode == 0, result.stderr
    assert calls[0].endswith(f"gramgrep @ https://github.com/kxddry/gramgrep/archive/{SHA}.tar.gz")
    assert calls[1:] == ["gramgrep --version"]
    config = home / ".config/gramgrep/.env"
    assert not config.parent.exists()
    result, calls = run()
    assert result.returncode == 0, result.stderr
    assert calls == ["gramgrep --version", "gramgrep --help"]
    config.write_text("TELEGRAM_API_HASH=keep-me\n")
    result, calls = run()
    assert result.returncode == 0, result.stderr
    assert calls == [
        "gramgrep --version",
        "gramgrep --help",
        f"gramgrep doctor --offline --env-file {config}",
        f"gramgrep config --mode stdio --env-file {config}",
    ]
    assert config.read_text() == "TELEGRAM_API_HASH=keep-me\n"
    assert "keep-me" not in result.stdout + result.stderr


def test_windows_installer_rejects_bad_release(installer):
    _, run = installer
    result, calls = run(refs=[{"name": "v1.10.0", "commit": {"sha": "bad"}}])
    assert result.returncode and not calls
    result, calls = run(version="1.9.9")
    assert result.returncode
    assert calls[-2:] == ["gramgrep --version", "uv tool uninstall --quiet --offline --no-config gramgrep"]
    assert run(no_setup=True)[0].returncode == 0


def test_windows_installer_rejects_pre_windows_tags(installer):
    _, run = installer
    refs = [{"name": name, "commit": {"sha": SHA}} for name in ("v1.5.99", "v1.6.0-rc.1")]
    result, calls = run(refs=refs, no_setup=True)
    assert result.returncode and not calls


def install_preview(home, revision=PREVIEW, version="1.5.0"):
    prefix = home / "tools/gramgrep"
    shutil.copytree(home / "package", prefix, symlinks=True)
    shutil.copy(prefix / "Scripts/gramgrep.exe", home / "bin")
    (prefix / "version").write_text(version)
    receipt = prefix / "uv-receipt.toml"
    receipt.write_text(receipt.read_text(encoding="utf-8").replace(SHA, revision), encoding="utf-8")
    return receipt


@pytest.mark.parametrize("no_setup", [True, False])
def test_windows_installer_migrates_preview_once(installer, no_setup):
    home, run = installer
    install_preview(home)
    config = home / ".config/gramgrep"
    config.mkdir(parents=True)
    (config / ".env").write_text("TELEGRAM_API_HASH=keep-me\n")
    (config / "personal.session").write_bytes(b"keep-me")
    refs = [{"name": "v1.6.0", "commit": {"sha": SHA}}]
    result, calls = run(refs=refs, version="1.6.0", no_setup=no_setup)
    assert result.returncode == 0, result.stderr
    assert calls[:2] == [
        "gramgrep --version",
        f"uv tool install --quiet --no-config --python 3.13 gramgrep @ https://github.com/kxddry/gramgrep/archive/{SHA}.tar.gz",
    ]
    env_file = config / ".env"
    setup = (
        []
        if no_setup
        else [
            "gramgrep --help",
            f"gramgrep doctor --offline --env-file {env_file}",
            f"gramgrep config --mode stdio --env-file {env_file}",
        ]
    )
    assert calls[2:] == ["gramgrep --version", *setup]
    assert (config / ".env").read_text() == "TELEGRAM_API_HASH=keep-me\n"
    assert (config / "personal.session").read_bytes() == b"keep-me"
    assert "keep-me" not in result.stdout + result.stderr
    result, calls = run(no_setup=True)
    assert result.returncode == 0, result.stderr
    assert calls == ["gramgrep --version"]
    assert "Keeping gramgrep 1.6.0" in result.stdout


@pytest.mark.parametrize(("revision", "version"), [(SHA, "1.5.0"), (PREVIEW, "1.6.0")])
def test_windows_installer_keeps_non_preview(installer, revision, version):
    home, run = installer
    install_preview(home, revision, version)
    result, calls = run(no_setup=True)
    assert result.returncode == 0, result.stderr
    assert calls == ["gramgrep --version"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("kxddry", "other"),
        (" }]", ' }, { name = "extra" }]'),
        ('git = "', 'extras = ["custom"], git = "'),
        ('python = "3.13"', 'python = "3.14"'),
        ("[tool]", '[tool.options]\nresolution = "lowest"\n[tool]'),
        ('gramgrep.exe", from', 'another.exe", from'),
        ('from = "gramgrep"', 'from = "other"'),
    ],
)
def test_windows_installer_rejects_customized_preview(installer, before, after):
    home, run = installer
    receipt = install_preview(home)
    receipt.write_text(receipt.read_text(encoding="utf-8").replace(before, after, 1), encoding="utf-8")
    result, calls = run()
    assert result.returncode and not calls


def test_windows_installer_avoids_dependency_overrides(installer, monkeypatch):
    home, run = installer
    install_preview(home)
    monkeypatch.setenv("UV_OVERRIDE", "custom.txt")
    result, calls = run()
    assert result.returncode and calls == ["gramgrep --version"]


def test_windows_installer_rejects_foreign_or_missing_launcher(installer):
    home, run = installer
    install_preview(home)
    launcher = home / "bin/gramgrep.exe"
    launcher.write_bytes(b"other")
    result, calls = run()
    assert result.returncode and not calls
    launcher.unlink()
    result, calls = run()
    assert result.returncode and not calls


def test_standalone_installers_use_identical_receipt_checks():
    bash = SCRIPT.with_name("install.sh").read_text(encoding="utf-8")
    powershell = SCRIPT.read_text(encoding="utf-8")
    check = bash.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    assert check == powershell.split("$check = @'\n", 1)[1].split("\n'@", 1)[0]


def test_preview_and_client_selection(installer):
    home, run = installer
    result, calls = run("-DryRun -Client Codex", refs="")
    assert result.returncode == 0 and not calls
    assert "codex" in result.stdout and "Would install" in result.stdout
    assert not (home / ".config").exists()
    assert not (home / "tools").exists()
    result, calls = run("-Client T3-Code", HELP_TEXT="  setup    Sign in")
    assert result.returncode == 0, result.stderr
    assert calls[-1] == "gramgrep setup --client t3-code"
    result, calls = run("-Client codex -Uninstall")
    assert result.returncode and not calls


def test_uninstall_stops_only_on_apply_and_preserves_personal_data(installer):
    home, run = installer
    assert run(no_setup=True)[0].returncode == 0
    prefix = home / "tools/gramgrep"
    (prefix / ".gramgrep-runtime").mkdir()
    config = home / ".config/gramgrep"
    config.mkdir(parents=True)
    (config / ".env").write_text("private-api-key")
    (config / "personal.session").write_bytes(b"session")
    (config / "clients.json").write_text("{}")
    result, calls = run("-Uninstall -DryRun", refs="")
    assert result.returncode == 0 and not calls and "Would remove" in result.stdout
    result, calls = run("-Uninstall", refs="", STOP_EXIT="1")
    assert result.returncode and calls == ["gramgrep stop"] and prefix.exists()
    result, calls = run("-Uninstall", refs="", LEAVE_TOOL="1")
    assert result.returncode and "Uninstalled" not in result.stdout and prefix.exists()
    result, calls = run("-Uninstall", refs="")
    assert result.returncode == 0, result.stderr
    assert calls == [
        "gramgrep stop",
        "gramgrep setup --disconnect all",
        "uv tool uninstall --quiet --offline --no-config gramgrep",
    ]
    assert "Uninstalled" in result.stdout and "private-api-key" not in result.stdout
    assert not prefix.exists() and not (home / "bin/gramgrep.exe").exists()
    assert (config / ".env").read_text() == "private-api-key"
    assert (config / "personal.session").read_bytes() == b"session"
    result, calls = run("-Uninstall", refs="")
    assert result.returncode == 0 and "already absent" in result.stdout and not calls


def test_uninstall_protects_the_preview_and_foreign_paths(installer):
    home, run = installer
    receipt = install_preview(home)
    original = receipt.read_text(encoding="utf-8")
    receipt.write_text(original.replace("gramgrep.exe", "other.exe"), encoding="utf-8")
    result, calls = run("-Uninstall")
    assert result.returncode and not calls and receipt.is_file()
    receipt.write_text(original, encoding="utf-8")
    result, calls = run("-Uninstall", refs="")
    assert result.returncode == 0 and calls == ["uv tool uninstall --quiet --offline --no-config gramgrep"]
