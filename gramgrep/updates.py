"""Read stable release metadata. No installer or Telegram session is needed here."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from typing import TYPE_CHECKING

import httpx
from packaging.version import Version

from gramgrep import __version__

if TYPE_CHECKING:
    from mcp.server.subscriptions import InMemorySubscriptionBus

logger = logging.getLogger(__name__)
REPOSITORY = "https://github.com/kxddry/gramgrep"
_TAGS = "https://api.github.com/repos/kxddry/gramgrep/tags?per_page=100"
_STABLE = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_MAX_BYTES = 128 * 1024
_CHECK_INTERVAL = 3600
_ERROR_INTERVAL = 300


def changelog() -> str:
    return files("gramgrep").joinpath("CHANGELOG.md").read_text(encoding="utf-8")


@dataclass(frozen=True, slots=True)
class Release:
    version: Version
    commit: str

    def __post_init__(self) -> None:
        if not _STABLE.fullmatch(self.tag) or not _COMMIT.fullmatch(self.commit):
            raise ValueError("Invalid release identifiers.")

    @property
    def tag(self) -> str:
        return f"v{self.version}"


def _latest_tag(payload: object) -> Release:
    if not isinstance(payload, list):
        raise ValueError("Expected repository tags.")
    releases = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Invalid repository tag.")
        name = item.get("name")
        if not isinstance(name, str) or not _STABLE.fullmatch(name):
            continue
        commit = item.get("commit")
        if not isinstance(commit, dict) or not isinstance(commit.get("sha"), str):
            raise ValueError("Missing tag commit.")
        releases.append(Release(Version(name[1:]), commit["sha"]))
    return max(releases, key=lambda release: release.version)


async def fetch_latest() -> Release:
    # Never use a URL or command from a response. Avoid proxy configuration,
    # credentials and unbounded compressed responses in the server process.
    async with (
        asyncio.timeout(5),
        httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=4,
            headers={
                "User-Agent": "gramgrep",
                "Accept": "application/vnd.github+json",
                "Accept-Encoding": "identity",
            },
        ) as client,
        client.stream("GET", _TAGS) as response,
    ):
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected content encoding.")
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=16384):
            if len(body) + len(chunk) > _MAX_BYTES:
                raise ValueError("Release metadata is too large.")
            body.extend(chunk)
        return _latest_tag(json.loads(body))


class UpdateChecker:
    """One bounded check per process and interval, including concurrent callers."""

    def __init__(self, mode: str = "manual", subscriptions: InMemorySubscriptionBus | None = None) -> None:
        self.mode = mode
        self._subscriptions = subscriptions
        self._lock = asyncio.Lock()
        self._next_check = 0.0
        self.checked_at: str | None = None
        self.release: Release | None = None

    def status(self) -> dict[str, str | None]:
        result = {
            "mode": self.mode,
            "current": __version__,
            "latest": None,
            "checked_at": self.checked_at,
            "status": "disabled" if self.mode == "off" else "not_checked",
        }
        if self.release is not None:
            current, latest = Version(__version__), self.release.version
            result.update(
                {
                    "latest": str(latest),
                    "status": "available"
                    if latest > current
                    else "ahead"
                    if current > latest
                    else "up_to_date",
                    "commit": self.release.commit,
                    "url": f"{REPOSITORY}/tree/{self.release.commit}",
                }
            )
            if latest > current:
                result["changelog_url"] = f"{REPOSITORY}/blob/{self.release.commit}/CHANGELOG.md"
        elif self.checked_at:
            result["status"] = "unavailable"
        return result

    async def check(self) -> None:
        if self.mode == "off":
            return
        async with self._lock:
            if time.monotonic() < self._next_check:
                return
            release = None
            try:
                release = await fetch_latest()
            except (TimeoutError, OSError, httpx.HTTPError, ValueError, RecursionError):
                pass
            finally:
                # Disconnecting while a request is in flight must not let clients
                # bypass the cooldown. Cancellation still propagates to the caller.
                self.release = release
                self.checked_at = datetime.now(UTC).isoformat(timespec="seconds")
                self._next_check = time.monotonic() + (_CHECK_INTERVAL if release else _ERROR_INTERVAL)
        if self._subscriptions is not None:
            # Keep the CLI updater from locking the server's native modules on Windows.
            from mcp.server.subscriptions import ResourceUpdated

            try:
                await self._subscriptions.publish(ResourceUpdated("telegram://health"))
            except Exception:
                logger.debug("Could not publish the updated health resource", exc_info=True)

    async def monitor(self) -> None:
        while self.mode == "daily":
            await self.check()
            if self.status()["status"] == "available":
                logger.info("gramgrep %s is available. See gramgrep update.", self.status()["latest"])
            await asyncio.sleep(86400)
