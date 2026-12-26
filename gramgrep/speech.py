"""Validation, sanitization, and bounded normalization for speech transcript segments."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from gramgrep.security import sanitize_text

# Resource bounds to protect CPU, memory, and SQLite storage from malformed or oversized STT payloads.
MAX_RAW_SEGMENTS = 5_000
MAX_SEGMENTS = 2_000
MAX_RAW_SEGMENT_TEXT_CHARS = 8_000
MAX_SEGMENT_TEXT_CHARS = 2_000
MAX_SEGMENTS_BYTES = 256 * 1024
MAX_STORED_SEGMENTS_JSON_CHARS = 512 * 1024
MAX_TIMESTAMP_SECONDS = 86_400.0


def _parse_raw_seconds(value: object) -> float | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value <= MAX_TIMESTAMP_SECONDS
    ):
        return None
    return float(value)


def normalize_segments(raw: object, *, offset: float = 0.0) -> list[dict[str, Any]]:
    """Normalize provider speech segments into a bounded, sorted list of {start, end, text} dicts.

    Invalid entries (non-mappings, missing/non-numeric/bool/NaN/Inf/negative/oversized timestamps,
    inverted end < start, missing/non-string/empty/overlong text) are dropped without fabricating
    timestamps. Output is stably sorted by (start, end) and capped by count and UTF-8 JSON byte size.
    """
    if not isinstance(raw, (list, tuple)) or _parse_raw_seconds(offset) is None:
        return []

    valid: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if index >= MAX_RAW_SEGMENTS:
            break
        if not isinstance(item, Mapping):
            continue

        start_raw = _parse_raw_seconds(item.get("start"))
        end_raw = _parse_raw_seconds(item.get("end"))
        if (
            start_raw is None
            or end_raw is None
            or end_raw < start_raw
            or end_raw + offset > MAX_TIMESTAMP_SECONDS
        ):
            continue

        raw_text = item.get("text")
        if not isinstance(raw_text, str) or len(raw_text) > MAX_RAW_SEGMENT_TEXT_CHARS:
            continue
        clean_text = sanitize_text(raw_text).strip()
        if not clean_text or len(clean_text) > MAX_SEGMENT_TEXT_CHARS:
            continue

        valid.append(
            {
                "start": round(start_raw + offset, 3) or 0.0,
                "end": round(end_raw + offset, 3) or 0.0,
                "text": clean_text,
            }
        )

    valid.sort(key=lambda seg: (seg["start"], seg["end"]))

    bounded: list[dict[str, Any]] = []
    used_bytes = 2  # "[]"
    for seg in valid:
        if len(bounded) >= MAX_SEGMENTS:
            break
        try:
            encoded_len = len(json.dumps(seg, ensure_ascii=False, separators=(",", ":")).encode())
        except UnicodeEncodeError:
            continue
        extra_bytes = encoded_len + (1 if bounded else 0)
        if used_bytes + extra_bytes > MAX_SEGMENTS_BYTES:
            break
        bounded.append(seg)
        used_bytes += extra_bytes

    return bounded


def serialize_segments(raw: object) -> str | None:
    """Normalize segments and encode as compact JSON, or None when no valid segments remain."""
    segments = normalize_segments(raw)
    if not segments:
        return None
    return json.dumps(segments, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def parse_segments_json(raw: object) -> list[dict[str, Any]]:
    """Decode and validate stored segments_json, returning [] on empty or malformed data."""
    if not isinstance(raw, str) or len(raw) > MAX_STORED_SEGMENTS_JSON_CHARS:
        return []
    stripped = raw.strip()
    if not stripped:
        return []
    try:
        decoded = json.loads(stripped)
    except (ValueError, RecursionError):
        return []
    return normalize_segments(decoded)
