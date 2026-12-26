"""Small, process-local cache of derived JPEGs. Callers authorize the live target first."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from weakref import WeakValueDictionary

from cachetools import TTLCache

from gramgrep.motion import Video
from gramgrep.motion_selection import Inspection

type MediaKey = tuple[str, int, int, str]
type CacheKey = tuple[MediaKey, Inspection]


@dataclass(frozen=True, slots=True)
class Preview:
    video: Video
    jpeg: bytes
    manifest: dict[str, Any]


def _weight(item: Preview) -> int:
    # Charge a minimum per item to bound the number of manifests and keys as well.
    return max(128 * 1024, len(item.jpeg))


class VideoCache:
    def __init__(self) -> None:
        self._items: TTLCache[CacheKey, Preview] = TTLCache(
            maxsize=8 * 1024 * 1024, ttl=300, getsizeof=_weight
        )
        self._locks: WeakValueDictionary[MediaKey, asyncio.Lock] = WeakValueDictionary()
        self._hits = 0

    def lock(self, media: MediaKey | None) -> asyncio.Lock:
        if media is None:
            return asyncio.Lock()
        return self._locks.setdefault(media, asyncio.Lock())

    def get(self, media: MediaKey | None, request: Inspection) -> Preview | None:
        result = self._items.get((media, request)) if media else None
        if result is not None:
            self._hits += 1
        return result

    def put(self, media: MediaKey | None, request: Inspection, preview: Preview) -> None:
        if media is not None and _weight(preview) <= self._items.maxsize:
            self._items[media, request] = preview

    def status(self) -> dict[str, int]:
        return {
            "entries": len(self._items),
            "jpeg_bytes": sum(len(item.jpeg) for item in self._items.values()),
            "max_bytes": int(self._items.maxsize),
            "ttl_sec": int(self._items.ttl),
            "hits": self._hits,
        }
