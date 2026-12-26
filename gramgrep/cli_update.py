"""Operator-only installer. This module is never imported by the MCP server."""

from __future__ import annotations

import argparse
import asyncio
import filecmp
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from gramgrep import __version__, lifecycle
from gramgrep.updates import REPOSITORY, Release, UpdateChecker, changelog

_ORIGINS = {REPOSITORY, "git@github.com:kxddry/gramgrep", "ssh://git@github.com/kxddry/gramgrep"}
_MANUAL = "Use your package manager or rebuild the container with the selected tag."
_WINDOWS = sys.platform == "win32"


class UpdateError(Exception):
    """Short operator guidance safe to include in a JSON report."""


def _run(cwd: Path, *command: str, error: str, timeout: int = 30) -> str:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TELEGRAM_", "TG_", "MCP_", "PYTHON", "GIT_"))
        and key not in {"VIRTUAL_ENV", "CONDA_PREFIX", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON"}
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        return proc.stdout.decode("utf-8").strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        # Keep credentials, paths, local changes and command output out of reports.
        raise UpdateError(error) from exc


def _installation() -> tuple[str, Path]:
    root = Path(__file__).resolve().parents[1]
    prefix = Path(sys.prefix).resolve()
    if (root / ".git").exists() and (root / ".venv").resolve() == prefix:
        return "git", root
    if (prefix / "uv-receipt.toml").is_file() and root.is_relative_to(prefix):
        return "uv-tool", prefix
    return "manual", prefix


@contextmanager
def _release_launcher(executable: Path) -> Generator[None]:
    """Windows can rename a running launcher, but uv cannot unlink or overwrite it."""
    if not _WINDOWS:
        yield
        return
    if executable.is_symlink() or not executable.is_file():
        raise UpdateError("Expected a regular gramgrep.exe launcher. Check the installation.")
    # Stay on the same volume. A different uv version can generate a different
    # launcher, in which case Windows may keep the old image open until we exit.
    with TemporaryDirectory(dir=executable.parent, prefix=".gramgrep-", ignore_cleanup_errors=True) as tmp:
        running = Path(tmp) / executable.name
        executable.rename(running)
        try:
            yield
        finally:
            # Recover a missing entry point on failure. Reuse an identical image
            # on success so that the running file needs no deferred deletion.
            if not executable.exists():
                running.rename(executable)
            elif filecmp.cmp(running, executable, shallow=False):
                running.replace(executable)


def _update_checkout(root: Path, release: Release, stop: Callable[[], None]) -> Path:
    def git(*args: str, error: str = "Could not inspect the gramgrep checkout.") -> str:
        return _run(root, "git", *args, error=error)

    def clean_main() -> str:
        if git("branch", "--show-current") != "main":
            raise UpdateError("Switch the gramgrep checkout to main before updating.")
        if git("remote", "get-url", "origin").removesuffix(".git") not in _ORIGINS:
            raise UpdateError("The origin remote must be the official gramgrep repository.")
        if git("status", "--porcelain", "--untracked-files=normal"):
            raise UpdateError("The gramgrep checkout has local changes. Commit or move them before updating.")
        return git("rev-parse", "HEAD")

    original = clean_main()
    _run(root, "uv", "--version", error="Install uv before updating a checkout.")
    git(
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "origin",
        f"refs/tags/{release.tag}",
        error="Could not fetch the selected tag from origin.",
    )
    if git("rev-parse", "--verify", "FETCH_HEAD^{commit}") != release.commit:
        raise UpdateError("The fetched tag differs from the checked commit. No update applied.")
    git(
        "merge-base",
        "--is-ancestor",
        original,
        release.commit,
        error="The selected tag is not a fast-forward.",
    )
    package = tomllib.loads(git("show", f"{release.commit}:pyproject.toml")).get("project")
    if (
        not isinstance(package, dict)
        or package.get("name") != "gramgrep"
        or package.get("version") != str(release.version)
    ):
        raise UpdateError("The selected commit does not match the project and version.")
    if clean_main() != original:
        raise UpdateError("The checkout changed during the release check. Run the update again.")
    stop()
    if clean_main() != original:
        raise UpdateError("The checkout changed during shutdown. Run the update again.")
    git(
        "merge",
        "--ff-only",
        "--no-autostash",
        "--no-overwrite-ignore",
        release.commit,
        error="Git refused the fast-forward. Check the checkout and ignored files.",
    )
    executable = root / ".venv" / ("Scripts/gramgrep.exe" if _WINDOWS else "bin/gramgrep")
    with _release_launcher(executable):
        _run(
            root,
            "uv",
            "sync",
            "--locked",
            "--inexact",
            timeout=300,
            error="Git advanced but dependency sync failed. Run uv sync --locked --inexact before starting.",
        )
    return executable


def _update_tool(prefix: Path, release: Release, stop: Callable[[], None]) -> Path:
    error = "Use the uv installation and tool directories that own this executable."
    tool_dir = Path(_run(prefix, "uv", "tool", "dir", error=error)).resolve()
    bin_dir = Path(_run(prefix, "uv", "tool", "dir", "--bin", error=error)).resolve()
    if prefix != tool_dir / "gramgrep":
        raise UpdateError(error)
    executable = bin_dir / ("gramgrep.exe" if _WINDOWS else "gramgrep")
    launcher = executable
    if _WINDOWS:
        # uv copies the Windows launcher instead of linking it into the tools bin directory.
        original = prefix / "Scripts" / executable.name
        if (
            original.is_symlink()
            or executable.is_symlink()
            or not filecmp.cmp(executable, original, shallow=False)
        ):
            raise UpdateError(error)
        # uv strips .exe from argv[0]. A client can launch the private copy directly.
        if Path(sys.argv[0]).with_suffix(".exe").resolve() == original:
            launcher = original
    elif executable.resolve() != (prefix / "bin" / "gramgrep").resolve():
        raise UpdateError(error)
    tool = tomllib.loads((prefix / "uv-receipt.toml").read_text(encoding="utf-8")).get("tool", {})
    requirements = tool.get("requirements") if isinstance(tool, dict) else None
    if (
        not isinstance(requirements, list)
        or len(requirements) != 1
        or not isinstance(requirements[0], dict)
        or set(tool) - {"requirements", "python", "entrypoints"}
        or requirements[0].get("name") != "gramgrep"
    ):
        raise UpdateError("This is not a standalone uv tool installation from the official repository.")
    req = requirements[0]
    if set(req) == {"name", "url"} and re.fullmatch(
        re.escape(REPOSITORY) + r"/archive/[0-9a-f]{40}\.tar\.gz", str(req["url"])
    ):
        # Release.commit comes from the same GitHub tags API as the first install.
        source = f"gramgrep @ {REPOSITORY}/archive/{release.commit}.tar.gz"
    elif set(req) == {"name", "git"} and str(req["git"]).partition("?")[0].removesuffix(".git") == REPOSITORY:
        ref = f"refs/tags/{release.tag}"
        refs = _run(
            prefix,
            "git",
            "ls-remote",
            "--tags",
            REPOSITORY,
            ref,
            ref + "^{}",
            error="Could not verify the selected tag with Git.",
        )
        targets = {name: sha for sha, name in (line.split("\t") for line in refs.splitlines())}
        if targets.get(ref + "^{}", targets.get(ref)) != release.commit:
            raise UpdateError("The remote tag differs from the checked commit. No update applied.")
        source = f"git+{REPOSITORY}@{release.commit}"
    else:
        raise UpdateError("This is not a standalone uv tool installation from the official repository.")
    stop()
    with _release_launcher(launcher):
        _run(
            prefix,
            "uv",
            "tool",
            "install",
            "--no-config",
            "--python",
            sys.executable,
            source,
            timeout=300,
            error="uv could not install the release. Check the installation before starting.",
        )
    return executable


def apply_release(release: Release) -> tuple[lifecycle.Launch, Path, Path] | None:
    kind, path = _installation()
    if kind == "manual":
        raise UpdateError(_MANUAL)
    prefix = path / ".venv" if kind == "git" else path
    stopped = None
    try:
        with lifecycle.maintenance(prefix) as directory:

            def stop() -> None:
                nonlocal stopped
                stopped = lifecycle.stop_server(directory)

            install = _update_checkout if kind == "git" else _update_tool
            command = install(path, release, stop)
            error = "Installation could not be verified. Check gramgrep --version before starting."
            if _run(path, str(command), "--version", error=error) != f"gramgrep {release.version}":
                raise UpdateError(error)
    except (lifecycle.LifecycleError, UpdateError, OSError, ValueError, KeyError, TypeError) as exc:
        message = (
            str(exc)
            if isinstance(exc, (lifecycle.LifecycleError, UpdateError))
            else ("Could not verify installation or server metadata. " + _MANUAL)
        )
        if stopped:
            message += " The HTTP server is stopped. Check the installation before restarting it."
        raise UpdateError(message) from exc
    return (stopped, command, prefix) if stopped else None


def _launch_now(restart: bool | None, as_json: bool, version: str) -> bool:
    if restart is not None:
        return restart
    if as_json or not sys.stdin.isatty() or not sys.stdout.isatty():
        return True
    print(f"Installed gramgrep {version}. The HTTP server is stopped.")
    try:
        return input("Launch the server now? [Y/n] ").strip().lower() in {"", "y", "yes"}
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def run_update_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gramgrep update",
        description="Check stable GitHub tags without loading Telegram credentials.",
        allow_abbrev=False,
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Check only (default).")
    action.add_argument(
        "--apply",
        action="store_true",
        help="Upgrade this installation and gracefully stop its standalone HTTP server.",
    )
    action.add_argument("--changelog", action="store_true", help="Show bundled release notes offline.")
    parser.add_argument(
        "--restart",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Relaunch a previously running HTTP server in the background. Prompts in a terminal, defaults to yes in scripts.",
    )
    parser.add_argument("--json", action="store_true", help="Print a machine-readable report.")
    args = parser.parse_args(argv)
    if args.restart is not None and not args.apply:
        parser.error("--restart and --no-restart require --apply")
    if args.changelog:
        notes = changelog()
        print(json.dumps({"version": __version__, "changelog": notes}) if args.json else notes.rstrip())
        return 0

    checker = UpdateChecker()
    asyncio.run(checker.check())
    result = checker.status()
    result["installation"] = _installation()[0]
    if checker.release is None:
        result["error"] = "Could not check stable tags on GitHub. Try again later."
    elif args.apply and result["status"] == "available":
        try:
            pending = apply_release(checker.release)
        except UpdateError as exc:
            result["error"] = str(exc)
        else:
            result.update({"status": "updated", "previous": __version__, "current": result["latest"]})

            if pending:
                launch, executable, prefix = pending
                result["server"] = "stopped"
                if _launch_now(args.restart, args.json, str(checker.release.version)):
                    try:
                        launch.start(executable, prefix)
                    except (lifecycle.LifecycleError, OSError) as exc:
                        result["server"] = "restart_failed"
                        result["error"] = (
                            str(exc)
                            if isinstance(exc, lifecycle.LifecycleError)
                            else (
                                "Could not launch the updated server. Run gramgrep serve in the original terminal."
                            )
                        )
                    else:
                        result["server"] = "restarted"

    if args.json:
        print(json.dumps(result))
    else:
        if not (result.get("server") and args.restart is None and sys.stdin.isatty() and sys.stdout.isatty()):
            print(f"gramgrep {result['current']} ({result['installation']})")
        if "error" in result:
            print(result["error"], file=sys.stderr)
        elif result["status"] == "available":
            print(f"Version {result['latest']} available. {result['changelog_url']}")
            if result["installation"] == "manual":
                print(_MANUAL)
            else:
                print("Back up the mirror, disconnect stdio clients, then run gramgrep update --apply.")
        elif result["status"] == "updated":
            if result.get("server") == "restarted":
                print("HTTP server restarted in the background. Run gramgrep stop to shut it down.")
            elif result.get("server") == "stopped":
                print("HTTP server left stopped.")
            else:
                print(f"Updated from {result['previous']}. Start the server or reconnect your stdio client.")
        elif result["status"] == "ahead":
            print(f"Ahead of the latest stable version ({result['latest']}).")
        else:
            print("Up to date.")
    return int("error" in result)
