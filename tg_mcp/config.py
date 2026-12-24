"""Configuration loader compatible with existing telegram-mcp .env files."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

READ_TOOLS: frozenset[str] = frozenset(
    {
        "sql",
        "chats",
        "messages",
        "search",
        "people",
        "media",
        "wait",
        "batch",
        "health",
    }
)
WRITE_TOOLS: frozenset[str] = frozenset({"draft", "send", "watch", "message_action", "triage"})
ALL_TOOLS: frozenset[str] = READ_TOOLS | WRITE_TOOLS

_TOOL_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Backward-compatible mapping from legacy chigwell/telegram-mcp TELEGRAM_EXPOSED_TOOLS names
_LEGACY_TOOL_MAP: dict[str, set[str]] = {
    "save_draft": {"draft"},
    "clear_draft": {"draft"},
    "send_message": {"send"},
    "send_file": {"send"},
    "reply_to_message": {"send"},
    "download_media": {"media"},
}


@dataclass(frozen=True, slots=True)
class AccountConfig:
    label: str
    api_id: int
    api_hash: str
    session_path: Path | None = None
    session_string: str | None = None
    expected_username: str | None = None


@dataclass(frozen=True, slots=True)
class TranscribeConfig:
    engine: str = "openai"
    api_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "whisper-1"
    auto_chats: frozenset[tuple[str, int, int | None]] = frozenset()
    timed_model: str = ""
    telegram_on_read: bool = False
    priority: str = "external"
    include_transcripts: bool = True

    def __post_init__(self) -> None:
        if self.priority not in {"external", "telegram"}:
            raise ValueError("TELEGRAM_TRANSCRIBE_PRIORITY must be external or telegram.")

    @property
    def timestamp_model(self) -> str | None:
        if self.timed_model:
            return self.timed_model
        return self.model if self.model in {"whisper-1", "gpt-4o-transcribe-diarize"} else None

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_url)


@dataclass(frozen=True, slots=True)
class MirrorConfig:
    db_path: Path
    retention_days: int = 90
    boot_chats: int = 40
    boot_messages_per_chat: int = 30
    dialog_limit: int = 1000
    sync_enabled: bool = True
    periodic_refresh_sec: int = 300
    sql_max_rows: int = 200
    sql_max_bytes: int = 65536
    sql_step_limit: int = 500_000


@dataclass(frozen=True, slots=True)
class SecurityConfig:
    exposed_tools: frozenset[str]
    allow_media_download: bool
    allow_file_send: bool
    allowed_chat_rules: tuple[str, ...]
    allowed_roots: tuple[Path, ...]
    server_roots_only: bool
    download_subdir: str
    audit_log_path: Path

    @property
    def registered_tools(self) -> frozenset[str]:
        if any(rule.strip() for rule in self.allowed_chat_rules):
            return self.exposed_tools - {"sql"}
        return self.exposed_tools


@dataclass(frozen=True, slots=True)
class HttpConfig:
    transport: str = "http"  # "http" | "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    http_token: str | None = None
    allowed_hosts: tuple[str, ...] = ("127.0.0.1:*", "localhost:*", "[::1]:*")
    allowed_origins: tuple[str, ...] = (
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    )


@dataclass(frozen=True, slots=True)
class WebhookSettings:
    db_path: Path
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
    allow_http_loopback: bool = True
    request_timeout_sec: float = 10.0
    max_watches: int = 50


@dataclass(frozen=True, slots=True)
class AppConfig:
    accounts: tuple[AccountConfig, ...]
    default_account: str
    security: SecurityConfig
    transcribe: TranscribeConfig
    mirror: MirrorConfig
    http: HttpConfig
    webhooks: WebhookSettings | None = None
    tool_prefix: str = ""
    tool_timeout_sec: float = 55.0
    connect_timeout_sec: float = 20.0
    connection_check_interval_sec: float = 60.0
    env_file: Path | None = None
    session_dir: Path = field(default_factory=Path.cwd)
    update_check: str = "manual"

    def account_map(self) -> dict[str, AccountConfig]:
        return {a.label: a for a in self.accounts}

    def tool_name(self, canonical: str) -> str:
        return f"{self.tool_prefix}{canonical}"

    @property
    def telegram_voice_enabled(self) -> bool:
        return (
            self.transcribe.include_transcripts
            and self.transcribe.telegram_on_read
            and {"messages", "media"} <= self.security.registered_tools
        )

    def protected_files(self) -> frozenset[Path]:
        """Reserve private files and SQLite sidecars before opening any state stores."""
        databases = {"TG_MIRROR_DB_PATH": self.mirror.db_path}
        if self.webhooks is not None:
            databases["TG_WATCH_DB_PATH"] = self.webhooks.db_path
        for acc in self.accounts:
            if acc.session_path is not None and not acc.session_string:
                databases[f"session {acc.label}"] = canonical_session_file(acc.session_path)

        if self.security.audit_log_path.is_symlink():
            raise ValueError("TG_AUDIT_LOG_PATH must not be a symbolic link.")
        files = [("TG_AUDIT_LOG_PATH", self.security.audit_log_path)]
        if self.env_file:
            files.append(("environment file", self.env_file))
        for label, db in databases.items():
            db = db.expanduser().resolve()
            for suffix in ("", "-wal", "-shm", "-journal"):
                files.append((label + suffix, Path(str(db) + suffix)))

        paths: dict[Path, str] = {}
        inodes: dict[tuple[int, int], str] = {}
        for label, path in files:
            path = path.expanduser().resolve()
            if path in paths:
                raise ValueError(f"{label} and {paths[path]} must use distinct files.")
            paths[path] = label
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            key = info.st_dev, info.st_ino
            if key in inodes:
                raise ValueError(f"{label} and {inodes[key]} must use distinct files.")
            inodes[key] = label
        return frozenset(paths)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_auto_chats(raw: str | None, accounts: set[str]) -> frozenset[tuple[str, int, int | None]]:
    result: set[tuple[str, int, int | None]] = set()
    for entry in _parse_csv(raw):
        parts = entry.split(":")
        if (
            len(parts) not in (2, 3)
            or parts[0] not in accounts
            or not re.fullmatch(r"-?[1-9][0-9]{0,17}", parts[1])
            or (
                len(parts) == 3
                and (not re.fullmatch(r"[1-9][0-9]{0,9}", parts[2]) or int(parts[2]) > 2**31 - 1)
            )
        ):
            raise ValueError("TG_MIRROR_AUTO_STT requires account:chat_id[:topic_id] for each chat.")
        result.add((parts[0], int(parts[1]), int(parts[2]) if len(parts) == 3 else None))
    return frozenset(result)


def parse_tool_prefix(raw: str | None) -> str:
    """Validate optional TG_TOOL_PREFIX (empty string by default)."""
    if raw is None:
        return ""
    prefix = raw.strip()
    if not prefix:
        return ""
    if not _TOOL_PREFIX_RE.match(prefix):
        raise ValueError(
            f"Invalid TG_TOOL_PREFIX '{raw}'. Expected 1-32 characters matching [A-Za-z0-9_-] or empty."
        )
    return prefix


def _normalize_canonical_tool(key: str, *, tool_prefix: str = "") -> str | None:
    if key in ALL_TOOLS:
        return key
    if tool_prefix:
        lower_prefix = tool_prefix.lower()
        if key.startswith(lower_prefix):
            stripped = key[len(lower_prefix) :]
            if stripped in ALL_TOOLS:
                return stripped
    if key.startswith("tg_"):
        stripped = key[3:]
        if stripped in ALL_TOOLS:
            return stripped
    return None


def parse_exposed_tools(
    raw: str | None,
    *,
    tool_prefix: str = "",
) -> tuple[frozenset[str], bool, bool]:
    """Parse TELEGRAM_EXPOSED_TOOLS into (canonical_tool_names, allow_media_download, allow_file_send)."""
    spec = (raw or "read-only").strip() or "read-only"
    if spec.lower() == "all":
        return ALL_TOOLS, True, True

    lower = spec.lower()
    if lower == "read-only":
        return READ_TOOLS, False, False

    tools: set[str] = set()
    allow_download = False
    allow_file_send = False

    if lower.startswith("read-only+"):
        tools.update(READ_TOOLS)
        extras = [x.strip() for x in spec[len("read-only+") :].split(",") if x.strip()]
    else:
        extras = [x.strip() for x in spec.split(",") if x.strip()]

    for item in extras:
        key = item.lower()
        canonical = _normalize_canonical_tool(key, tool_prefix=tool_prefix)
        if canonical is not None:
            tools.add(canonical)
            if canonical == "media":
                allow_download = True
            if canonical == "send":
                allow_file_send = True
        elif key in _LEGACY_TOOL_MAP:
            tools.update(_LEGACY_TOOL_MAP[key])
            if key == "download_media":
                allow_download = True
            if key == "send_file":
                allow_file_send = True
        elif key == "read-only":
            tools.update(READ_TOOLS)

    # Always expose health so callers and operators can diagnose configuration.
    tools.add("health")
    return frozenset(tools), allow_download, allow_file_send


def _resolve_session_path(raw: str, session_dir: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = session_dir / p
    return p


def canonical_session_file(path: Path) -> Path:
    # Telethon adds the suffix before opening the file, including for symlinked sessions.
    raw = str(path.expanduser())
    if not raw.endswith(".session"):
        raw = f"{raw}.session"
    return Path(raw).resolve()


def _discover_accounts(env: Mapping[str, str], session_dir: Path) -> tuple[AccountConfig, ...]:
    default_api_id_raw = env.get("TELEGRAM_API_ID", "").strip()
    default_api_hash = env.get("TELEGRAM_API_HASH", "").strip()

    labels: list[str] = []
    seen: set[str] = set()

    def _add_label(label: str) -> None:
        key = label.lower()
        if key not in seen:
            seen.add(key)
            labels.append(key)

    # Discover labeled accounts in stable env order (ignoring blank values).
    for k, v in env.items():
        if not v or not v.strip():
            continue
        for prefix in ("TELEGRAM_SESSION_STRING_", "TELEGRAM_SESSION_NAME_"):
            if k.startswith(prefix) and len(k) > len(prefix):
                _add_label(k[len(prefix) :])

    # Single unlabeled default account if configured with a non-blank session.
    if env.get("TELEGRAM_SESSION_STRING", "").strip() or env.get("TELEGRAM_SESSION_NAME", "").strip():
        _add_label("default")

    accounts: list[AccountConfig] = []
    seen_session_files: dict[Path, str] = {}
    for label in labels:
        suffix = "" if label == "default" else f"_{label.upper()}"
        api_id_raw = env.get(f"TELEGRAM_API_ID{suffix}", default_api_id_raw).strip()
        api_hash = env.get(f"TELEGRAM_API_HASH{suffix}", default_api_hash).strip()
        if not api_id_raw or not api_hash:
            raise ValueError(f"Missing TELEGRAM_API_ID/TELEGRAM_API_HASH for account '{label}'")
        api_id = int(api_id_raw)

        sess_string = env.get(f"TELEGRAM_SESSION_STRING{suffix}", "").strip() or None
        sess_name = env.get(f"TELEGRAM_SESSION_NAME{suffix}", "").strip() or None
        expected_user = env.get(f"TELEGRAM_EXPECTED_USERNAME{suffix}", "").strip().lstrip("@") or None

        sess_path = _resolve_session_path(sess_name, session_dir) if sess_name and not sess_string else None
        if sess_path is not None:
            canon_file = canonical_session_file(sess_path)
            existing_label = seen_session_files.get(canon_file)
            if existing_label is not None:
                raise ValueError(
                    f"Accounts '{existing_label}' and '{label}' resolve to the same "
                    f"Telethon session file: {canon_file}"
                )
            seen_session_files[canon_file] = label

        accounts.append(
            AccountConfig(
                label=label,
                api_id=api_id,
                api_hash=api_hash,
                session_path=sess_path,
                session_string=sess_string,
                expected_username=expected_user,
            )
        )

    return tuple(accounts)


def load_config(
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load AppConfig merging .env file (lower precedence) and process environ (higher precedence)."""
    base_env = dict(os.environ if environ is None else environ)
    resolved_env_file: Path | None = None
    candidate = env_file or base_env.get("TG_ENV_FILE")
    if candidate:
        p = Path(candidate).expanduser()
        if p.exists():
            resolved_env_file = p
    elif Path(".env").exists():
        resolved_env_file = Path(".env").resolve()

    merged: dict[str, str] = {}
    if resolved_env_file is not None:
        for k, v in dotenv_values(resolved_env_file).items():
            if v is not None:
                merged[k] = v
    merged.update(base_env)

    session_dir_raw = merged.get("TELEGRAM_SESSION_DIR")
    if session_dir_raw:
        session_dir = Path(session_dir_raw).expanduser().resolve()
    elif resolved_env_file is not None:
        session_dir = resolved_env_file.parent.resolve()
    else:
        session_dir = Path.cwd().resolve()

    accounts = _discover_accounts(merged, session_dir)
    if not accounts:
        raise ValueError(
            "No Telegram accounts configured. Set TELEGRAM_SESSION_NAME[_LABEL] or TELEGRAM_SESSION_STRING[_LABEL]."
        )

    account_labels = {a.label for a in accounts}
    raw_default = merged.get("TG_DEFAULT_ACCOUNT", "").strip().lower()
    if raw_default and raw_default in account_labels:
        default_account = raw_default
    elif "personal" in account_labels:
        default_account = "personal"
    elif "default" in account_labels:
        default_account = "default"
    else:
        default_account = accounts[0].label

    tool_prefix = parse_tool_prefix(merged.get("TG_TOOL_PREFIX"))
    update_check = merged.get("TG_UPDATE_CHECK", "").strip().lower() or "manual"
    if update_check not in {"manual", "daily", "off"}:
        raise ValueError("TG_UPDATE_CHECK must be manual, daily or off.")
    exposed_tools, allow_download, allow_file_send = parse_exposed_tools(
        merged.get("TELEGRAM_EXPOSED_TOOLS"),
        tool_prefix=tool_prefix,
    )

    roots_raw = _parse_csv(merged.get("TELEGRAM_ALLOWED_ROOTS"))
    allowed_roots = tuple(Path(r).expanduser().resolve() for r in roots_raw)
    download_subdir = merged.get("TELEGRAM_DOWNLOAD_SUBDIR", "").strip()

    default_data_dir = Path(merged.get("TG_DATA_DIR", str(Path.cwd() / "data"))).expanduser().resolve()
    db_path = (
        Path(merged.get("TG_MIRROR_DB_PATH", str(default_data_dir / "mirror.sqlite3"))).expanduser().resolve()
    )
    watch_db_path = (
        Path(merged.get("TG_WATCH_DB_PATH", str(default_data_dir / "watches.sqlite3"))).expanduser().resolve()
    )
    # Keep the last component intact so O_NOFOLLOW also protects configured paths.
    audit_path = (
        Path(merged.get("TG_AUDIT_LOG_PATH", str(default_data_dir / "audit.jsonl"))).expanduser().absolute()
    )

    security = SecurityConfig(
        exposed_tools=exposed_tools,
        allow_media_download=allow_download,
        allow_file_send=allow_file_send,
        allowed_chat_rules=_parse_csv(merged.get("TELEGRAM_ALLOWED_CHAT_IDS")),
        allowed_roots=allowed_roots,
        server_roots_only=_parse_bool(merged.get("TELEGRAM_SERVER_ROOTS_ONLY"), default=True),
        download_subdir=download_subdir,
        audit_log_path=audit_path,
    )

    transcribe = TranscribeConfig(
        include_transcripts=_parse_bool(merged.get("TELEGRAM_INCLUDE_TRANSCRIPTS"), default=True),
        telegram_on_read=_parse_bool(merged.get("TELEGRAM_TRANSCRIBE_ON_READ")),
        priority=merged.get("TELEGRAM_TRANSCRIBE_PRIORITY", "").strip().lower() or "external",
        auto_chats=_parse_auto_chats(merged.get("TG_MIRROR_AUTO_STT"), account_labels),
        engine=merged.get("TELEGRAM_TRANSCRIBE_ENGINE", "openai").strip().lower() or "openai",
        api_url=merged.get("TELEGRAM_TRANSCRIBE_OPENAI_URL", "https://api.openai.com/v1").strip().rstrip("/"),
        api_key=merged.get("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "").strip(),
        model=merged.get("TELEGRAM_TRANSCRIBE_OPENAI_MODEL", "whisper-1").strip() or "whisper-1",
        timed_model=merged.get("TELEGRAM_TRANSCRIBE_TIMED_MODEL", "").strip(),
    )

    mirror = MirrorConfig(
        db_path=db_path,
        retention_days=max(1, int(merged.get("TG_MIRROR_RETENTION_DAYS", "90"))),
        dialog_limit=max(1, min(1000, int(merged.get("TG_MIRROR_DIALOG_LIMIT", "1000")))),
        boot_chats=max(0, int(merged.get("TG_MIRROR_BOOT_CHATS", "40"))),
        boot_messages_per_chat=max(0, int(merged.get("TG_MIRROR_BOOT_MSGS", "30"))),
        sync_enabled=_parse_bool(merged.get("TG_MIRROR_SYNC_ENABLED"), default=True),
        periodic_refresh_sec=max(30, int(merged.get("TG_MIRROR_REFRESH_SEC", "300"))),
        sql_max_rows=max(1, int(merged.get("TG_SQL_MAX_ROWS", "200"))),
        sql_max_bytes=max(4096, int(merged.get("TG_SQL_MAX_BYTES", "65536"))),
        sql_step_limit=max(10_000, int(merged.get("TG_SQL_STEP_LIMIT", "500000"))),
    )

    if transcribe.auto_chats and not (
        "media" in exposed_tools and transcribe.configured and mirror.sync_enabled
    ):
        raise ValueError(
            "TG_MIRROR_AUTO_STT requires media exposure, mirror sync and configured transcription."
        )

    allowed_hosts = _parse_csv(merged.get("MCP_ALLOWED_HOSTS")) or (
        "127.0.0.1:*",
        "localhost:*",
        "[::1]:*",
    )
    allowed_origins = _parse_csv(merged.get("MCP_ALLOWED_ORIGINS")) or (
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    )
    http = HttpConfig(
        transport=merged.get("MCP_TRANSPORT", "http").strip().lower() or "http",
        host=merged.get("MCP_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(merged.get("MCP_PORT", "8765")),
        http_token=merged.get("TELEGRAM_MCP_HTTP_TOKEN", "").strip() or None,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

    webhook_hosts = _parse_csv(merged.get("TG_WEBHOOK_ALLOWED_HOSTS")) or (
        "127.0.0.1",
        "localhost",
        "::1",
    )
    webhooks = WebhookSettings(
        db_path=watch_db_path,
        allowed_hosts=webhook_hosts,
        allow_http_loopback=_parse_bool(merged.get("TG_WEBHOOK_ALLOW_HTTP_LOOPBACK"), default=True),
        request_timeout_sec=max(1.0, float(merged.get("TG_WEBHOOK_TIMEOUT_SEC", "10"))),
        max_watches=max(1, int(merged.get("TG_WEBHOOK_MAX_WATCHES", "50"))),
    )

    return AppConfig(
        accounts=accounts,
        default_account=default_account,
        security=security,
        transcribe=transcribe,
        mirror=mirror,
        http=http,
        webhooks=webhooks,
        tool_prefix=tool_prefix,
        tool_timeout_sec=float(merged.get("TELEGRAM_TOOL_TIMEOUT_SECONDS", "55")),
        connect_timeout_sec=float(merged.get("TELEGRAM_DIRECT_CONNECT_TIMEOUT", "20")),
        connection_check_interval_sec=float(merged.get("TELEGRAM_CONNECTION_CHECK_INTERVAL", "60")),
        env_file=resolved_env_file,
        session_dir=session_dir,
        update_check=update_check,
    )
