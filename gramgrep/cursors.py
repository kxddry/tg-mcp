"""Small process-local pagination cache. Telegram access hashes never leave the server."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections import OrderedDict
from typing import Any

from gramgrep.models import GramgrepError


class Cursors:
    def __init__(self) -> None:
        self._states: OrderedDict[str, tuple[float, bytes, Any]] = OrderedDict()

    @staticmethod
    def _key(scope: tuple[Any, ...]) -> bytes:
        return hashlib.sha256(repr(scope).encode()).digest()

    def save(self, scope: tuple[Any, ...], state: Any) -> str:
        token = secrets.token_urlsafe(18)
        self._states[token] = (time.monotonic() + 900, self._key(scope), state)
        if len(self._states) > 512:
            self._states.popitem(last=False)
        return token

    def load(self, scope: tuple[Any, ...], token: str) -> Any:
        entry = self._states.get(token)
        if entry is None or entry[0] < time.monotonic() or entry[1] != self._key(scope):
            raise GramgrepError(
                "INVALID_CURSOR", "Cursor expired or query parameters changed. Restart without cursor."
            )
        return entry[2]
