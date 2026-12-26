"""Bounded video requests and selection of representative presentation timestamps."""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from gramgrep.models import GramgrepError

MAX_FRAMES = 16
SECOND = 1_000_000
# Scores are percentages of maximum pixel change from FFmpeg's scdet filter.
SCENE_CUT = 8.0


@dataclass(frozen=True, slots=True)
class Inspection:
    start_sec: float | None = None
    end_sec: float | None = None
    frames: int | None = None
    at_sec: float | None = None

    def __post_init__(self) -> None:
        for t in (self.start_sec, self.end_sec, self.at_sec):
            if t is not None and (type(t) not in (int, float) or not 0 <= t <= 86400):
                raise GramgrepError("INVALID_ARGUMENT", "Video times must be finite seconds from 0 to 86400.")
        if self.at_sec is not None and any(
            x is not None for x in (self.start_sec, self.end_sec, self.frames)
        ):
            raise GramgrepError("INVALID_ARGUMENT", "Use at_sec on its own for a single video frame.")
        if self.frames is not None and (type(self.frames) is not int or not 2 <= self.frames <= MAX_FRAMES):
            raise GramgrepError("INVALID_ARGUMENT", f"frames must be an integer from 2 to {MAX_FRAMES}.")
        if self.end_sec is not None and self.end_sec <= (self.start_sec or 0):
            raise GramgrepError("INVALID_ARGUMENT", "end_sec must be greater than start_sec.")

    @property
    def targeted(self) -> bool:
        return self != Inspection()

    def bounds(self, duration: float) -> tuple[int, int]:
        """Half-open window in integer microseconds. A point includes its own presentation time."""
        if self.at_sec is not None:
            if self.at_sec >= duration:
                raise GramgrepError("INVALID_ARGUMENT", "at_sec must be before the end of the video.")
            return 0, round(self.at_sec * SECOND) + 1
        start = round((self.start_sec or 0) * SECOND)
        end = round((self.end_sec if self.end_sec is not None else duration) * SECOND)
        if start >= end or end > round(duration * SECOND):
            raise GramgrepError("INVALID_ARGUMENT", "The requested interval must be inside the video.")
        return start, end


def overview_size(seconds: float, cuts: int = 0) -> int:
    """Let coverage grow sublinearly, keeping space for distinct scene starts."""
    return min(MAX_FRAMES, max(4, 1 + math.ceil(2 * math.sqrt(seconds)), cuts + 2))


def uniform(times: list[int], count: int) -> list[int]:
    """Nearest distinct timestamps including both endpoints, even for unevenly spaced frames."""
    if len(times) <= count:
        return times
    result = [times[0]]
    left = 1
    for i in range(1, count - 1):
        wanted = times[0] + (times[-1] - times[0]) * i / (count - 1)
        # Keep a frame in reserve for each outstanding sample.
        right = len(times) - count + i
        j = bisect_left(times, wanted, left, right)
        if j > left and wanted - times[j - 1] <= times[j] - wanted:
            j -= 1
        result.append(times[j])
        left = j + 1
    return [*result, times[-1]]


def candidates(scores: dict[int, float], budget: int) -> list[int]:
    """Use at most three candidates per tile, including brief cuts between time samples."""
    selected = set(uniform(sorted(scores), 2 * budget))
    changes = sorted((t for t, score in scores.items() if score > 0), key=scores.__getitem__, reverse=True)
    selected.update(changes[:budget])
    return sorted(selected)


def _distance(a: Image.Image, b: Image.Image) -> float:
    # Preserve small UI changes even when most of the picture is unchanged.
    with ImageChops.difference(a, b) as diff:
        stats = ImageStat.Stat(diff)
        peak = max(high for _, high in stats.extrema)
        mean = max(stats.mean)
        return max(mean / 3, peak / 32)


@dataclass(frozen=True, slots=True)
class Samples:
    files: list[tuple[int, Path]]
    mode: str
    budget: int
    scores: dict[int, float]

    def choose(self) -> list[tuple[int, Path]]:
        if self.mode in {"uniform", "frame"} or len(self.files) <= 2:
            return self.files
        # Compare small RGB proxies instead of keeping full decoded tiles in RAM.
        proxies = {}
        try:
            for us, path in self.files:
                with Image.open(path) as src:
                    src.draft("RGB", (64, 48))
                    proxies[us] = src.resize((48, 32), Image.Resampling.BILINEAR)
            return self._rank(proxies)
        finally:
            for image in proxies.values():
                image.close()

    def _rank(self, proxies: dict[int, Image.Image]) -> list[tuple[int, Path]]:
        times = list(proxies)
        first, last = times[0], times[-1]
        step = (last - first) / (self.budget - 1)
        selected = {first, last}
        remaining = set(times[1:-1])
        # A strong scene change earns one sampling interval. Large uncovered gaps
        # still win, so a burst of cuts cannot consume the entire overview.
        bonus = {}
        for prev, t in zip(times, times[1:], strict=False):
            strength = self.scores.get(t, 0) / SCENE_CUT
            if self.mode == "sparse":
                strength = _distance(proxies[prev], proxies[t]) / 8
            bonus[t] = step * min(strength, 1)
        checked = [first, last]
        while remaining and len(selected) < self.budget:
            remaining = {
                t for t in remaining if all(_distance(proxies[t], proxies[other]) >= 1 for other in checked)
            }
            if not remaining:
                break

            def priority(t: int) -> tuple[float, int]:
                return (min(abs(t - s) for s in selected) + bonus[t], -t)

            winner = max(remaining, key=priority)
            selected.add(winner)
            remaining.remove(winner)
            checked = [winner]
        return [item for item in self.files if item[0] in selected]
