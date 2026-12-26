"""Upgrade the running uv launcher against two local releases, including on Windows."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

from gramgrep.updates import REPOSITORY

PROJECT = """\
[project]
name = "gramgrep"
version = "{version}"
requires-python = ">=3.13"

[project.scripts]
gramgrep = "gramgrep.cli:main"

[build-system]
requires = ["uv_build"]
build-backend = "uv_build"

[tool.uv.build-backend]
module-root = ""
"""


HTTP_APP = """\
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from gramgrep import __version__

def create_http_app(cfg, http):
    @asynccontextmanager
    async def lifespan(app):
        with Path("events").open("a") as log:
            print("start", __version__, file=log, flush=True)
            yield
            print("stop", __version__, file=log)

    async def health(request):
        return JSONResponse([__version__, cfg.env_file.name, http.host, logging.getLevelName(logging.getLogger().level)])

    return Starlette(routes=[Route("/healthz", health)], lifespan=lifespan)
"""


def _update_http(tmp_path, entry, run, env, port):
    # The updater runs elsewhere. The new server must reuse the original cwd, config and overrides.
    cwd = tmp_path / "server directory"
    cwd.mkdir()
    config = tmp_path / "account data.env"
    config.write_text(
        "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=test\nTELEGRAM_SESSION_NAME=test\n"
        "TELEGRAM_MCP_HTTP_TOKEN=local-test-token\nMCP_TRANSPORT=stdio\nMCP_HOST=localhost\nMCP_PORT=0\n"
    )
    args = [
        entry,
        "serve",
        "--env-file",
        config,
        "--transport=http",
        "--host=127.0.0.1",
        f"--port={port}",
        "--log-level=WARNING",
    ]
    events = cwd / "events"
    url = f"http://127.0.0.1:{port}/healthz"
    with httpx.Client(transport=httpx.HTTPTransport(retries=6), trust_env=False) as client:
        old = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL)
        try:
            before = client.get(url).raise_for_status().json()
            assert before == ["1.0.0", config.name, "127.0.0.1", "WARNING"]
            output = run(entry, "update", "--apply", "--restart", "--json", cwd=tmp_path)
            assert "local-test-token" not in output
            report = json.loads(output)
            assert report["server"] == "restarted"
            assert old.wait(timeout=5) == 0
            assert httpx.get(url, trust_env=False).raise_for_status().json() == ["20.0.0", *before[1:]]
            assert events.read_text().splitlines() == ["start 1.0.0", "stop 1.0.0", "start 20.0.0"]
        finally:
            try:
                run(entry, "stop", cwd=tmp_path)
            finally:
                if old.poll() is None:
                    old.terminate()
                    old.wait(timeout=5)
        assert events.read_text().splitlines()[-1] == "stop 20.0.0"
        return report


@pytest.mark.parametrize("launcher", ["git", "uv-tool", "http"] + (["private"] if os.name == "nt" else []))
def test_upgrade_running_launcher(tmp_path, launcher, unused_tcp_port):
    kind = "git" if launcher == "git" else "uv-tool"
    source, work = tmp_path / "source", tmp_path / "work"
    tools, bin_dir = tmp_path / "tool dir", tmp_path / "tool bin"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("UV_", "GIT_", "PYTHON", "VIRTUAL_ENV", "TG_", "MCP_", "TELEGRAM_"))
        and k not in {"INVOCATION_ID", "NOTIFY_SOCKET", "JOURNAL_STREAM"}
    }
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

    package = source / "gramgrep"
    shutil.copytree(
        Path(__file__).parents[1] / "gramgrep", package, ignore=shutil.ignore_patterns("__pycache__")
    )
    if launcher in {"http", "uv-tool"}:
        (package / "server.py").write_text("def build_server(cfg): return cfg, None\n")
        (package / "transport.py").write_text(HTTP_APP)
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
            # Process pywin32.pth as well as importing the root of site-packages.
            f"import site\nsite.addsitedir({sysconfig.get_path('purelib')!r})\n__version__ = {version!r}\n",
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
    executable = bin_dir / ("gramgrep.exe" if os.name == "nt" else "gramgrep")
    entry = tools / "gramgrep/Scripts/gramgrep.exe" if launcher == "private" else executable
    assert run(entry, "--version", cwd=work) == "gramgrep 1.0.0"
    # Different lengths avoid timestamp-based .pyc reuse on a sub-second fast-forward.
    target = commit("20.0.0")
    run("git", "tag", "--no-sign", "v20.0.0")
    env["RELEASE_COMMIT"] = target
    (work / ".env").write_text("private")
    if launcher == "http":
        report = _update_http(tmp_path, entry, run, env, unused_tcp_port)
    else:
        report = json.loads(run(entry, "update", "--apply", "--json", cwd=work))
    assert report["status"] == "updated" and report["installation"] == kind
    assert report["commit"] == target and report["current"] == "20.0.0"
    assert run(executable, "--version", cwd=work) == "gramgrep 20.0.0"
    assert (work / ".env").read_text() == "private"
    if kind == "git":
        assert run("git", "rev-parse", "HEAD", cwd=work) == target
    else:
        receipt = tomllib.loads((tools / "gramgrep/uv-receipt.toml").read_text(encoding="utf-8"))
        assert receipt["tool"]["requirements"][0]["git"].endswith(f"?rev={target}")
        if launcher == "uv-tool":
            _installer_round_trip(source, work, env, run, executable, unused_tcp_port)


def _installer_round_trip(source, home, env, run, executable, port):
    """Uninstall an updated tool, then reinstall from the local tag with the original session."""
    windows = os.name == "nt"
    script = Path(__file__).parents[1] / ("install.ps1" if windows else "install.sh")
    local = home / script.name
    local.write_text(
        script.read_text(encoding="utf-8").replace(REPOSITORY, source.as_uri()), encoding="utf-8"
    )
    # setup-uv places managed interpreters outside HOME. Keep its explicit location
    # when isolating user settings, and expose the base Python for system installs.
    python_dir = os.environ.get("UV_PYTHON_INSTALL_DIR") or run("uv", "python", "dir")
    env.update(HOME=str(home), USERPROFILE=str(home), UV_PYTHON_INSTALL_DIR=python_dir)
    binaries = Path(sys.base_prefix) if windows else Path(sys.base_prefix) / "bin"
    env["PATH"] = os.pathsep.join((str(binaries), env["PATH"]))
    config = home / ".config/gramgrep"
    config.mkdir(parents=True)
    (config / ".env").write_text(
        "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=test\nTELEGRAM_SESSION_NAME=personal\n"
    )
    session = config / "personal.session"
    session.write_bytes(b"keep")

    def installer(*args):
        if windows:
            return run(
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", local, *args, cwd=home
            )
        return run("/bin/bash", local, *args, cwd=home)

    remove = "-Uninstall" if windows else "--uninstall"
    args = [executable, "serve", "--env-file", config / ".env", "--transport=http", f"--port={port}"]
    server = subprocess.Popen(args, cwd=home, env=env, stdin=subprocess.DEVNULL)
    try:
        with httpx.Client(transport=httpx.HTTPTransport(retries=6), trust_env=False) as client:
            url = f"http://127.0.0.1:{port}/healthz"
            client.get(url).raise_for_status()
            assert "Would remove" in installer(remove, "-DryRun" if windows else "--dry-run")
            client.get(url).raise_for_status()
        assert executable.is_file()
        assert "Uninstalled" in installer(remove)
        assert server.wait(timeout=5) == 0
        assert (home / "events").read_text().splitlines() == ["start 20.0.0", "stop 20.0.0"]
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)
    assert not executable.exists()
    assert "already absent" in installer(remove)
    # Serve a real GitHub-style archive and tag list on loopback. uv must use
    # the pinned archive with no package index or Git checkout for the install.
    commit = env["RELEASE_COMMIT"]
    public = home / "public"
    (public / "archive").mkdir(parents=True)
    archive = public / "archive" / f"{commit}.tar.gz"
    run("git", "archive", "--prefix=gramgrep/", "-o", archive, commit)
    tags = [{"name": "v20.0.0", "commit": {"sha": commit}}]
    (public / "tags.json").write_text(json.dumps(tags))
    handler = partial(SimpleHTTPRequestHandler, directory=public)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as httpd:
        origin = f"http://127.0.0.1:{httpd.server_port}"
        local.write_text(
            script.read_text(encoding="utf-8")
            .replace(REPOSITORY, origin)
            .replace("https://api.github.com/repos/kxddry/gramgrep/tags", origin + "/tags.json")
            .replace("--proto '=https'", "--proto '=http'"),
            encoding="utf-8",
        )
        env.pop("UV_OFFLINE")
        env.update(UV_NO_INDEX="1", UV_PYTHON_DOWNLOADS="never", NO_PROXY="127.0.0.1")
        thread = Thread(target=httpd.serve_forever)
        thread.start()
        try:
            output = installer("-Client" if windows else "--client", "t3-code")
        finally:
            httpd.shutdown()
            thread.join()
    assert "Verified gramgrep 20.0.0" in output and "## T3 Code" in output
    assert "## Cursor" not in output and session.read_bytes() == b"keep"
    assert "Keeping gramgrep 20.0.0" in installer("-NoSetup" if windows else "--no-setup")
