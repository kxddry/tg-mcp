"""Security guardrails: chat/topic allowlists, path sandboxing, text sanitization."""

from __future__ import annotations

import hmac
import os
import re
import stat
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO

from gramgrep.config import SecurityConfig
from gramgrep.lifecycle import RUNTIME_DIR
from gramgrep.models import GramgrepError

if os.name == "nt":
    from gramgrep import windows_files

# Strip invisible bidi/control characters except standard whitespace (\n, \r, \t).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def sanitize_text(value: str | None) -> str:
    if not value:
        return ""
    return _CONTROL_RE.sub("", value)


def sanitize_name(value: str | None) -> str:
    if not value:
        return ""
    cleaned = sanitize_text(value).replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:200]


class ChatAccessPolicy:
    """Enforces TELEGRAM_ALLOWED_CHAT_IDS (including chat_id:topic_id rules)."""

    def __init__(self, rules: Iterable[str]) -> None:
        self._enabled = False
        self._allowed_ids: set[int] = set()
        self._allowed_usernames: set[str] = set()
        self._topic_limits: dict[int, set[int]] = {}
        self._username_topic_limits: dict[str, set[int]] = {}

        for raw in rules:
            entry = raw.strip()
            if not entry:
                continue
            self._enabled = True
            if ":" in entry:
                chat_part, topic_part = entry.split(":", 1)
            else:
                chat_part, topic_part = entry, None
            chat_part = chat_part.strip()
            if not chat_part.lstrip("@"):
                raise ValueError("TELEGRAM_ALLOWED_CHAT_IDS requires a chat ID or username.")
            topic_id = None
            if topic_part is not None:
                # A mistyped or empty suffix must never widen a grant to the entire peer.
                suffix = topic_part.strip()
                if not re.fullmatch(r"[1-9][0-9]{0,9}", suffix) or int(suffix) > 2**31 - 1:
                    raise ValueError("TELEGRAM_ALLOWED_CHAT_IDS requires a positive 32-bit topic ID.")
                topic_id = int(suffix)

            if chat_part.lstrip("-").isdigit():
                cid = int(chat_part)
                if topic_id is not None:
                    self._topic_limits.setdefault(cid, set()).add(topic_id)
                else:
                    self._allowed_ids.add(cid)
            else:
                uname = chat_part.lstrip("@").lower()
                if topic_id is not None:
                    self._username_topic_limits.setdefault(uname, set()).add(topic_id)
                else:
                    self._allowed_usernames.add(uname)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def has_username_rules(self) -> bool:
        return bool(self._allowed_usernames or self._username_topic_limits)

    def allowed_topics_for(self, chat_id: int | None = None, username: str | None = None) -> set[int] | None:
        """Return restricted topic IDs if the chat is topic-scoped, else None (whole chat allowed)."""
        if not self._enabled:
            return None
        if chat_id is not None and chat_id in self._allowed_ids:
            return None
        if username and username.lstrip("@").lower() in self._allowed_usernames:
            return None
        topics: set[int] = set()
        if chat_id is not None and chat_id in self._topic_limits:
            topics.update(self._topic_limits[chat_id])
        if username:
            uname = username.lstrip("@").lower()
            if uname in self._username_topic_limits:
                topics.update(self._username_topic_limits[uname])
        return topics if topics else None

    def is_chat_allowed(self, chat_id: int | None = None, username: str | None = None) -> bool:
        if not self._enabled:
            return True
        if chat_id is not None and (chat_id in self._allowed_ids or chat_id in self._topic_limits):
            return True
        if username:
            uname = username.lstrip("@").lower()
            if uname in self._allowed_usernames or uname in self._username_topic_limits:
                return True
        return False

    def check_access(
        self,
        *,
        chat_id: int | None = None,
        username: str | None = None,
        topic_id: int | None = None,
    ) -> None:
        if not self._enabled:
            return
        if not self.is_chat_allowed(chat_id=chat_id, username=username):
            raise GramgrepError(
                "CHAT_ACCESS_DENIED",
                f"Chat {chat_id or username} is not in TELEGRAM_ALLOWED_CHAT_IDS.",
            )
        scoped = self.allowed_topics_for(chat_id=chat_id, username=username)
        if scoped is not None:
            if topic_id is None or topic_id not in scoped:
                raise GramgrepError(
                    "TOPIC_ACCESS_DENIED",
                    f"Chat {chat_id or username} is restricted to topics {sorted(scoped)}.",
                    detail={"allowed_topics": sorted(scoped)},
                )


class PathSandbox:
    """Prevents directory traversal and symlink escapes outside TELEGRAM_ALLOWED_ROOTS."""

    def __init__(
        self, roots: Iterable[Path], download_subdir: str = "", *, protected: Iterable[Path] = ()
    ) -> None:
        self._runtime = (Path(sys.prefix) / RUNTIME_DIR).resolve()
        self._protected = frozenset(p.resolve() for p in protected)
        self._roots: tuple[Path, ...] = tuple(Path(r).expanduser().resolve() for r in roots)
        self._download_subdir = download_subdir.strip().strip("/")

    @property
    def roots(self) -> tuple[Path, ...]:
        return self._roots

    def _is_within_roots(self, path: Path) -> bool:
        return any(path == r or path.is_relative_to(r) for r in self._roots)

    def check_transfer(self, resolved: Path, info: os.stat_result | None = None) -> None:
        """Block server state even when a transfer root also contains private files."""
        if resolved.is_relative_to(self._runtime) or resolved in self._protected:
            raise GramgrepError("PROTECTED_FILE", "Server state cannot be transferred.")
        if info is not None and info.st_nlink > 1:
            for path in (*self._protected, *self._runtime.glob("*.json")):
                try:
                    if os.path.samestat(info, path.stat()):
                        raise GramgrepError("PROTECTED_FILE", "Server state cannot be transferred.")
                except FileNotFoundError:
                    continue

    def validate_read_path(self, path: str | Path) -> Path:
        if not self._roots:
            raise GramgrepError(
                "FILE_ROOTS_UNCONFIGURED",
                "File access requires TELEGRAM_ALLOWED_ROOTS to be configured.",
            )
        raw = Path(path).expanduser()
        if os.name == "nt" and not windows_files.valid_path(raw):
            raise GramgrepError("PATH_OUTSIDE_ROOTS", "Expected a local Windows file.")
        candidate = raw.resolve(strict=False)
        if not self._is_within_roots(candidate):
            raise GramgrepError(
                "PATH_OUTSIDE_ROOTS",
                f"Path '{path}' is outside TELEGRAM_ALLOWED_ROOTS.",
            )
        if not candidate.exists():
            raise GramgrepError("FILE_NOT_FOUND", f"Path '{path}' does not exist.")
        try:
            resolved = raw.resolve(strict=True)
        except FileNotFoundError as exc:
            raise GramgrepError("FILE_NOT_FOUND", f"Path '{path}' does not exist.") from exc
        if not self._is_within_roots(resolved):
            raise GramgrepError(
                "PATH_OUTSIDE_ROOTS",
                f"Path '{path}' is outside TELEGRAM_ALLOWED_ROOTS.",
            )
        if not resolved.is_file():
            raise GramgrepError("NOT_A_FILE", f"Path '{path}' is not a regular file.")
        self.check_transfer(resolved)
        return resolved

    def open_upload(self, path: str | Path) -> BinaryIO:
        """Open an already resolved regular file without following late path swaps."""
        resolved = self.validate_read_path(path)

        def opener(_name: str, flags: int) -> int:
            if os.name == "nt":
                with windows_files.pinned_directory(resolved.parent):
                    fd = windows_files.open_fd(resolved, "rb")
            else:
                fd = _open_posix_upload(resolved, flags)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise GramgrepError("NOT_A_FILE", "Upload source must be a regular file.")
                self.check_transfer(resolved, info)
                return fd
            except BaseException:
                os.close(fd)
                raise

        try:
            return open(resolved, "rb", opener=opener)
        except OSError as exc:
            raise GramgrepError("UPLOAD_SOURCE_UNAVAILABLE", "Could not safely open upload source.") from exc

    def resolve_download_dir(self, subdir: str | None = None) -> Path:
        if not self._roots:
            raise GramgrepError(
                "FILE_ROOTS_UNCONFIGURED",
                "Downloads require TELEGRAM_ALLOWED_ROOTS to be configured.",
            )
        primary_root = self._roots[0]
        if os.name == "nt":
            for name in (self._download_subdir, subdir or ""):
                part = Path(name.strip())
                if part.anchor or not windows_files.valid_path(part):
                    raise GramgrepError("INVALID_SUBDIR", "Expected a relative Windows subdirectory.")
        if self._download_subdir:
            if ".." in Path(self._download_subdir).parts:
                raise GramgrepError(
                    "PATH_OUTSIDE_ROOTS",
                    "Download base escapes TELEGRAM_ALLOWED_ROOTS.",
                )
            base = (primary_root / self._download_subdir).resolve(strict=False)
            if not (base == primary_root or base.is_relative_to(primary_root)) or not self._is_within_roots(
                base
            ):
                raise GramgrepError(
                    "PATH_OUTSIDE_ROOTS",
                    "Download base escapes TELEGRAM_ALLOWED_ROOTS.",
                )
        else:
            base = primary_root

        if subdir:
            clean = subdir.strip().lstrip("/")
            if ".." in Path(clean).parts:
                raise GramgrepError("INVALID_SUBDIR", "Subdir must not contain '..'.")
            target = (base / clean).resolve(strict=False)
        else:
            target = base

        if not (target == base or target.is_relative_to(base)) or not self._is_within_roots(target):
            raise GramgrepError("PATH_OUTSIDE_ROOTS", "Download target escapes TELEGRAM_ALLOWED_ROOTS.")

        if os.name == "nt":
            with windows_files.pinned_directory(target, create=True):
                final = target.resolve(strict=True)
        else:
            target.mkdir(parents=True, exist_ok=True)
            final = target.resolve(strict=True)
        base_real = base.resolve(strict=True)
        if not (final == base_real or final.is_relative_to(base_real)) or not self._is_within_roots(final):
            raise GramgrepError("PATH_OUTSIDE_ROOTS", "Download target escapes TELEGRAM_ALLOWED_ROOTS.")
        return final


if os.name == "posix":

    def _open_posix_upload(resolved: Path, flags: int) -> int:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(resolved.anchor, directory_flags)
        try:
            for part in resolved.parts[1:-1]:
                child = os.open(part, directory_flags, dir_fd=directory)
                os.close(directory)
                directory = child
            return os.open(resolved.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)


def verify_bearer_token(provided: str | None, expected: str | None) -> bool:
    if expected is None:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_tool_enabled(security: SecurityConfig, tool_name: str) -> None:
    if tool_name not in security.exposed_tools:
        raise GramgrepError(
            "TOOL_DISABLED",
            f"Tool '{tool_name}' is disabled by TELEGRAM_EXPOSED_TOOLS.",
        )
