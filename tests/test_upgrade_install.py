"""Upgrade the running uv launcher against two local releases, including on Windows."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest

PROJECT = """\
[project]
name = "tg-mcp"
version = "{version}"
requires-python = ">=3.13"

[project.scripts]
tg-mcp = "tg_mcp.cli:main"

[build-system]
requires = ["uv_build"]
build-backend = "uv_build"

[tool.uv.build-backend]
module-root = ""
"""


@pytest.mark.parametrize("launcher", ["git", "uv-tool"] + (["private"] if os.name == "nt" else []))
def test_upgrade_running_launcher(tmp_path, launcher):
    kind = "uv-tool" if launcher == "private" else launcher
    source, work = tmp_path / "source", tmp_path / "work"
    tools, bin_dir = tmp_path / "tool dir", tmp_path / "tool bin"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "GIT_", "PYTHON", "VIRTUAL_ENV"))}
    env.update(
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(bin_dir),
        UV_CACHE_DIR=str(tmp_path / "cache"),
        UV_OFFLINE="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )

    def run(*cmd, cwd=source):
        result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=60)
        if result.returncode:
            pytest.fail(
                f"{cmd[0]} exited with {result.returncode}: {result.stdout[-800:]!r} {result.stderr[-800:]!r}"
            )
        return result.stdout.decode("utf-8").strip()

    package = source / "tg_mcp"
    package.mkdir(parents=True)
    for module in ("cli.py", "cli_update.py", "config.py", "updates.py"):
        shutil.copy(Path(__file__).parents[1] / "tg_mcp" / module, package)
    (source / ".gitignore").write_text(".venv/\n.env\n__pycache__/\n")
    (source / ".python-version").write_text(sys.executable, encoding="utf-8")
    # Share pytest's installed dependencies and substitute only the release discovery endpoint.
    with (package / "updates.py").open("a", encoding="utf-8") as file:
        file.write(f"""
import os
REPOSITORY = {source.as_uri()!r}
async def fetch_latest():
    return Release(Version("20.0.0"), os.environ["RELEASE_COMMIT"])
""")
    run("git", "init", "--initial-branch=main")
    run("git", "config", "user.name", "test")
    run("git", "config", "user.email", "test@example.invalid")

    def commit(version):
        (source / "pyproject.toml").write_text(PROJECT.format(version=version))
        (package / "__init__.py").write_text(
            f"import sys\nsys.path.append({sysconfig.get_path('purelib')!r})\n__version__ = {version!r}\n",
            encoding="utf-8",
        )
        run("uv", "lock")
        run("git", "add", ".")
        run("git", "commit", "--no-gpg-sign", "-m", version)
        return run("git", "rev-parse", "HEAD")

    before = commit("1.0.0")
    if kind == "uv-tool":
        work.mkdir()
        run(
            "uv",
            "tool",
            "install",
            "--no-config",
            "--python",
            sys.executable,
            f"git+{source.as_uri()}@{before}",
        )
    else:
        run("git", "clone", "--no-tags", source.as_uri(), work)
        run("uv", "sync", "--locked", cwd=work)
        bin_dir = work / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    executable = bin_dir / ("tg-mcp.exe" if os.name == "nt" else "tg-mcp")
    entry = tools / "tg-mcp/Scripts/tg-mcp.exe" if launcher == "private" else executable
    assert run(entry, "--version", cwd=work) == "tg-mcp 1.0.0"
    # Different lengths avoid timestamp-based .pyc reuse on a sub-second fast-forward.
    target = commit("20.0.0")
    run("git", "tag", "--no-sign", "v20.0.0")
    env["RELEASE_COMMIT"] = target
    (work / ".env").write_text("private")
    report = json.loads(run(entry, "update", "--apply", "--json", cwd=work))
    assert report["status"] == "updated" and report["installation"] == kind
    assert report["commit"] == target and report["current"] == "20.0.0"
    assert run(executable, "--version", cwd=work) == "tg-mcp 20.0.0"
    assert (work / ".env").read_text() == "private"
    if kind == "git":
        assert run("git", "rev-parse", "HEAD", cwd=work) == target
    else:
        receipt = tomllib.loads((tools / "tg-mcp/uv-receipt.toml").read_text(encoding="utf-8"))
        assert receipt["tool"]["requirements"][0]["git"].endswith(f"?rev={target}")
