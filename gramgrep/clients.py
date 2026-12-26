"""MTProto Telethon client pool, identity enforcement, peer cache, and error unwrapping."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import telethon.errors as telethon_errors
from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    PeerIdInvalidError,
    PremiumAccountRequiredError,
    RPCError,
    SlowModeWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl import functions, types

from gramgrep.config import AccountConfig, AppConfig
from gramgrep.floodgate import FloodGate
from gramgrep.models import GramgrepError
from gramgrep.security import sanitize_name

logger = logging.getLogger(__name__)

_TME_PRIVATE_CHANNEL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/c/([1-9]\d*)(?:/\d+)*/?(?:\?.*)?$",
    re.IGNORECASE,
)
_TME_USERNAME_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)*/?(?:\?.*)?$",
    re.IGNORECASE,
)
_TME_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/",
    re.IGNORECASE,
)
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_INVALID_CHAT_MESSAGE = (
    "Chat identifier must be a numeric chat_id, @username, +phone, t.me link, or alias. "
    "Use chats or sql to find a chat_id by title."
)
_PHONE_CLEAN_RE = re.compile(r"[\s\-()]+")
_NOT_FOUND_VALUE_MARKERS = (
    "no user has",
    "cannot find any entity",
    "could not find the input entity",
    "nobody is using this username",
)


_FLOOD_PREMIUM_WAIT_ERROR = getattr(telethon_errors, "FloodPremiumWaitError", None)
_FLOOD_WAIT_ERRORS: tuple[type[BaseException], ...] = (
    (FloodWaitError, _FLOOD_PREMIUM_WAIT_ERROR)
    if isinstance(_FLOOD_PREMIUM_WAIT_ERROR, type)
    else (FloodWaitError,)
)


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_mute_until(raw_mute: Any) -> float | None:
    if raw_mute is None or isinstance(raw_mute, bool):
        return None
    if isinstance(raw_mute, datetime):
        dt = raw_mute if raw_mute.tzinfo is not None else raw_mute.replace(tzinfo=UTC)
        return float(dt.astimezone(UTC).timestamp())
    if isinstance(raw_mute, (int, float)):
        return float(raw_mute)
    return None


def _extract_notify_entry(settings: Any) -> dict[str, Any]:
    """Convert PeerNotifySettings into `{'silent': bool | None, 'mute_until': float | None}`."""
    if settings is None:
        return {"silent": None, "mute_until": None}
    if isinstance(settings, Mapping):
        raw_silent = settings.get("silent")
        raw_mute = settings.get("mute_until")
    else:
        raw_silent = getattr(settings, "silent", None)
        raw_mute = getattr(settings, "mute_until", None)
    silent = raw_silent if isinstance(raw_silent, bool) else None
    mute_until = _normalize_mute_until(raw_mute)
    return {"silent": silent, "mute_until": mute_until}


def _active_usernames(entity: Any) -> list[str]:
    """Return active usernames (primary + active collectible usernames) preserving order."""
    found: list[str] = []
    seen: set[str] = set()
    primary = getattr(entity, "username", None)
    if isinstance(primary, str):
        clean = primary.strip().lstrip("@")
        if clean:
            seen.add(clean.lower())
            found.append(clean)
    collectibles = getattr(entity, "usernames", None) or ()
    for item in collectibles:
        if not getattr(item, "active", False):
            continue
        uname = getattr(item, "username", None)
        if isinstance(uname, str):
            clean = uname.strip().lstrip("@")
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                found.append(clean)
    return found


def _entity_peer_id(entity: Any) -> int | None:
    if entity is None:
        return None
    try:
        return int(utils.get_peer_id(entity))
    except (TypeError, ValueError):
        raw = getattr(entity, "id", None)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        return None


def _is_int_string(value: str) -> bool:
    if not value:
        return False
    if value[0] == "-":
        return len(value) > 1 and value[1:].isdigit()
    # Explicitly exclude leading '+' so phone numbers like "+7999..." are never treated as int IDs.
    return value.isdigit()


def _is_client_connected(client: Any) -> bool:
    if client is None:
        return False
    fn = getattr(client, "is_connected", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


async def _safe_disconnect(client: Any) -> None:
    if client is None:
        return
    fn = getattr(client, "disconnect", None)
    if not callable(fn):
        return
    try:
        res = fn()
        if inspect.isawaitable(res):
            await res
    except Exception:
        logger.debug("Error disconnecting Telethon client", exc_info=True)


def default_client_factory(acc: AccountConfig) -> TelegramClient:
    """Create a Telethon TelegramClient with fail-fast FloodWait behavior."""
    if acc.session_string:
        session: Any = StringSession(acc.session_string)
    elif acc.session_path is not None:
        raw = str(acc.session_path)
        if raw.endswith(".session"):
            raw = raw[: -len(".session")]
        session = raw
    else:
        raise ValueError(f"Account '{acc.label}' has neither session_string nor session_path configured.")

    return TelegramClient(
        session,
        acc.api_id,
        acc.api_hash,
        flood_sleep_threshold=0,
        auto_reconnect=True,
    )


def unwrap_telethon_error(
    exc: Exception,
    *,
    account: str,
    category: str,
    floodgate: FloodGate | None = None,
) -> GramgrepError:
    """Convert Telethon / timeout exceptions into structured `GramgrepError` instances."""
    if isinstance(exc, GramgrepError):
        return exc

    if isinstance(exc, _FLOOD_WAIT_ERRORS) or (
        type(exc).__name__ in {"FloodWaitError", "FloodPremiumWaitError"} and hasattr(exc, "seconds")
    ):
        seconds = float(getattr(exc, "seconds", 0) or 0)
        if floodgate is not None:
            floodgate.record_flood_wait(account, category, seconds)
        return GramgrepError(
            "FLOOD_WAIT",
            f"Telegram requested a {seconds:.0f}s wait on account '{account}' ({category}).",
            retry_after_sec=seconds,
            detail={
                "account": account,
                "category": category,
                "seconds": seconds,
                "rpc_error": type(exc).__name__,
            },
        )

    if isinstance(exc, SlowModeWaitError):
        seconds = float(getattr(exc, "seconds", 0) or 0)
        return GramgrepError(
            "FLOOD_WAIT",
            f"Chat slow mode requires waiting {seconds:.0f}s on account '{account}'.",
            retry_after_sec=seconds,
            detail={
                "account": account,
                "category": category,
                "seconds": seconds,
                "rpc_error": type(exc).__name__,
            },
        )

    if isinstance(exc, PremiumAccountRequiredError):
        return GramgrepError(
            "PREMIUM_REQUIRED",
            f"Telegram Premium is required on account '{account}' for '{category}'.",
            detail={"account": account, "category": category, "rpc_error": type(exc).__name__},
        )

    if isinstance(exc, (UsernameInvalidError, UsernameNotOccupiedError, PeerIdInvalidError)):
        return GramgrepError(
            "NOT_FOUND",
            f"Telegram target not found: {exc}",
            detail={"account": account, "category": category, "rpc_error": type(exc).__name__},
        )

    if isinstance(exc, (ChatAdminRequiredError, ChatWriteForbiddenError, ChannelPrivateError)):
        return GramgrepError(
            "PERMISSION_DENIED",
            f"Telegram permission error ({type(exc).__name__}): {exc}",
            detail={"account": account, "category": category, "rpc_error": type(exc).__name__},
        )

    if isinstance(exc, RPCError):
        msg = getattr(exc, "message", None) or str(exc)
        detail: dict[str, Any] = {
            "account": account,
            "category": category,
            "rpc_error": type(exc).__name__,
        }
        code = getattr(exc, "code", None)
        if code is not None:
            detail["rpc_code"] = code
        return GramgrepError(
            "TELEGRAM_RPC_ERROR",
            f"Telegram RPC error ({type(exc).__name__}): {msg}",
            detail=detail,
        )

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return GramgrepError(
            "TIMEOUT",
            f"Telegram operation '{category}' timed out on account '{account}'.",
            detail={"account": account, "category": category},
        )

    if isinstance(exc, ValueError):
        lower = str(exc).lower()
        if any(marker in lower for marker in _NOT_FOUND_VALUE_MARKERS):
            return GramgrepError(
                "NOT_FOUND",
                str(exc),
                detail={"account": account, "category": category},
            )

    return GramgrepError(
        "TELEGRAM_ERROR",
        f"{type(exc).__name__}: {exc}",
        detail={"account": account, "category": category, "exception": type(exc).__name__},
    )


@dataclass
class AccountRuntime:
    """Live runtime state for a configured Telegram account."""

    config: AccountConfig
    client: Any = None
    connected: bool = False
    authorized: bool = False
    user_id: int | None = None
    username: str | None = None
    name: str | None = None
    is_premium: bool = False
    error: str | None = None
    last_check_utc: str | None = None
    notify_defaults: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return self.config.label

    @property
    def ready(self) -> bool:
        return self.connected and self.authorized and self.error is None and self.client is not None

    def to_status_dict(self, *, is_default: bool = False) -> dict[str, Any]:
        return {
            "account": self.config.label,
            "is_default": is_default,
            "connected": self.connected,
            "authorized": self.authorized,
            "ready": self.ready,
            "user_id": self.user_id,
            "username": self.username,
            "name": self.name,
            "is_premium": self.is_premium,
            "expected_username": self.config.expected_username,
            "error": self.error,
            "last_check_utc": self.last_check_utc,
            "notify_defaults": {k: dict(v) for k, v in self.notify_defaults.items()},
        }


class ClientPool:
    """Manages multiple Telethon MTProto accounts with health checks and entity caching."""

    def __init__(
        self,
        config: AppConfig,
        floodgate: FloodGate | None = None,
        client_factory: Callable[[AccountConfig], Any] | None = None,
        *,
        peer_cache_ttl_sec: float = 1800.0,
        peer_cache_max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._floodgate = floodgate
        self._client_factory = client_factory or default_client_factory
        self._peer_cache_ttl_sec = max(0.0, float(peer_cache_ttl_sec))
        self._peer_cache_max_entries = max(1, int(peer_cache_max_entries))
        self._clock = clock

        self._runtimes: dict[str, AccountRuntime] = {
            acc.label: AccountRuntime(config=acc) for acc in config.accounts
        }
        self._connect_locks: dict[str, asyncio.Lock] = {acc.label: asyncio.Lock() for acc in config.accounts}
        if self._floodgate is not None:
            for acc in config.accounts:
                self._floodgate.register_account(acc.label)

        # (account, normalized_key) -> (expires_monotonic, entity)
        self._peer_cache: OrderedDict[tuple[str, str], tuple[float, Any]] = OrderedDict()
        self._event_handler_callbacks: list[Callable[[AccountRuntime], Any]] = []
        self._attached_handlers: set[tuple[int, str, int]] = set()
        self._monitor_task: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def floodgate(self) -> FloodGate | None:
        return self._floodgate

    def register_event_handlers(self, callback: Callable[[AccountRuntime], Any]) -> None:
        """Register a hook invoked once per ready runtime's client to attach Telethon handlers."""
        if callback not in self._event_handler_callbacks:
            self._event_handler_callbacks.append(callback)
        for runtime in self._runtimes.values():
            if runtime.ready:
                self._attach_callbacks_to_runtime(runtime)

    def unregister_event_handlers(self, callback: Callable[[AccountRuntime], Any]) -> None:
        """Remove a previously registered event handler hook."""
        self._event_handler_callbacks = [cb for cb in self._event_handler_callbacks if cb != callback]
        cb_id = id(callback)
        self._attached_handlers = {entry for entry in self._attached_handlers if entry[0] != cb_id}

    def _attach_callbacks_to_runtime(self, runtime: AccountRuntime) -> None:
        if runtime.client is None:
            return
        client_id = id(runtime.client)
        for cb in list(self._event_handler_callbacks):
            key = (id(cb), runtime.label, client_id)
            if key in self._attached_handlers:
                continue
            try:
                cb(runtime)
                self._attached_handlers.add(key)
            except Exception:
                logger.exception(
                    "Failed to register event handlers for account '%s'",
                    runtime.label,
                )

    async def _connect_runtime(self, runtime: AccountRuntime) -> None:
        lock = self._connect_locks[runtime.label]
        async with lock:
            runtime.last_check_utc = _utc_now()
            timeout = self._config.connect_timeout_sec

            if runtime.client is None:
                try:
                    runtime.client = self._client_factory(runtime.config)
                except Exception as exc:
                    runtime.connected = False
                    runtime.authorized = False
                    runtime.error = f"CLIENT_INIT_ERROR: {exc}"
                    logger.warning(
                        "Failed to initialize client for account '%s': %s",
                        runtime.label,
                        exc,
                    )
                    return

            try:
                if not _is_client_connected(runtime.client):
                    await asyncio.wait_for(runtime.client.connect(), timeout=timeout)
            except TimeoutError:
                runtime.connected = False
                runtime.error = "CONNECT_TIMEOUT"
                logger.warning("Connection timeout for account '%s'", runtime.label)
                return
            except Exception as exc:
                runtime.connected = False
                runtime.error = f"CONNECT_ERROR: {exc}"
                logger.warning("Connection error for account '%s': %s", runtime.label, exc)
                return

            try:
                authorized = await asyncio.wait_for(runtime.client.is_user_authorized(), timeout=timeout)
            except TimeoutError:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = "AUTH_CHECK_TIMEOUT"
                return
            except Exception as exc:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = f"AUTH_CHECK_ERROR: {exc}"
                return

            if not authorized:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = "NOT_AUTHORIZED"
                logger.warning("Account '%s' session is not authorized", runtime.label)
                return

            try:
                me = await asyncio.wait_for(runtime.client.get_me(), timeout=timeout)
            except TimeoutError:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = "GET_ME_TIMEOUT"
                return
            except Exception as exc:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = f"GET_ME_ERROR: {exc}"
                return

            if me is None:
                runtime.connected = _is_client_connected(runtime.client)
                runtime.authorized = False
                runtime.error = "GET_ME_EMPTY"
                return

            active_usernames = _active_usernames(me)
            actual_username = active_usernames[0] if active_usernames else None
            first_name = sanitize_name(getattr(me, "first_name", None))
            last_name = sanitize_name(getattr(me, "last_name", None))
            full_name = (
                " ".join(part for part in (first_name, last_name) if part)
                or actual_username
                or str(getattr(me, "id", ""))
            )

            runtime.user_id = getattr(me, "id", None)
            runtime.username = actual_username
            runtime.name = full_name
            runtime.is_premium = bool(getattr(me, "premium", False))

            expected_raw = runtime.config.expected_username
            if expected_raw:
                expected_norm = expected_raw.strip().lstrip("@").lower()
                active_norms = {u.lower() for u in active_usernames}
                if expected_norm not in active_norms:
                    await _safe_disconnect(runtime.client)
                    runtime.connected = False
                    runtime.authorized = False
                    runtime.error = "EXPECTED_USERNAME_MISMATCH"
                    logger.error(
                        "Account '%s' expected username '@%s' but got %s; disconnected.",
                        runtime.label,
                        expected_norm,
                        ", ".join(f"@{u}" for u in active_usernames) or "<none>",
                    )
                    return

            runtime.connected = True
            runtime.authorized = True
            runtime.error = None
            await self.refresh_notify_defaults(runtime.label)
            self._attach_callbacks_to_runtime(runtime)

    async def refresh_notify_defaults(self, account: str) -> dict[str, dict[str, Any]]:
        """Fetch account-level notification defaults for users, chats, and broadcasts."""
        label = self.resolve_account_label(account)
        runtime = self._runtimes[label]
        client = runtime.client
        if client is None or not callable(client):
            return {k: dict(v) for k, v in runtime.notify_defaults.items()}

        updated: dict[str, dict[str, Any]] = {k: dict(v) for k, v in runtime.notify_defaults.items()}
        timeout = self._config.connect_timeout_sec
        for peer_kind, input_peer in (
            ("users", types.InputNotifyUsers()),
            ("chats", types.InputNotifyChats()),
            ("broadcasts", types.InputNotifyBroadcasts()),
        ):
            try:
                res = client(functions.account.GetNotifySettingsRequest(peer=input_peer))
                if inspect.isawaitable(res):
                    res = await asyncio.wait_for(res, timeout=timeout)
                if res is not None:
                    updated[peer_kind] = _extract_notify_entry(res)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "Failed to fetch %s notify defaults for account '%s': %s",
                    peer_kind,
                    label,
                    exc,
                )

        runtime.notify_defaults = updated
        return {k: dict(v) for k, v in runtime.notify_defaults.items()}

    def get_notify_defaults(self, account: str) -> dict[str, dict[str, Any]]:
        """Return cached account-level notification defaults."""
        label = self.resolve_account_label(account)
        runtime = self._runtimes[label]
        return {k: dict(v) for k, v in runtime.notify_defaults.items()}

    def update_notify_default(
        self,
        account: str,
        peer_kind: str,
        silent: bool | None,
        mute_until: float | None,
    ) -> None:
        """Update cached account-level notification default for a peer kind."""
        label = self.resolve_account_label(account)
        runtime = self._runtimes[label]
        kind = peer_kind.strip().lower()
        silent_val = silent if isinstance(silent, bool) else None
        mute_val = _normalize_mute_until(mute_until)
        runtime.notify_defaults[kind] = {"silent": silent_val, "mute_until": mute_val}

    async def start(self) -> None:
        """Connect all configured accounts without failing the server if one account errors."""
        self._stopped = False
        await asyncio.gather(*(self._connect_runtime(rt) for rt in self._runtimes.values()))
        interval = self._config.connection_check_interval_sec
        if interval > 0 and (self._monitor_task is None or self._monitor_task.done()):
            self._monitor_task = asyncio.create_task(
                self._monitor_loop(interval),
                name="gramgrep-connection-monitor",
            )

    async def _monitor_loop(self, interval_sec: float) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(interval_sec)
                if self._stopped:
                    break
                for runtime in self._runtimes.values():
                    if self._stopped:
                        break
                    # Never reconnect an account rejected for identity mismatch.
                    if runtime.error == "EXPECTED_USERNAME_MISMATCH":
                        continue
                    try:
                        if runtime.ready and _is_client_connected(runtime.client):
                            runtime.last_check_utc = _utc_now()
                            continue
                        if runtime.error == "NOT_AUTHORIZED" and _is_client_connected(runtime.client):
                            runtime.last_check_utc = _utc_now()
                            continue
                        await self._connect_runtime(runtime)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.debug(
                            "Health check failed for account '%s'",
                            runtime.label,
                            exc_info=True,
                        )
        except asyncio.CancelledError:
            return

    async def stop(self) -> None:
        """Cancel the background connection monitor and disconnect all clients cleanly."""
        self._stopped = True
        task = self._monitor_task
        self._monitor_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        for runtime in self._runtimes.values():
            await _safe_disconnect(runtime.client)
            runtime.connected = False

    def resolve_account_label(self, account: str | None) -> str:
        """Resolve an optional account label to a configured label or raise UNKNOWN_ACCOUNT."""
        if account is None or not account.strip():
            return self._config.default_account
        label = account.strip().lower()
        if label not in self._runtimes:
            raise GramgrepError(
                "UNKNOWN_ACCOUNT",
                f"Unknown Telegram account '{account}'. Available: {sorted(self._runtimes)}.",
                detail={"available_accounts": sorted(self._runtimes)},
            )
        return label

    def get_runtime(self, account: str | None = None) -> AccountRuntime:
        label = self.resolve_account_label(account)
        return self._runtimes[label]

    def get_client(self, account: str | None = None) -> tuple[str, Any]:
        """Return `(label, client)` if currently ready, else raise ACCOUNT_UNAVAILABLE."""
        label = self.resolve_account_label(account)
        runtime = self._runtimes[label]
        if not runtime.ready or not _is_client_connected(runtime.client):
            raise GramgrepError(
                "ACCOUNT_UNAVAILABLE",
                f"Account '{label}' is unavailable: {runtime.error or 'disconnected'}.",
                detail={"account": label, "reason": runtime.error or "disconnected"},
            )
        return label, runtime.client

    async def ensure_connected(self, account: str | None = None) -> tuple[str, Any, AccountRuntime]:
        """Ensure the requested account is connected & authorized, reconnecting if dropped."""
        label = self.resolve_account_label(account)
        runtime = self._runtimes[label]

        if runtime.error == "EXPECTED_USERNAME_MISMATCH":
            raise GramgrepError(
                "ACCOUNT_UNAVAILABLE",
                f"Account '{label}' refused due to EXPECTED_USERNAME_MISMATCH.",
                detail={"account": label, "reason": "EXPECTED_USERNAME_MISMATCH"},
            )

        is_conn = _is_client_connected(runtime.client)
        if runtime.error == "NOT_AUTHORIZED" and is_conn:
            raise GramgrepError(
                "ACCOUNT_UNAVAILABLE",
                f"Account '{label}' is not authorized.",
                detail={"account": label, "reason": "NOT_AUTHORIZED"},
            )

        if not runtime.ready or not is_conn:
            await self._connect_runtime(runtime)

        if not runtime.ready or not _is_client_connected(runtime.client):
            reason = runtime.error or "disconnected"
            raise GramgrepError(
                "ACCOUNT_UNAVAILABLE",
                f"Account '{label}' is unavailable: {reason}.",
                detail={"account": label, "reason": reason},
            )

        return label, runtime.client, runtime

    def _cache_get(self, account: str, key: str) -> Any | None:
        full_key = (account, key)
        entry = self._peer_cache.get(full_key)
        if entry is None:
            return None
        expires_at, entity = entry
        if self._peer_cache_ttl_sec > 0 and self._clock() >= expires_at:
            self._peer_cache.pop(full_key, None)
            return None
        self._peer_cache.move_to_end(full_key)
        return entity

    def _cache_put(self, account: str, key: str, entity: Any) -> None:
        if self._peer_cache_ttl_sec <= 0:
            return
        expires_at = self._clock() + self._peer_cache_ttl_sec
        full_key = (account, key)
        self._peer_cache[full_key] = (expires_at, entity)
        self._peer_cache.move_to_end(full_key)

        # Also index by active usernames if present on the entity to avoid extra ResolveUsername calls.
        for uname in _active_usernames(entity):
            u_key = (account, f"u:{uname.lower()}")
            self._peer_cache[u_key] = (expires_at, entity)
            self._peer_cache.move_to_end(u_key)

        while len(self._peer_cache) > self._peer_cache_max_entries:
            self._peer_cache.popitem(last=False)

    def warm_peer(self, account: str, entity: Any) -> None:
        """Pre-populate the peer cache from a synced dialog entity (by peer ID and username)."""
        if entity is None or isinstance(entity, (int, str, bool)):
            return
        norm_account = account.strip().lower()
        pid = _entity_peer_id(entity)
        if pid is not None:
            self._cache_put(norm_account, f"id:{pid}", entity)
            return
        for uname in _active_usernames(entity):
            self._cache_put(norm_account, f"u:{uname.lower()}", entity)

    def clear_peer_cache(self, account: str | None = None) -> None:
        """Clear cached resolved peers for one account or all accounts."""
        if account is None:
            self._peer_cache.clear()
            return
        prefix = account.strip().lower()
        for k in [k for k in self._peer_cache if k[0] == prefix]:
            self._peer_cache.pop(k, None)

    async def _fetch_entity(self, client: Any, account: str, target: int | str) -> Any:
        try:
            return await client.get_entity(target)
        except Exception as exc:
            raise unwrap_telethon_error(
                exc,
                account=account,
                category="resolve",
                floodgate=self._floodgate,
            ) from exc

    async def resolve_peer(
        self,
        client: Any,
        account: str,
        chat: int | str,
        *,
        alias_lookup: Callable[[str, str], int | None] | None = None,
        username_lookup: Callable[[str, str], int | None] | None = None,
    ) -> Any:
        """Resolve a numeric ID, alias, phone, or @username with caching & FloodGate protection."""
        if isinstance(chat, int) and not isinstance(chat, bool):
            cache_key = f"id:{chat}"
            cached = self._cache_get(account, cache_key)
            if cached is not None:
                return cached
            entity = await self._fetch_entity(client, account, chat)
            self._cache_put(account, cache_key, entity)
            return entity

        if not isinstance(chat, str):
            raise GramgrepError("INVALID_CHAT", f"Unsupported chat identifier type: {type(chat).__name__}")

        raw = chat.strip()
        if not raw:
            raise GramgrepError("INVALID_CHAT", "Chat identifier cannot be empty.")

        # 1. Special Saved Messages shortcuts.
        if raw.lower() in {"me", "self"}:
            cache_key = "special:me"
            cached = self._cache_get(account, cache_key)
            if cached is not None:
                return cached
            entity = await self._fetch_entity(client, account, "me")
            self._cache_put(account, cache_key, entity)
            return entity

        # 2. Stringified numeric ID (e.g. "-1001234567890", "123456").
        if _is_int_string(raw):
            cid = int(raw)
            cache_key = f"id:{cid}"
            cached = self._cache_get(account, cache_key)
            if cached is not None:
                return cached
            entity = await self._fetch_entity(client, account, cid)
            self._cache_put(account, cache_key, entity)
            return entity

        # 2b. Private channel/supergroup links: t.me/c/<channel_id>[/<msg_id>].
        private_chan_match = _TME_PRIVATE_CHANNEL_RE.match(raw)
        if private_chan_match:
            raw_channel_id = int(private_chan_match.group(1))
            cid = int(utils.get_peer_id(types.PeerChannel(raw_channel_id)))
            cache_key = f"id:{cid}"
            cached = self._cache_get(account, cache_key)
            if cached is not None:
                return cached
            entity = await self._fetch_entity(client, account, cid)
            self._cache_put(account, cache_key, entity)
            return entity

        # 3. Optional local alias lookup (only for plain names, not explicit @username/+phone/URLs).
        if (
            alias_lookup is not None
            and not raw.startswith("@")
            and not raw.startswith("+")
            and "/" not in raw
        ):
            aliased_id = alias_lookup(account, raw)
            if aliased_id is not None:
                cache_key = f"id:{aliased_id}"
                cached = self._cache_get(account, cache_key)
                if cached is not None:
                    return cached
                entity = await self._fetch_entity(client, account, aliased_id)
                self._cache_put(account, cache_key, entity)
                return entity

        # 4. Phone number (starts with '+') — heavily rate-limited by Telegram.
        if raw.startswith("+"):
            norm_phone = _PHONE_CLEAN_RE.sub("", raw)
            cache_key = f"phone:{norm_phone}"
            cached = self._cache_get(account, cache_key)
            if cached is not None:
                return cached
            if self._floodgate is not None:
                await self._floodgate.acquire(account, "resolve")
            entity = await self._fetch_entity(client, account, norm_phone)
            self._cache_put(account, cache_key, entity)
            return entity

        # 5. @username, bare username, or t.me/<username>[/<msg_id>] URL — throttled by Telegram.
        tme_match = _TME_USERNAME_RE.match(raw)
        is_username_lookup = False
        is_bare_identifier = False
        if tme_match:
            lookup_target = tme_match.group(1)
            cache_key = f"u:{lookup_target.lower()}"
            is_username_lookup = True
        elif _TME_LINK_RE.match(raw):
            lookup_target = raw
            cache_key = f"raw:{raw.lower()}"
        elif raw.startswith("@"):
            lookup_target = raw.lstrip("@")
            if not lookup_target:
                raise GramgrepError("INVALID_CHAT", _INVALID_CHAT_MESSAGE)
            cache_key = f"u:{lookup_target.lower()}"
            is_username_lookup = True
        else:
            lookup_target = raw
            cache_key = f"u:{lookup_target.lower()}"
            is_username_lookup = True
            is_bare_identifier = True

        cached = self._cache_get(account, cache_key)
        if cached is not None:
            return cached

        # Check local username->chat_id mirror lookup to avoid spending a "resolve" FloodGate slot.
        if is_username_lookup and username_lookup is not None:
            known_chat_id = username_lookup(account, lookup_target.lower())
            if known_chat_id is not None:
                id_cache_key = f"id:{known_chat_id}"
                cached_by_id = self._cache_get(account, id_cache_key)
                if cached_by_id is not None:
                    self._cache_put(account, cache_key, cached_by_id)
                    return cached_by_id
                try:
                    entity = await self._fetch_entity(client, account, known_chat_id)
                except GramgrepError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                else:
                    self._cache_put(account, id_cache_key, entity)
                    self._cache_put(account, cache_key, entity)
                    return entity

        # Check Telethon's local session entity cache first (zero network ResolveUsername RPC).
        session = getattr(client, "session", None)
        session_lookup = getattr(session, "get_input_entity", None)
        if is_username_lookup and callable(session_lookup):
            try:
                cached_input_peer = session_lookup(lookup_target)
            except Exception:
                cached_input_peer = None
            if cached_input_peer is not None:
                try:
                    entity = await self._fetch_entity(client, account, cached_input_peer)
                except GramgrepError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                else:
                    self._cache_put(account, cache_key, entity)
                    self.warm_peer(account, entity)
                    return entity

        # Reject bare non-username strings (e.g. chat titles with spaces/Cyrillic) before
        # spending a FloodGate "resolve" slot or hitting Telegram.
        if is_bare_identifier and not _USERNAME_RE.match(lookup_target):
            raise GramgrepError("INVALID_CHAT", _INVALID_CHAT_MESSAGE)

        if self._floodgate is not None:
            await self._floodgate.acquire(account, "resolve")
        entity = await self._fetch_entity(client, account, lookup_target)
        self._cache_put(account, cache_key, entity)
        self.warm_peer(account, entity)
        return entity

    def account_statuses(self) -> list[dict[str, Any]]:
        """Return health/status snapshots for all configured accounts."""
        default_label = self._config.default_account
        return [rt.to_status_dict(is_default=(rt.label == default_label)) for rt in self._runtimes.values()]

    def iter_ready_runtimes(self) -> list[AccountRuntime]:
        """Return all currently connected, authorized, error-free runtimes."""
        return [rt for rt in self._runtimes.values() if rt.ready]
