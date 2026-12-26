"""Operator-only MCP client registration. One owned entry per selected client."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

import tomlkit
from filelock import FileLock

_NODE_RUNTIME = "nodejs-wheel==24.19.0"
_RECEIPT = "clients.json"
_NAME = "telegram"


class RegistrationError(Exception):
    """An error that can be shown without revealing client settings."""


@dataclass(frozen=True)
class Client:
    id: str
    title: str
    path: str
    keys: list[str]
    format: str
    entry: dict[str, Any]
    detected: bool

    @property
    def fingerprint(self) -> str:
        value = json.dumps([self.id, self.path, self.keys, self.entry], sort_keys=True)
        return hashlib.sha256(value.encode()).hexdigest()


def server_spec(env_file: Path, mode: str) -> dict[str, Any]:
    binary = Path(sys.executable).with_name("gramgrep.exe" if os.name == "nt" else "gramgrep")
    if not binary.is_file():
        raise RegistrationError("Use the installed gramgrep executable to register a client.")
    args = ["proxy"] if mode == "http" else ["--transport", "stdio"]
    return {"command": str(binary), "args": [*args, "--env-file", str(env_file.resolve())]}


def _run(directory: Path, command: list[str], payload: dict[str, Any] | None = None) -> str:
    allowed = {
        "HOME",
        "PATH",
        "SHELL",
        "LANG",
        "LC_ALL",
        "TMP",
        "TEMP",
        "TMPDIR",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_OFFLINE",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "CODEX_HOME",
        "COPILOT_HOME",
        "CLINE_DIR",
        "PI_CODING_AGENT_DIR",
        "GROK_HOME",
        "JUNIE_HOME",
        "KIMI_CODE_HOME",
        "HERMES_HOME",
        "OPENCLAW_STATE_DIR",
        "OPENCLAW_CONFIG_PATH",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env["NPM_CONFIG_USERCONFIG"] = os.devnull
    try:
        proc = subprocess.run(
            command,
            cwd=directory,
            env=env,
            input=json.dumps(payload).encode() if payload else b"",
            capture_output=True,
            timeout=120,
            check=True,
        )
        return proc.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        if payload and "source" in payload:
            raise RegistrationError("Could not safely edit the client config. Check its syntax.") from exc
        raise RegistrationError("Could not load add-mcp. Check npm or uv and try again.") from exc


@dataclass
class Registry:
    directory: Path
    node: list[str]

    def _invoke(self, **payload: Any) -> Any:
        return json.loads(_run(self.directory, [*self.node, "registry.mjs"], payload))

    def clients(self, server: dict[str, Any]) -> dict[str, Client]:
        return {item["id"]: Client(**item) for item in self._invoke(server=server)}

    def edit(self, client: Client, *, remove: bool) -> str:
        target = Path(client.path)
        if not target.is_absolute():
            raise RegistrationError("Expected an absolute client configuration path.")
        before = _read(target)
        if before is None and remove:
            return "absent"
        source = (before or b"").decode("utf-8-sig")
        if client.format == "toml":
            status, result = _toml_edit(client, source, remove)
        else:
            change = self._invoke(
                source=source, format=client.format, keys=client.keys, entry=client.entry, remove=remove
            )
            status, result = change["status"], change.get("result")
        if result is not None:
            encoding = "utf-8-sig" if before and before.startswith(b"\xef\xbb\xbf") else "utf-8"
            _publish(target, before, result.encode(encoding))
        return status


@contextmanager
def registry(*, offline: bool = False) -> Generator[Registry]:
    """Use a private working copy and npm's integrity-checked cache, never a project node_modules."""
    node, npm = shutil.which("node"), shutil.which("npm")
    if node and npm:
        runtime, installer = [node], [npm]
    else:
        uv = shutil.which("uv") or str(Path.home() / ".local/bin" / ("uv.exe" if os.name == "nt" else "uv"))
        tool = [uv, "tool", "run", "--no-config", "--from", _NODE_RUNTIME]
        if offline:
            tool.append("--offline")
        runtime, installer = [*tool, "node"], [*tool, "npm"]
    with TemporaryDirectory(prefix="gramgrep-") as tmp:
        directory = Path(tmp)
        for name in ("package.json", "package-lock.json", "registry.mjs"):
            shutil.copyfile(Path(__file__).with_name("add_mcp") / name, directory / name)
        _run(
            directory,
            [
                *installer,
                "ci",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--offline" if offline else "--prefer-offline",
            ],
        )
        yield Registry(directory, runtime)


def _toml_edit(client: Client, source: str, remove: bool) -> tuple[str, str | None]:
    # add-mcp's TOML writer reserializes the whole document and drops comments.
    try:
        document = tomlkit.parse(source)
        expected = tomllib.loads(source)
        table, data = document, expected
        for key in client.keys[:-1]:
            if key not in table:
                if remove:
                    return "absent", None
                table[key] = tomlkit.table()
                data[key] = {}
            table, data = table[key], data[key]
            if not isinstance(data, dict):
                raise ValueError
        if _NAME in data:
            if data[_NAME] != client.entry:
                return "conflict", None
            if not remove:
                return "present", None
            del table[_NAME], data[_NAME]
        elif remove:
            return "absent", None
        else:
            table[_NAME] = data[_NAME] = client.entry
        rendered = tomlkit.dumps(document)
        parsed = tomllib.loads(rendered)
        # An implicit parent table disappears when its last child is removed.
        if remove and not data and len(client.keys) == 2 and client.keys[0] not in parsed:
            del expected[client.keys[0]]
        if parsed != expected:
            raise ValueError
        return ("removed" if remove else "added"), rendered
    except Exception as exc:
        raise RegistrationError("Could not safely edit the TOML configuration.") from exc


def _read(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_junction():
        raise RegistrationError(f"Expected a regular, unlinked file at {path}.")
    return path.read_bytes()


def _publish(path: Path, before: bytes | None, after: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as out:
        out.write(after)
        out.close()
        staged = Path(out.name)
        if _read(path) != before:
            raise RegistrationError("The configuration changed during setup. Try again.")
        if before is None:
            os.link(staged, path)
        else:
            if os.name == "posix":
                staged.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
            staged.replace(path)


def _owned(path: Path) -> dict[str, dict[str, str]]:
    records = json.loads(_read(path) or b"{}")
    if not isinstance(records, dict) or not all(
        isinstance(item, dict)
        and item.get("mode") in ("stdio", "http")
        and isinstance(item.get("fingerprint"), str)
        for item in records.values()
    ):
        raise RegistrationError("Check the gramgrep client registration record.")
    return records


def change(env_file: Path, client: Client, mode: str, *, remove: bool, registry: Registry | None) -> str:
    """Only take ownership of a new entry. Never adopt or replace an existing server."""
    receipt = env_file.with_name(_RECEIPT)
    with FileLock(receipt.with_suffix(".lock"), timeout=0):
        before = _read(receipt)
        records = _owned(receipt)
        prior = records.get(client.id)
        if prior and prior["fingerprint"] != client.fingerprint:
            raise RegistrationError("The registered target changed. Review the existing telegram entry.")
        if remove and not prior:
            return "unmanaged"
        if client.id == "t3-code":
            from gramgrep.registration_t3 import edit_t3

            status = edit_t3(client, remove=remove)
        else:
            if registry is None:
                raise RegistrationError("Client registry is unavailable.")
            status = registry.edit(client, remove=remove)
        if status == "conflict":
            raise RegistrationError("A different telegram entry already exists. Left it unchanged.")
        if status == "added":
            records[client.id] = {"mode": mode, "fingerprint": client.fingerprint}
        elif remove and status in {"removed", "absent"}:
            del records[client.id]
        else:
            return status
        if records:
            _publish(receipt, before, json.dumps(records, indent=2, sort_keys=True).encode())
        else:
            receipt.unlink()
        return status


def disconnect(env_file: Path, selection: str) -> list[tuple[str, str]]:
    """Remove only connections in the local receipt, without needing a working Telegram login."""
    owned = _owned(env_file.with_name(_RECEIPT))
    ids = list(owned) if selection == "all" else [selection]
    results = []
    with ExitStack() as stack:
        driver = None
        for client_id in ids:
            if client_id not in owned:
                results.append((client_id, "unmanaged"))
                continue
            mode = owned[client_id]["mode"]
            spec = server_spec(env_file, mode)
            try:
                if client_id == "t3-code":
                    from gramgrep.registration_t3 import t3_client

                    client = t3_client(spec)
                else:
                    if driver is None:
                        driver = stack.enter_context(registry(offline=True))
                    client = driver.clients(spec)[client_id]
                status = change(env_file, client, mode, remove=True, registry=driver)
            except (KeyError, OSError, RegistrationError) as exc:
                status = str(exc) if isinstance(exc, RegistrationError) else "Could not read the client."
            results.append((client_id, status))
    return results
