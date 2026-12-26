"""Zero-friction CLI subcommands for gramgrep: init/auth, doctor, and config."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import importlib.metadata
import inspect
import io
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import httpx
from dotenv import dotenv_values, set_key
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from gramgrep import __version__
from gramgrep.clients import ClientPool
from gramgrep.config import AccountConfig, AppConfig, canonical_session_file, load_config
from gramgrep.storage import check_state_schema

CheckStatus = Literal["PASS", "WARN", "FAIL"]
AuthMethod = Literal["phone", "qr"]
ClientTarget = Literal["claude-code", "claude-desktop", "cursor", "codex", "t3-code", "all"]
ConfigMode = Literal["stdio", "http"]

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude-code",
    "claude-desktop",
    "cursor",
    "codex",
    "t3-code",
)
DEFAULT_MCP_URL = "http://127.0.0.1:8765/mcp"
TOKEN_PLACEHOLDER = "<YOUR_HTTP_TOKEN>"
TELEGRAM_APPS_URL = "https://my.telegram.org/apps"
_WINDOWS = sys.platform == "win32"

_LABEL_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_CODE_CLEAN_RE = re.compile(r"[\s\-]+")


@dataclass(frozen=True, slots=True)
class InitResult:
    """Structured result returned by the interactive/non-interactive init wizard."""

    account: str
    env_file: Path
    session_file: Path
    method: str
    user_id: int | None = None
    username: str | None = None
    name: str | None = None
    http_token_generated: bool = False
    already_authorized: bool = False


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Result of a single diagnostic check in `gramgrep doctor`."""

    name: str
    status: CheckStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated diagnostic report produced by `gramgrep doctor`."""

    version: str
    offline: bool
    checks: tuple[DoctorCheck, ...]

    @property
    def status(self) -> CheckStatus:
        if any(c.status == "FAIL" for c in self.checks):
            return "FAIL"
        if any(c.status == "WARN" for c in self.checks):
            return "WARN"
        return "PASS"

    @property
    def ok(self) -> bool:
        return self.status != "FAIL"

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "version": self.version,
            "offline": self.offline,
            "checks": [c.to_dict() for c in self.checks],
        }


def sanitize_account_label(raw: str) -> str:
    """Normalize an account label to `[a-z0-9_]+` or raise ValueError if empty."""
    cleaned = _LABEL_CLEAN_RE.sub("_", raw.strip().lower())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_")
    if not cleaned:
        raise ValueError(
            f"Invalid account label '{raw}'. Expected alphanumeric characters or underscores ([a-z0-9_]+)."
        )
    return cleaned


def _strip_session_suffix(raw: str) -> str:
    if raw.endswith(".session"):
        return raw[: -len(".session")]
    return raw


def _shell_quote(value: str) -> str:
    if not _WINDOWS:
        return shlex.quote(value)
    # PowerShell also recognizes typographic single quotes as delimiters.
    return "'" + re.sub(r"['\u2018-\u201b]", r"\g<0>\g<0>", value) + "'"


def _posix_mode(path: Path) -> int | None:
    if os.name != "posix":
        return None
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def _is_mode_too_open(path: Path) -> tuple[bool, int | None]:
    mode = _posix_mode(path)
    if mode is None:
        return False, None
    return bool(mode & 0o077), mode


def _chmod_0600(path: Path) -> None:
    if os.name != "posix":
        return
    if path.exists():
        os.chmod(path, 0o600)


def _tighten_session_permissions(session_file: Path) -> None:
    _chmod_0600(session_file)
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(f"{session_file}{suffix}")
        if sidecar.exists():
            _chmod_0600(sidecar)


def _mask_secret(value: str) -> str:
    if len(value) <= 8:
        return "*" * max(4, len(value))
    return f"{value[:4]}...{value[-4:]}"


def _probe_host_for_url(host: str) -> str:
    normalized = host.strip()
    if normalized in {"", "0.0.0.0", "*"}:
        return "127.0.0.1"
    if normalized in {"::", "[::]"}:
        return "[::1]"
    if ":" in normalized and not normalized.startswith("["):
        return f"[{normalized}]"
    return normalized


def _account_env_suffix(label: str) -> str:
    return "" if label == "default" else f"_{label.upper()}"


def _default_init_client_factory(session_stem: str, api_id: int, api_hash: str) -> TelegramClient:
    return TelegramClient(
        session_stem,
        api_id,
        api_hash,
        flood_sleep_threshold=0,
        auto_reconnect=True,
    )


async def _safe_disconnect(client: Any) -> None:
    disconnect = getattr(client, "disconnect", None)
    if not callable(disconnect):
        return
    try:
        result = disconnect()
        if inspect.isawaitable(result):
            await result
    except Exception:
        pass


def _read_env_file_values(env_path: Path) -> dict[str, str]:
    if not env_path.exists():
        return {}
    return {k: v for k, v in dotenv_values(env_path).items() if v is not None}


def _update_env_file(env_path: Path, updates: Mapping[str, str]) -> None:
    """Preserve comments and other keys. Restrict file permissions on POSIX."""
    env_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not env_path.exists():
        env_path.write_text("# gramgrep configuration\n", encoding="utf-8")
        _chmod_0600(env_path)

    for key, value in updates.items():
        set_key(env_path, key, value, quote_mode="auto")

    _chmod_0600(env_path)


def _prompt_yes_no(
    prompt: str,
    *,
    default: bool,
    input_fn: Callable[[str], str],
) -> bool:
    raw = input_fn(prompt).strip().lower()
    if not raw:
        return default
    if raw in {"y", "yes", "1", "true"}:
        return True
    if raw in {"n", "no", "0", "false"}:
        return False
    return default


def _resolve_api_credentials(
    *,
    label: str,
    existing_env: Mapping[str, str],
    process_env: Mapping[str, str],
    non_interactive: bool,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> tuple[int, str]:
    suffix = _account_env_suffix(label)
    default_api_id = (
        existing_env.get(f"TELEGRAM_API_ID{suffix}", "").strip()
        or existing_env.get("TELEGRAM_API_ID", "").strip()
        or process_env.get(f"TELEGRAM_API_ID{suffix}", "").strip()
        or process_env.get("TELEGRAM_API_ID", "").strip()
    )
    default_api_hash = (
        existing_env.get(f"TELEGRAM_API_HASH{suffix}", "").strip()
        or existing_env.get("TELEGRAM_API_HASH", "").strip()
        or process_env.get(f"TELEGRAM_API_HASH{suffix}", "").strip()
        or process_env.get("TELEGRAM_API_HASH", "").strip()
    )

    if non_interactive:
        if not default_api_id or not default_api_hash:
            raise ValueError(
                "Missing TELEGRAM_API_ID or TELEGRAM_API_HASH for --non-interactive mode. "
                f"Obtain credentials at {TELEGRAM_APPS_URL} and set them in .env or environment."
            )
        try:
            api_id_val = int(default_api_id)
        except ValueError as exc:
            raise ValueError(f"Invalid TELEGRAM_API_ID '{default_api_id}': must be an integer.") from exc
        if api_id_val <= 0:
            raise ValueError("TELEGRAM_API_ID must be a positive integer.")
        return api_id_val, default_api_hash

    print_fn(f"Open {TELEGRAM_APPS_URL} and sign in.")
    print_fn("Under API development tools, create an app or use your existing API ID and hash.")

    while True:
        prompt = f"Telegram API ID [{default_api_id}]: " if default_api_id else "Telegram API ID: "
        raw_id = input_fn(prompt).strip() or default_api_id
        try:
            api_id = int(raw_id)
            if api_id > 0:
                break
        except ValueError:
            pass
        print_fn("Please enter a valid positive integer for Telegram API ID.")

    while True:
        if default_api_hash:
            prompt = f"Telegram API Hash [{_mask_secret(default_api_hash)}] (Enter to keep): "
            raw_hash = secret_fn(prompt).strip() or default_api_hash
        else:
            raw_hash = secret_fn("Telegram API Hash: ").strip()
        if raw_hash:
            api_hash = raw_hash
            break
        print_fn("Telegram API Hash cannot be empty.")

    return api_id, api_hash


async def _authenticate_phone(
    client: Any,
    *,
    process_env: Mapping[str, str],
    non_interactive: bool,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> None:
    if non_interactive:
        phone = process_env.get("TELEGRAM_PHONE", "").strip()
        if not phone:
            raise ValueError("Missing TELEGRAM_PHONE for --non-interactive phone authentication.")
    else:
        while True:
            phone = input_fn("Phone number (international format, e.g. +15551234567): ").strip()
            if phone:
                break
            print_fn("Phone number cannot be empty.")

    sent = await client.send_code_request(phone)
    phone_code_hash = getattr(sent, "phone_code_hash", None)

    if non_interactive:
        raw_code = process_env.get("TELEGRAM_CODE", "").strip()
        if not raw_code:
            raise ValueError("Missing TELEGRAM_CODE for --non-interactive phone authentication.")
        code = _CODE_CLEAN_RE.sub("", raw_code)
    else:
        print_fn("A verification code has been sent via Telegram.")
        while True:
            raw_code = secret_fn("Verification code (hidden): ").strip()
            code = _CODE_CLEAN_RE.sub("", raw_code)
            if code:
                break
            print_fn("Verification code cannot be empty.")

    try:
        if phone_code_hash is not None:
            await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
        else:
            await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        if non_interactive:
            password = process_env.get("TELEGRAM_PASSWORD", "")
            if not password:
                raise ValueError(
                    "Account has 2FA enabled; set TELEGRAM_PASSWORD for --non-interactive mode."
                ) from None
        else:
            print_fn("Two-step verification (2FA) is enabled on this account.")
            password = secret_fn("2FA cloud password: ")
            if not password:
                raise ValueError("2FA password cannot be empty.") from None
        await client.sign_in(password=password)


async def _authenticate_qr(
    client: Any,
    *,
    process_env: Mapping[str, str],
    non_interactive: bool,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    qr_timeout_sec: float | None = None,
) -> None:
    import segno

    qr_login = await client.qr_login()
    while True:
        if non_interactive:
            print_fn(f"Telegram login URL: {qr_login.url}")
        else:
            print_fn("In Telegram, open Settings > Devices > Link Desktop Device.")
            print_fn("Scan this code with your phone. Keep it private.")
            output = io.StringIO()
            segno.make_qr(qr_login.url).terminal(out=output, compact=True)
            print_fn(output.getvalue().rstrip("\n"))
        try:
            await qr_login.wait(timeout=qr_timeout_sec)
            return
        except SessionPasswordNeededError:
            if non_interactive:
                password = process_env.get("TELEGRAM_PASSWORD", "")
                if not password:
                    raise ValueError(
                        "Account has 2FA enabled; set TELEGRAM_PASSWORD for --non-interactive mode."
                    ) from None
            else:
                print_fn("Two-step verification (2FA) is enabled on this account.")
                password = secret_fn("2FA cloud password: ")
                if not password:
                    raise ValueError("2FA password cannot be empty.") from None
            await client.sign_in(password=password)
            return
        except TimeoutError:
            if non_interactive:
                raise TimeoutError("QR login timed out waiting for authorization.") from None
            retry = _prompt_yes_no(
                "QR login token expired. Generate a fresh token? [Y/n]: ",
                default=True,
                input_fn=input_fn,
            )
            if not retry:
                raise TimeoutError("QR login cancelled after timeout.") from None
            await qr_login.recreate()


def build_init_parser(prog: str = "gramgrep init") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Interactive Telegram authentication wizard and .env setup for gramgrep.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env configuration file (default: .env).",
    )
    parser.add_argument(
        "--session-dir",
        default=None,
        help="Directory where Telethon .session files are stored (default: directory of --env-file).",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Account label (sanitized to [a-z0-9_]+; interactive default: personal).",
    )
    parser.add_argument(
        "--method",
        choices=("phone", "qr"),
        default=None,
        help="Authentication method ('phone' or 'qr'). Prompted interactively if omitted.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Read credentials/inputs from .env and environment variables without prompting.",
    )
    return parser


async def run_init(
    *,
    env_file: str | Path = ".env",
    session_dir: str | Path | None = None,
    account: str | None = None,
    method: AuthMethod | None = None,
    non_interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
    client_factory: Callable[[str, int, str], Any] | None = None,
    environ: Mapping[str, str] | None = None,
    qr_timeout_sec: float | None = None,
    guided: bool = False,
) -> InitResult:
    """Authenticate a Telegram account, tighten file permissions, and update `.env`."""
    proc_env = os.environ if environ is None else environ
    env_path = Path(env_file).expanduser().resolve()
    existing_env = _read_env_file_values(env_path)

    if not non_interactive and not guided:
        print_fn(f"gramgrep setup wizard (v{__version__})")
        print_fn(f"Target config file: {env_path}")
        if existing_env:
            print_fn("Existing .env detected; existing accounts and comments will be preserved.")

    # 1. Resolve account label.
    if account is not None and account.strip():
        label = sanitize_account_label(account)
    elif non_interactive:
        raw_env_acc = proc_env.get("TG_ACCOUNT", "").strip() or "personal"
        label = sanitize_account_label(raw_env_acc)
    else:
        while True:
            raw_label = input_fn("Account label [personal]: ").strip() or "personal"
            try:
                label = sanitize_account_label(raw_label)
                break
            except ValueError as exc:
                print_fn(str(exc))

    # 2. Resolve API credentials (reusing existing .env defaults when adding accounts).
    api_id, api_hash = _resolve_api_credentials(
        label=label,
        existing_env=existing_env,
        process_env=proc_env,
        non_interactive=non_interactive,
        input_fn=input_fn,
        secret_fn=secret_fn,
        print_fn=print_fn,
    )

    # 3. Resolve session directory & session file path.
    explicit_session_dir = session_dir is not None
    if session_dir is not None:
        resolved_session_dir = Path(session_dir).expanduser().resolve()
    elif existing_env.get("TELEGRAM_SESSION_DIR", "").strip():
        resolved_session_dir = Path(existing_env["TELEGRAM_SESSION_DIR"].strip()).expanduser().resolve()
    else:
        resolved_session_dir = env_path.parent.resolve()
    resolved_session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    suffix = _account_env_suffix(label)
    session_env_key = f"TELEGRAM_SESSION_NAME{suffix}"
    existing_session_name = existing_env.get(session_env_key, "").strip()
    session_name = existing_session_name or label

    raw_session_path = Path(session_name).expanduser()
    if not raw_session_path.is_absolute():
        raw_session_path = resolved_session_dir / raw_session_path
    session_stem = _strip_session_suffix(str(raw_session_path))
    session_file = canonical_session_file(raw_session_path)

    # 4. Resolve authentication method.
    chosen_method: AuthMethod
    if method is not None:
        chosen_method = method
    elif non_interactive:
        env_method = proc_env.get("TELEGRAM_AUTH_METHOD", "phone").strip().lower()
        chosen_method = "qr" if env_method == "qr" else "phone"
    else:
        while True:
            raw_method = input_fn("Authentication method (phone/qr) [phone]: ").strip().lower() or "phone"
            if raw_method in {"phone", "qr"}:
                chosen_method = "qr" if raw_method == "qr" else "phone"
                break
            print_fn("Please enter 'phone' or 'qr'.")

    # 5. Connect & authenticate with Telethon.
    factory = client_factory or _default_init_client_factory
    client = factory(session_stem, api_id, api_hash)
    already_authorized = False
    me: Any = None
    try:
        await client.connect()
        already_authorized = bool(await client.is_user_authorized())
        if already_authorized:
            print_fn(f"Session '{session_file.name}' is already authorized.")
        elif chosen_method == "qr":
            await _authenticate_qr(
                client,
                process_env=proc_env,
                non_interactive=non_interactive,
                input_fn=input_fn,
                secret_fn=secret_fn,
                print_fn=print_fn,
                qr_timeout_sec=qr_timeout_sec,
            )
        else:
            await _authenticate_phone(
                client,
                process_env=proc_env,
                non_interactive=non_interactive,
                input_fn=input_fn,
                secret_fn=secret_fn,
                print_fn=print_fn,
            )
        me = await client.get_me()
    finally:
        await _safe_disconnect(client)

    _tighten_session_permissions(session_file)

    user_id = getattr(me, "id", None) if me is not None else None
    username_raw = getattr(me, "username", None) if me is not None else None
    username = (
        username_raw.strip().lstrip("@") if isinstance(username_raw, str) and username_raw.strip() else None
    )
    first_name = getattr(me, "first_name", None) if me is not None else None
    last_name = getattr(me, "last_name", None) if me is not None else None
    full_name = (
        " ".join(p.strip() for p in (first_name, last_name) if isinstance(p, str) and p.strip()) or username
    )

    # 6. Prepare minimal, non-destructive `.env` updates.
    updates: dict[str, str] = {}
    if not env_path.exists() and not proc_env.get("TG_DATA_DIR"):
        # A stdio client may launch in any project directory. Keep one mirror
        # next to the new config without relocating an existing deployment.
        updates["TG_DATA_DIR"] = str(env_path.parent / "data")
    existing_base_id = existing_env.get("TELEGRAM_API_ID", "").strip()
    existing_base_hash = existing_env.get("TELEGRAM_API_HASH", "").strip()
    if not existing_base_id or not existing_base_hash:
        updates["TELEGRAM_API_ID"] = str(api_id)
        updates["TELEGRAM_API_HASH"] = api_hash
    elif label != "default" and (existing_base_id != str(api_id) or existing_base_hash != api_hash):
        # Preserve existing accounts' shared credentials by writing account-scoped credentials.
        updates[f"TELEGRAM_API_ID{suffix}"] = str(api_id)
        updates[f"TELEGRAM_API_HASH{suffix}"] = api_hash
    elif existing_base_id != str(api_id) or existing_base_hash != api_hash:
        updates["TELEGRAM_API_ID"] = str(api_id)
        updates["TELEGRAM_API_HASH"] = api_hash

    if explicit_session_dir and (
        resolved_session_dir != env_path.parent.resolve()
        or existing_env.get("TELEGRAM_SESSION_DIR", "").strip()
    ):
        updates["TELEGRAM_SESSION_DIR"] = str(resolved_session_dir)

    updates[session_env_key] = session_name

    if not existing_env.get("TG_DEFAULT_ACCOUNT", "").strip():
        updates["TG_DEFAULT_ACCOUNT"] = label

    http_token_generated = False
    if not existing_env.get("TELEGRAM_MCP_HTTP_TOKEN", "").strip() and not non_interactive:
        enable_http = _prompt_yes_no(
            "Share one HTTP server across several clients? [y/N]: ",
            default=False,
            input_fn=input_fn,
        )
        if enable_http:
            updates["TELEGRAM_MCP_HTTP_TOKEN"] = secrets.token_urlsafe(32)
            if not existing_env.get("MCP_TRANSPORT", "").strip():
                updates["MCP_TRANSPORT"] = "http"
            http_token_generated = True

    if guided:
        # A partial .env would make the next setup skip login. Publish all keys at
        # once and leave any configuration created during authentication alone.
        with TemporaryDirectory(dir=env_path.parent) as tmp:
            staged = Path(tmp) / ".env"
            _update_env_file(staged, updates)
            os.link(staged, env_path)
    else:
        _update_env_file(env_path, updates)

    identity_parts: list[str] = []
    if full_name:
        identity_parts.append(full_name)
    if username:
        identity_parts.append(f"@{username}")
    if user_id is not None:
        identity_parts.append(f"id={user_id}")
    identity_desc = ", ".join(identity_parts) if identity_parts else "authorized"

    if not guided:
        print_fn("")
        print_fn(f"Authenticated account '{label}' ({identity_desc}).")
        permissions = " (chmod 600)" if os.name == "posix" else ""
        print_fn(f"Saved config:  {env_path}{permissions}")
        print_fn(f"Saved session: {session_file}{permissions}")
        if http_token_generated:
            print_fn("Generated TELEGRAM_MCP_HTTP_TOKEN and saved it to .env (not echoed for safety).")
        print_fn("")
        print_fn("Next steps:")
        quoted_env = _shell_quote(str(env_path))
        mode = "http" if http_token_generated or existing_env.get("TELEGRAM_MCP_HTTP_TOKEN") else "stdio"
        print_fn(f"  1. Verify setup:        gramgrep doctor --offline --env-file {quoted_env}")
        print_fn(f"  2. Generate MCP config: gramgrep config --mode {mode} --env-file {quoted_env}")
        if mode == "http":
            print_fn(f"  3. Start server:        gramgrep serve --env-file {quoted_env}")

    return InitResult(
        account=label,
        env_file=env_path,
        session_file=session_file,
        method=chosen_method,
        user_id=user_id if isinstance(user_id, int) else None,
        username=username,
        name=full_name,
        http_token_generated=http_token_generated,
        already_authorized=already_authorized,
    )


def run_init_cli(
    argv: Sequence[str],
    *,
    prog: str = "gramgrep init",
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
    client_factory: Callable[[str, int, str], Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    parser = build_init_parser(prog=prog)
    args = parser.parse_args(list(argv))
    try:
        asyncio.run(
            run_init(
                env_file=args.env_file,
                session_dir=args.session_dir,
                account=args.account,
                method=args.method,
                non_interactive=args.non_interactive,
                input_fn=input_fn,
                secret_fn=secret_fn,
                print_fn=print_fn,
                client_factory=client_factory,
                environ=environ,
            )
        )
    except KeyboardInterrupt:
        print_fn("\nSetup cancelled.")
        return 130
    except Exception as exc:
        print_fn(f"Error: {exc}")
        return 1
    return 0


# ---------------------------------------------------------------------------
# `gramgrep doctor`
# ---------------------------------------------------------------------------


def build_doctor_parser(prog: str = "gramgrep doctor") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Run environment, config, session, database, and connectivity diagnostics.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip live server / Telegram connectivity checks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON diagnostics.",
    )
    return parser


def _check_python() -> DoctorCheck:
    vi = sys.version_info
    version_str = f"{vi.major}.{vi.minor}.{vi.micro}"
    if vi >= (3, 13):
        return DoctorCheck(
            name="python",
            status="PASS",
            summary=f"Python {version_str} (>= 3.13)",
            details={"version": version_str, "required": ">=3.13"},
        )
    return DoctorCheck(
        name="python",
        status="FAIL",
        summary=f"Python {version_str} is below required >= 3.13",
        details={"version": version_str, "required": ">=3.13"},
    )


def _check_packages() -> DoctorCheck:
    versions: dict[str, str | None] = {}
    missing: list[str] = []
    for pkg in ("mcp", "telethon", "defusedxml", "pillow", "pypdf", "packaging"):
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            versions[pkg] = None
            missing.append(pkg)

    if missing:
        return DoctorCheck(
            name="packages",
            status="FAIL",
            summary=f"Missing required package(s): {', '.join(missing)}",
            details={"versions": versions, "missing": missing},
        )
    return DoctorCheck(
        name="packages",
        status="PASS",
        summary=", ".join(f"{key} {version}" for key, version in versions.items()),
        details={"versions": versions},
    )


def _resolve_target_env_path(
    env_file: str | Path | None,
    proc_env: Mapping[str, str],
) -> tuple[Path, bool]:
    if env_file is not None:
        return Path(env_file).expanduser(), True
    from_env = proc_env.get("TG_ENV_FILE", "").strip()
    if from_env:
        return Path(from_env).expanduser(), True
    return Path(".env"), False


def _check_env_file(
    target_path: Path,
    *,
    explicit: bool,
    config_loaded: bool,
) -> DoctorCheck:
    if not target_path.exists():
        if explicit:
            return DoctorCheck(
                name="env_file",
                status="FAIL",
                summary=f"Specified .env file not found: {target_path}",
                details={"path": str(target_path), "exists": False},
            )
        if config_loaded:
            return DoctorCheck(
                name="env_file",
                status="WARN",
                summary=f"No .env file at {target_path} (loaded from process environment)",
                details={"path": str(target_path), "exists": False},
            )
        return DoctorCheck(
            name="env_file",
            status="FAIL",
            summary=f"No .env file found at {target_path}; run `gramgrep init`",
            details={"path": str(target_path), "exists": False},
        )

    too_open, mode = _is_mode_too_open(target_path)
    mode_str = f"{mode:04o}" if mode is not None else "n/a"
    if too_open:
        return DoctorCheck(
            name="env_file",
            status="WARN",
            summary=f"{target_path} has permissive mode {mode_str}; run: chmod 600 {shlex.quote(str(target_path))}",
            details={"path": str(target_path), "exists": True, "mode": mode_str},
        )
    return DoctorCheck(
        name="env_file",
        status="PASS",
        summary=f"{target_path} (mode {mode_str})",
        details={"path": str(target_path), "exists": True, "mode": mode_str},
    )


def _check_sessions(cfg: AppConfig) -> DoctorCheck:
    account_details: list[dict[str, Any]] = []
    missing: list[str] = []
    permissive: list[str] = []

    for acc in cfg.accounts:
        if acc.session_string:
            account_details.append(
                {
                    "account": acc.label,
                    "type": "string",
                    "exists": True,
                }
            )
            continue
        if acc.session_path is None:
            missing.append(acc.label)
            account_details.append(
                {
                    "account": acc.label,
                    "type": "file",
                    "path": None,
                    "exists": False,
                }
            )
            continue

        session_file = canonical_session_file(acc.session_path)
        if not session_file.exists():
            missing.append(f"{acc.label} ({session_file})")
            account_details.append(
                {
                    "account": acc.label,
                    "type": "file",
                    "path": str(session_file),
                    "exists": False,
                }
            )
            continue

        too_open, mode = _is_mode_too_open(session_file)
        mode_str = f"{mode:04o}" if mode is not None else "n/a"
        entry: dict[str, Any] = {
            "account": acc.label,
            "type": "file",
            "path": str(session_file),
            "exists": True,
            "mode": mode_str,
        }
        if too_open:
            permissive.append(f"{acc.label} ({mode_str}; chmod 600 {session_file})")
            entry["permissive"] = True
        account_details.append(entry)

    if missing:
        return DoctorCheck(
            name="sessions",
            status="FAIL",
            summary=f"Missing session file(s): {', '.join(missing)}",
            details={"accounts": account_details},
        )
    if permissive:
        return DoctorCheck(
            name="sessions",
            status="WARN",
            summary=f"Permissive session file mode: {', '.join(permissive)}",
            details={"accounts": account_details},
        )
    return DoctorCheck(
        name="sessions",
        status="PASS",
        summary=f"{len(cfg.accounts)} session(s) present",
        details={"accounts": account_details},
    )


def _check_sqlite_db(name: str, db_path: Path) -> DoctorCheck:
    if not db_path.exists():
        return DoctorCheck(
            name=name,
            status="PASS",
            summary=f"Not initialized yet ({db_path})",
            details={"path": str(db_path), "exists": False},
        )
    if not db_path.is_file():
        return DoctorCheck(
            name=name,
            status="FAIL",
            summary=f"Path is not a regular file: {db_path}",
            details={"path": str(db_path), "exists": True},
        )
    try:
        size_bytes = db_path.stat().st_size
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            check_state_schema(conn, "mirror" if name == "mirror_db" else "watch")
            rows = conn.execute("PRAGMA quick_check").fetchall()
    except (sqlite3.Error, OSError, ValueError) as exc:
        return DoctorCheck(
            name=name,
            status="FAIL",
            summary=f"SQLite read error on {db_path}: {exc}",
            details={"path": str(db_path), "exists": True, "error": str(exc)},
        )

    results = [str(row[0]) for row in rows if row]
    if results == ["ok"]:
        return DoctorCheck(
            name=name,
            status="PASS",
            summary=f"Readable, PRAGMA quick_check=ok ({db_path}, {size_bytes} bytes)",
            details={"path": str(db_path), "exists": True, "size_bytes": size_bytes, "quick_check": "ok"},
        )
    return DoctorCheck(
        name=name,
        status="FAIL",
        summary=f"PRAGMA quick_check failed on {db_path}: {'; '.join(results)}",
        details={"path": str(db_path), "exists": True, "quick_check": results},
    )


def _parse_mcp_jsonrpc_response(resp: httpx.Response) -> dict[str, Any] | None:
    content_type = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        for line in resp.text.splitlines():
            stripped = line.strip()
            if stripped.startswith("data:"):
                payload_text = stripped[5:].strip()
                if not payload_text:
                    continue
                try:
                    parsed = json.loads(payload_text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _summarize_account_statuses(statuses: Sequence[Mapping[str, Any]]) -> tuple[CheckStatus, str]:
    if not statuses:
        return "FAIL", "no accounts reported"
    ready_parts: list[str] = []
    issue_parts: list[str] = []
    for item in statuses:
        label = str(item.get("account") or "unknown")
        if item.get("ready"):
            uname = item.get("username")
            tag = f"{label} (@{uname})" if uname else label
            ready_parts.append(tag)
        else:
            reason = str(
                item.get("error") or ("not authorized" if not item.get("authorized") else "disconnected")
            )
            issue_parts.append(f"{label}: {reason}")
    if not issue_parts:
        return "PASS", f"{len(ready_parts)}/{len(statuses)} ready ({', '.join(ready_parts)})"
    return "FAIL", f"{len(ready_parts)}/{len(statuses)} ready; issues: {', '.join(issue_parts)}"


async def _probe_running_http_server(
    cfg: AppConfig,
    *,
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> DoctorCheck | None:
    """Probe local HTTP `/healthz`; if alive, inspect `health` over HTTP without touching sessions."""
    probe_host = _probe_host_for_url(cfg.http.host)
    base_url = f"http://{probe_host}:{cfg.http.port}"
    health_tool = cfg.tool_name("health")
    client_cm = http_client_factory() if http_client_factory is not None else httpx.AsyncClient(timeout=2.0)

    healthz_detected = False
    try:
        async with client_cm as http_client:
            try:
                hz = await http_client.get(f"{base_url}/healthz")
            except (httpx.HTTPError, OSError):
                return None

            if hz.status_code != 200:
                return None
            try:
                hz_body = hz.json()
            except ValueError:
                return None
            if not isinstance(hz_body, dict) or hz_body.get("ok") is not True:
                return None

            healthz_detected = True
            # Running gramgrep server detected: query health tool over /mcp instead of touching .session files.
            headers: dict[str, str] = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            if cfg.http.http_token:
                headers["Authorization"] = f"Bearer {cfg.http.http_token}"

            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": health_tool, "arguments": {}},
            }
            try:
                mcp_resp = await http_client.post(f"{base_url}/mcp", json=payload, headers=headers)
            except (httpx.HTTPError, OSError) as exc:
                return DoctorCheck(
                    name="connectivity",
                    status="WARN",
                    summary=(
                        f"Live HTTP server at {base_url}/healthz detected, but /mcp probe failed ({exc}); "
                        "skipped direct session access to avoid lock"
                    ),
                    details={"via": "http", "url": base_url, "healthz_ok": True, "error": str(exc)},
                )

            if mcp_resp.status_code == 401:
                return DoctorCheck(
                    name="connectivity",
                    status="WARN",
                    summary=(
                        f"Live HTTP server at {base_url}/healthz detected, but /mcp returned 401 Unauthorized "
                        "(check TELEGRAM_MCP_HTTP_TOKEN); skipped direct session access"
                    ),
                    details={"via": "http", "url": base_url, "healthz_ok": True, "http_status": 401},
                )

            if mcp_resp.status_code != 200:
                return DoctorCheck(
                    name="connectivity",
                    status="WARN",
                    summary=(
                        f"Live HTTP server at {base_url}/healthz detected, but /mcp returned HTTP "
                        f"{mcp_resp.status_code}; skipped direct session access"
                    ),
                    details={
                        "via": "http",
                        "url": base_url,
                        "healthz_ok": True,
                        "http_status": mcp_resp.status_code,
                    },
                )

            rpc_body = _parse_mcp_jsonrpc_response(mcp_resp)
            if rpc_body is None or "error" in rpc_body:
                err_msg = rpc_body.get("error") if isinstance(rpc_body, dict) else "invalid JSON-RPC response"
                return DoctorCheck(
                    name="connectivity",
                    status="WARN",
                    summary=(
                        f"Live HTTP server at {base_url}/healthz detected, but {health_tool} returned error "
                        f"({err_msg}); skipped direct session access"
                    ),
                    details={"via": "http", "url": base_url, "healthz_ok": True},
                )

            result = rpc_body.get("result") or {}
            content = result.get("content") or []
            if not content or not isinstance(content, list) or not isinstance(content[0], dict):
                return DoctorCheck(
                    name="connectivity",
                    status="PASS",
                    summary=f"Live HTTP server healthy at {base_url} (skipped direct session access)",
                    details={"via": "http", "url": base_url, "healthz_ok": True},
                )

            text = content[0].get("text", "")
            try:
                tool_payload = json.loads(text)
            except (TypeError, ValueError):
                return DoctorCheck(
                    name="connectivity",
                    status="PASS",
                    summary=f"Live HTTP server healthy at {base_url} (skipped direct session access)",
                    details={"via": "http", "url": base_url, "healthz_ok": True},
                )

            data = tool_payload.get("data") if isinstance(tool_payload, dict) else None
            accounts = data.get("accounts") if isinstance(data, dict) else None
            if not isinstance(accounts, list):
                return DoctorCheck(
                    name="connectivity",
                    status="PASS",
                    summary=f"Live HTTP server healthy at {base_url} (skipped direct session access)",
                    details={"via": "http", "url": base_url, "healthz_ok": True},
                )

            status, acc_summary = _summarize_account_statuses(accounts)
            safe_accounts = [
                {
                    "account": a.get("account"),
                    "ready": bool(a.get("ready")),
                    "authorized": bool(a.get("authorized")),
                    "username": a.get("username"),
                    "error": a.get("error"),
                }
                for a in accounts
                if isinstance(a, dict)
            ]
            return DoctorCheck(
                name="connectivity",
                status=status,
                summary=f"Live HTTP server at {base_url} ({acc_summary})",
                details={"via": "http", "url": base_url, "healthz_ok": True, "accounts": safe_accounts},
            )
    except Exception as exc:
        if healthz_detected:
            return DoctorCheck(
                name="connectivity",
                status="WARN",
                summary=(
                    f"Live HTTP server at {base_url}/healthz detected, but /mcp check failed ({exc}); "
                    "skipped direct session access to avoid lock"
                ),
                details={"via": "http", "url": base_url, "healthz_ok": True, "error": str(exc)},
            )
        return None


async def _probe_direct_pool(
    cfg: AppConfig,
    *,
    client_factory: Callable[[AccountConfig], Any] | None = None,
) -> DoctorCheck:
    """Connect directly via ClientPool when no live HTTP server is listening."""
    existing_accounts: list[AccountConfig] = []
    missing_statuses: list[dict[str, Any]] = []

    for acc in cfg.accounts:
        if acc.session_string or client_factory is not None:
            existing_accounts.append(acc)
            continue
        if acc.session_path is not None and canonical_session_file(acc.session_path).exists():
            existing_accounts.append(acc)
        else:
            missing_statuses.append(
                {
                    "account": acc.label,
                    "ready": False,
                    "authorized": False,
                    "error": "SESSION_FILE_MISSING",
                }
            )

    if not existing_accounts:
        status, acc_summary = _summarize_account_statuses(missing_statuses)
        return DoctorCheck(
            name="connectivity",
            status=status,
            summary=f"Direct check skipped ({acc_summary})",
            details={"via": "direct", "accounts": missing_statuses},
        )

    probe_default = (
        cfg.default_account
        if any(a.label == cfg.default_account for a in existing_accounts)
        else existing_accounts[0].label
    )
    doctor_cfg = replace(
        cfg,
        accounts=tuple(existing_accounts),
        default_account=probe_default,
        connection_check_interval_sec=0.0,
    )
    pool = ClientPool(doctor_cfg, client_factory=client_factory)
    try:
        await pool.start()
        live_statuses = pool.account_statuses()
    finally:
        await pool.stop()

    combined: list[dict[str, Any]] = [
        {
            "account": s.get("account"),
            "ready": bool(s.get("ready")),
            "authorized": bool(s.get("authorized")),
            "username": s.get("username"),
            "error": s.get("error"),
        }
        for s in live_statuses
    ] + missing_statuses

    status, acc_summary = _summarize_account_statuses(combined)
    return DoctorCheck(
        name="connectivity",
        status=status,
        summary=f"Direct MTProto check ({acc_summary})",
        details={"via": "direct", "accounts": combined},
    )


async def run_doctor(
    *,
    env_file: str | Path | None = None,
    offline: bool = False,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[AccountConfig], Any] | None = None,
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> DoctorReport:
    """Run full diagnostic checks and return a structured DoctorReport."""
    proc_env = os.environ if environ is None else environ
    checks: list[DoctorCheck] = [
        _check_python(),
        _check_packages(),
    ]

    target_env_path, explicit_env = _resolve_target_env_path(env_file, proc_env)

    cfg: AppConfig | None = None
    cfg_error: str | None = None
    if not (explicit_env and not target_env_path.exists()):
        try:
            candidate = load_config(env_file=env_file, environ=proc_env)
            candidate.protected_files()
            cfg = candidate
        except Exception as exc:
            cfg_error = str(exc)

    checks.append(
        _check_env_file(
            target_env_path,
            explicit=explicit_env,
            config_loaded=(cfg is not None),
        )
    )

    if cfg is None:
        checks.append(
            DoctorCheck(
                name="config",
                status="FAIL",
                summary=f"Configuration invalid: {cfg_error or 'missing .env file'}",
                details={"error": cfg_error or "missing .env file"},
            )
        )
    else:
        account_labels = [a.label for a in cfg.accounts]
        exposed = sorted(cfg.tool_name(t) for t in cfg.security.registered_tools)
        allowlist_chats = len(cfg.security.allowed_chat_rules)
        allowlist_roots = len(cfg.security.allowed_roots)
        checks.append(
            DoctorCheck(
                name="config",
                status="PASS",
                summary=(
                    f"accounts={', '.join(account_labels)} (default={cfg.default_account}); "
                    f"tools={len(exposed)}; chat_allowlist={allowlist_chats}; "
                    f"root_allowlist={allowlist_roots}"
                ),
                details={
                    "accounts": account_labels,
                    "default_account": cfg.default_account,
                    "tool_prefix": cfg.tool_prefix,
                    "exposed_tools": exposed,
                    "allowed_chat_rules_count": allowlist_chats,
                    "allowed_roots_count": allowlist_roots,
                    "transport": cfg.http.transport,
                    "host": cfg.http.host,
                    "port": cfg.http.port,
                    "http_token_configured": bool(cfg.http.http_token),
                },
            )
        )
        checks.append(_check_sessions(cfg))
        checks.append(_check_sqlite_db("mirror_db", cfg.mirror.db_path))
        if cfg.webhooks is not None:
            checks.append(_check_sqlite_db("watch_db", cfg.webhooks.db_path))

    for binary in ("ffmpeg", "ffprobe"):
        path = which_fn(binary)
        checks.append(
            DoctorCheck(
                name=binary,
                status="PASS" if path else "WARN",
                summary=f"Found at {path}"
                if path
                else "Missing from PATH. Video grids and audio extraction need both ffmpeg and ffprobe.",
                details={"path": path, "available": bool(path)},
            )
        )

    if cfg is not None:
        if cfg.transcribe.configured:
            checks.append(
                DoctorCheck(
                    name="transcribe",
                    status="PASS",
                    summary=f"Configured (engine={cfg.transcribe.engine}, model={cfg.transcribe.model})",
                    details={
                        "configured": True,
                        "engine": cfg.transcribe.engine,
                        "model": cfg.transcribe.model,
                    },
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="transcribe",
                    status="WARN",
                    summary="Not configured (optional; set TELEGRAM_TRANSCRIBE_OPENAI_API_KEY for voice STT)",
                    details={"configured": False, "engine": cfg.transcribe.engine},
                )
            )

        if offline:
            checks.append(
                DoctorCheck(
                    name="connectivity",
                    status="PASS",
                    summary="Skipped (--offline)",
                    details={"skipped": True, "mode": "offline"},
                )
            )
        else:
            http_result = await _probe_running_http_server(
                cfg,
                http_client_factory=http_client_factory,
            )
            if http_result is not None:
                checks.append(http_result)
            else:
                checks.append(await _probe_direct_pool(cfg, client_factory=client_factory))

    return DoctorReport(version=__version__, offline=offline, checks=tuple(checks))


def format_doctor_table(report: DoctorReport) -> str:
    """Format a DoctorReport as a crisp, aligned plain-text table."""
    name_width = max((len(c.name) for c in report.checks), default=5)
    name_width = max(name_width, len("CHECK"))
    lines = [
        f"gramgrep doctor (v{report.version})",
        "-" * 76,
        f"{'STATUS':<6}  {'CHECK':<{name_width}}  DETAILS",
    ]
    for check in report.checks:
        lines.append(f"{check.status:<6}  {check.name:<{name_width}}  {check.summary}")
    passes = sum(1 for c in report.checks if c.status == "PASS")
    warns = sum(1 for c in report.checks if c.status == "WARN")
    fails = sum(1 for c in report.checks if c.status == "FAIL")
    lines.append("-" * 76)
    lines.append(f"Summary: {passes} PASS, {warns} WARN, {fails} FAIL (overall: {report.status})")
    return "\n".join(lines)


def run_doctor_cli(
    argv: Sequence[str],
    *,
    prog: str = "gramgrep doctor",
    print_fn: Callable[[str], None] = print,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[AccountConfig], Any] | None = None,
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> int:
    parser = build_doctor_parser(prog=prog)
    args = parser.parse_args(list(argv))
    report = asyncio.run(
        run_doctor(
            env_file=args.env_file,
            offline=args.offline,
            environ=environ,
            client_factory=client_factory,
            http_client_factory=http_client_factory,
            which_fn=which_fn,
        )
    )
    if args.as_json:
        print_fn(json.dumps(report.to_dict(), indent=2))
    else:
        print_fn(format_doctor_table(report))
    return report.exit_code


# ---------------------------------------------------------------------------
# `gramgrep config`
# ---------------------------------------------------------------------------


def build_config_parser(prog: str = "gramgrep config") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Print copy-pasteable MCP client configuration snippets for gramgrep.",
    )
    parser.add_argument(
        "--client",
        choices=(*SUPPORTED_CLIENTS, "all"),
        default="all",
        help="Target MCP client (default: all).",
    )
    parser.add_argument(
        "--mode",
        choices=("stdio", "http"),
        default="http",
        help="Transport mode for generated snippet: 'http' or 'stdio' (default: http).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help=f"Streamable HTTP endpoint URL (default: derived from --env-file or {DEFAULT_MCP_URL}).",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env file referenced by stdio snippets (default: .env).",
    )
    return parser


def _resolve_default_mcp_url(
    env_file: str | Path,
    environ: Mapping[str, str] | None = None,
) -> str:
    env_path = Path(env_file).expanduser()
    values: dict[str, str] = {}
    if env_path.exists():
        values.update(_read_env_file_values(env_path))
    if environ is not None:
        values.update(environ)
    else:
        for key in ("MCP_HOST", "MCP_PORT"):
            if key in os.environ:
                values[key] = os.environ[key]

    host = _probe_host_for_url(values.get("MCP_HOST", "127.0.0.1"))
    raw_port = values.get("MCP_PORT", "8765").strip()
    try:
        port = int(raw_port)
        if not (1 <= port <= 65535):
            port = 8765
    except ValueError:
        port = 8765
    return f"http://{host}:{port}/mcp"


def _render_single_client(client: str, *, mode: str, url: str, env_path_str: str) -> str:
    quoted_env = _shell_quote(env_path_str)
    quoted_url = _shell_quote(url)
    # Keep stdio on the version the operator installed and checked. GUI clients
    # often have a different PATH, so prefer the current environment's launcher.
    launcher = Path(sys.executable).with_name("gramgrep.exe" if _WINDOWS else "gramgrep")
    command = str(launcher) if launcher.is_file() else launcher.name
    stdio_args = ["--transport", "stdio", "--env-file", env_path_str]

    if client == "claude-code":
        if mode == "stdio":
            return "\n".join(
                [
                    "## Claude Code (stdio)",
                    f"claude mcp add --transport stdio telegram -- {_shell_quote(command)} --transport stdio --env-file {quoted_env}",
                ]
            )
        header = _shell_quote(f"Authorization: Bearer {TOKEN_PLACEHOLDER}")
        return f"## Claude Code (Streamable HTTP)\nclaude mcp add --transport http telegram {quoted_url} --header {header}"

    if client == "claude-desktop":
        if mode == "stdio":
            payload = {
                "mcpServers": {
                    "telegram": {
                        "command": command,
                        "args": stdio_args,
                    }
                }
            }
            return "\n".join(
                [
                    "## Claude Desktop (claude_desktop_config.json - stdio)",
                    json.dumps(payload, indent=2),
                ]
            )
        payload = {
            "mcpServers": {
                "telegram": {
                    "command": "npx",
                    "args": [
                        "-y",
                        "mcp-remote",
                        url,
                        "--header",
                        "Authorization:${GRAMGREP_AUTH_HEADER}",
                    ],
                    "env": {"GRAMGREP_AUTH_HEADER": f"Bearer {TOKEN_PLACEHOLDER}"},
                }
            }
        }
        return "\n".join(
            [
                "## Claude Desktop (claude_desktop_config.json - Streamable HTTP via mcp-remote)",
                json.dumps(payload, indent=2),
            ]
        )

    if client == "cursor":
        if mode == "stdio":
            payload = {
                "mcpServers": {
                    "telegram": {
                        "command": command,
                        "args": stdio_args,
                    }
                }
            }
            return "\n".join(
                [
                    "## Cursor (.cursor/mcp.json - stdio)",
                    json.dumps(payload, indent=2),
                ]
            )
        payload = {
            "mcpServers": {
                "telegram": {
                    "type": "streamableHttp",
                    "url": url,
                    "headers": {
                        "Authorization": f"Bearer {TOKEN_PLACEHOLDER}",
                    },
                }
            }
        }
        return "\n".join(
            [
                "## Cursor (.cursor/mcp.json - Streamable HTTP)",
                json.dumps(payload, indent=2),
            ]
        )

    if client == "codex":
        if mode == "stdio":
            toml_args = json.dumps(stdio_args, ensure_ascii=False)
            return "\n".join(
                [
                    "## Codex (CLI / ~/.codex/config.toml - stdio)",
                    f"codex mcp add telegram -- {_shell_quote(command)} --transport stdio --env-file {quoted_env}",
                    "",
                    "# Or add to ~/.codex/config.toml:",
                    "[mcp_servers.telegram]",
                    f"command = {json.dumps(command, ensure_ascii=False)}",
                    f"args = {toml_args}",
                ]
            )
        return "\n".join(
            [
                "## Codex (CLI / ~/.codex/config.toml - Streamable HTTP)",
                f"codex mcp add telegram --url {quoted_url} --bearer-token-env-var TELEGRAM_MCP_HTTP_TOKEN",
                "",
                "# Or add to ~/.codex/config.toml:",
                "[mcp_servers.telegram]",
                f"url = {json.dumps(url, ensure_ascii=False)}",
                f'http_headers = {{ Authorization = "Bearer {TOKEN_PLACEHOLDER}" }}',
            ]
        )

    if client == "t3-code":
        if mode == "stdio":
            payload = {
                "mcpServers": {
                    "telegram": {
                        "type": "stdio",
                        "command": command,
                        "args": stdio_args,
                    }
                }
            }
            return "\n".join(
                [
                    "## T3 Code (MCP JSON - stdio)",
                    json.dumps(payload, indent=2),
                ]
            )
        payload = {
            "mcpServers": {
                "telegram": {
                    "type": "http",
                    "url": url,
                    "headers": {
                        "Authorization": f"Bearer {TOKEN_PLACEHOLDER}",
                    },
                }
            }
        }
        return "\n".join(
            [
                "## T3 Code (MCP JSON - Streamable HTTP)",
                json.dumps(payload, indent=2),
            ]
        )

    raise ValueError(f"Unsupported client '{client}'. Expected one of: {', '.join(SUPPORTED_CLIENTS)}, all")


def render_client_config(
    client: str = "all",
    *,
    mode: str = "http",
    url: str | None = None,
    env_file: str | Path = ".env",
    environ: Mapping[str, str] | None = None,
) -> str:
    """Generate copy-pasteable MCP configuration snippet(s) without leaking real secrets."""
    if mode not in ("stdio", "http"):
        raise ValueError(f"Unsupported mode '{mode}'. Expected 'stdio' or 'http'.")

    resolved_url = url.strip() if url and url.strip() else _resolve_default_mcp_url(env_file, environ=environ)
    env_path_str = str(Path(env_file).expanduser().resolve())

    targets = SUPPORTED_CLIENTS if client == "all" else (client,)
    sections = [
        _render_single_client(target, mode=mode, url=resolved_url, env_path_str=env_path_str)
        for target in targets
    ]
    if mode == "http":
        sections.append(
            f"# Note: Replace {TOKEN_PLACEHOLDER} with TELEGRAM_MCP_HTTP_TOKEN from your .env file."
        )
    return "\n\n".join(sections)


def run_config_cli(
    argv: Sequence[str],
    *,
    prog: str = "gramgrep config",
    print_fn: Callable[[str], None] = print,
    environ: Mapping[str, str] | None = None,
) -> int:
    parser = build_config_parser(prog=prog)
    args = parser.parse_args(list(argv))
    output = render_client_config(
        client=args.client,
        mode=args.mode,
        url=args.url,
        env_file=args.env_file,
        environ=environ,
    )
    print_fn(output)
    return 0
