"""Cooperative shutdown of a local HTTP server during a CLI upgrade."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from filelock import FileLock, Timeout

if TYPE_CHECKING:
    from gramgrep.config import AppConfig

_START_ID = "_GRAMGREP_START_ID"
_REQUIRE_TOKEN = "_GRAMGREP_REQUIRE_TOKEN"
_ID_BYTES = 16
_VALID_ID = re.compile(rf"[0-9a-f]{{{_ID_BYTES * 2}}}")
RUNTIME_DIR = ".gramgrep-runtime"
_STOP_TIMEOUT = 30
_START_TIMEOUT = 60
_POLL_INTERVAL = 0.1


class LifecycleError(Exception):
    """A message safe to print without credentials or process arguments."""


def _environment() -> str:
    # Never save the values of shell overrides or copy another process's environment.
    values = {k: v for k, v in os.environ.items() if k.startswith(("TELEGRAM_", "TG_", "MCP_"))}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Launch:
    cwd: str
    env_file: str | None
    host: str
    port: int
    log_level: str
    environment: str
    authenticated: bool

    def validate(self) -> None:
        if not self.authenticated and self.host.strip().lower() not in {"127.0.0.1", "localhost", "::1"}:
            raise LifecycleError(
                "Set an HTTP token or stop this non-loopback server manually before updating."
            )
        if self.environment != _environment():
            raise LifecycleError("Use the same Telegram and MCP environment variables as the running server.")
        if not Path(self.cwd).is_absolute() or not Path(self.cwd).is_dir():
            raise LifecycleError("The server working directory is unavailable.")
        if self.env_file and (not Path(self.env_file).is_absolute() or not Path(self.env_file).is_file()):
            raise LifecycleError("The server configuration file is unavailable.")

    def start(self, executable: Path, prefix: Path) -> None:
        self.validate()
        args = [
            str(executable),
            "serve",
            "--transport=http",
            f"--host={self.host}",
            f"--port={self.port}",
            f"--log-level={self.log_level}",
        ]
        if self.env_file:
            args.append(f"--env-file={self.env_file}")
        token = secrets.token_hex(_ID_BYTES)
        marker = (prefix / RUNTIME_DIR) / token
        proc = subprocess.Popen(
            args,
            cwd=self.cwd,
            env={**os.environ, _START_ID: token, _REQUIRE_TOKEN: str(int(self.authenticated))},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            if os.name == "nt"
            else 0,
        )
        deadline = time.monotonic() + _START_TIMEOUT
        while proc.poll() is None:
            if marker.with_suffix(".ready").is_file():
                return
            if time.monotonic() >= deadline:
                raise LifecycleError(
                    "HTTP startup not confirmed. Check the server before starting another copy."
                )
            time.sleep(_POLL_INTERVAL)
        raise LifecycleError(
            "HTTP startup failed. Run gramgrep serve in the original terminal to see the error."
        )


@contextmanager
def maintenance(prefix: Path) -> Generator[Path]:
    """Serialize new registrations with installation changes within this environment."""
    directory = prefix / RUNTIME_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if (
        directory.is_symlink()
        or directory.is_junction()
        or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
    ):
        raise LifecycleError("Expected a private gramgrep runtime directory.")
    gate = FileLock(directory / "update.lock", timeout=0)
    try:
        gate.acquire()
    except Timeout as exc:
        raise LifecycleError("Another gramgrep operation is in progress. Try again shortly.") from exc
    try:
        yield directory
    finally:
        gate.release()


def _active(directory: Path) -> list[Path]:
    active = []
    for state in directory.glob("*.json"):
        if not _VALID_ID.fullmatch(state.stem):
            continue
        if state.is_symlink() or not state.is_file():
            raise LifecycleError("Invalid local server registration.")
        try:
            with FileLock(state.with_suffix(".lock"), timeout=0):
                # The OS released the owner's lock after an abrupt exit.
                state.unlink(missing_ok=True)
                state.with_suffix(".ready").unlink(missing_ok=True)
                state.with_suffix(".stop").unlink(missing_ok=True)
        except Timeout:
            active.append(state)
        else:
            state.with_suffix(".lock").unlink(missing_ok=True)
    return active


@contextmanager
def register(config: AppConfig, log_level: str) -> Generator[Path | None]:
    """Only the live process holding this lock can act on its one-time stop request."""
    prefix = Path(sys.prefix).resolve()
    launch_id = os.environ.pop(_START_ID, None)
    if launch_id and not _VALID_ID.fullmatch(launch_id):
        raise LifecycleError("Invalid launch identifier.")
    transport = config.http.transport
    if not launch_id and any(os.getenv(k) for k in ("INVOCATION_ID", "NOTIFY_SOCKET", "JOURNAL_STREAM")):
        transport = "service"
    launch = Launch(
        str(Path.cwd()),
        str(config.env_file.resolve()) if config.env_file else None,
        config.http.host,
        config.http.port,
        log_level,
        _environment(),
        bool(config.http.http_token),
    )
    if launch_id:
        if os.environ.pop(_REQUIRE_TOKEN, None) == "1" and not launch.authenticated:
            raise LifecycleError("HTTP authentication is no longer configured.")
        launch.validate()
    try:
        with maintenance(prefix) as directory:
            if launch_id and _active(directory):
                raise LifecycleError("Another server has already started.")
            state = directory / f"{launch_id or secrets.token_hex(_ID_BYTES)}.json"
            lock = FileLock(state.with_suffix(".lock"), timeout=0)
            lock.acquire()
            try:
                state.write_text(
                    json.dumps({"transport": transport, "launch": asdict(launch), "pid": os.getpid()}),
                    encoding="utf-8",
                )
            except BaseException:
                lock.release()
                raise
    except OSError:
        if launch_id:
            raise LifecycleError("Could not register the new HTTP server.") from None
        # Read-only containers and managed installations can still serve clients.
        logging.getLogger(__name__).debug("Local server control unavailable")
        yield None
        return
    try:
        yield state if transport == "http" else None
    finally:
        try:
            state.with_suffix(".ready").unlink(missing_ok=True)
            state.unlink(missing_ok=True)
        finally:
            lock.release()
            with suppress(PermissionError):
                state.with_suffix(".lock").unlink(missing_ok=True)


@contextmanager
def _wait_for_exit(pid: int) -> Generator[None]:
    # Windows releases native modules after Python has finished its cleanup.
    # A wait-only process handle cannot terminate a process or follow PID reuse.
    if sys.platform != "win32":
        yield
        return
    import _winapi

    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    try:
        yield
        if _winapi.WaitForSingleObject(handle, _STOP_TIMEOUT * 1000) != _winapi.WAIT_OBJECT_0:
            raise LifecycleError("The HTTP server is still exiting. Try again shortly.")
    finally:
        _winapi.CloseHandle(handle)


def stop_server(directory: Path, *, for_update: bool = True) -> Launch | None:
    active = _active(directory)
    if not active:
        return None
    if len(active) != 1:
        raise LifecycleError("Several servers use this installation. Stop them individually and try again.")
    state = active[0]
    entry = json.loads(state.read_text(encoding="utf-8"))
    if entry["transport"] == "stdio":
        raise LifecycleError("Disconnect the stdio client to stop its server, then try again.")
    if entry["transport"] != "http":
        raise LifecycleError("Use your service manager to stop and start this server.")
    if not state.with_suffix(".ready").is_file():
        raise LifecycleError("The HTTP server is still starting. Try again shortly.")
    launch = Launch(**entry["launch"])
    if for_update:
        launch.validate()
    request = state.with_suffix(".stop")
    try:
        with _wait_for_exit(entry["pid"]):
            request.touch(exist_ok=False)
            with FileLock(state.with_suffix(".lock"), timeout=_STOP_TIMEOUT):
                if state.exists():
                    raise LifecycleError("Could not confirm a clean server shutdown. Check the server logs.")
            state.with_suffix(".lock").unlink(missing_ok=True)
    except Timeout as exc:
        raise LifecycleError(
            "Timed out waiting for HTTP shutdown. Check the server before retrying."
        ) from exc
    finally:
        request.unlink(missing_ok=True)
    return launch
