"""Decode small Telegram videos into timestamped contact sheets and mono speech tracks."""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import shutil
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from tg_mcp.models import TgMcpError

_MAX_PIXELS = 4096 * 2160
_MAX_SIDE = 1664
_GAP = 6
_FOOT = 30
# No network, playlists, concatenation scripts, devices or image sequences. The
# input is a private, server-named regular file. MOV external tracks stay disabled.
_INPUT = (
    "-max_alloc",
    "33554432",
    "-max_pixels",
    str(_MAX_PIXELS),
    "-max_streams",
    "16",
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,matroska,webm,gif,avi,mpeg,mpegts,flv",
    "-threads",
    "1",
)
_FFMPEG = ("-nostdin", "-v", "error", "-y", "-filter_threads", "1", *_INPUT)
# Fit the display aspect ratio (including non-square pixels) after autorotation.
_SCALE = (
    "scale=w='if(gte(dar,1),512,max(2,trunc(256*dar)*2))':"
    "h='if(gte(dar,1),max(2,trunc(256/dar)*2),512)',setsar=1"
)


@dataclass(frozen=True)
class Video:
    duration: float
    width: int
    height: int
    fps: float
    frame_count: int | None
    has_audio: bool
    audio_duration: float


async def run_process(binary: str, *args: str) -> bytes:
    """No shell, credentials, inherited input or unbounded diagnostic output."""
    proc = await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.defpath, "LC_ALL": "C", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"},
    )
    try:
        async with asyncio.timeout(15):
            stdout, _ = await proc.communicate()
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        raise
    if proc.returncode:
        raise TgMcpError("VIDEO_DECODE_FAILED", "Unsupported or corrupt video stream.")
    return stdout


def _positive_number(value: Any) -> float:
    try:
        n = float(value)
        return n if 0 < n and math.isfinite(n) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


async def probe(path: Path) -> Video:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise TgMcpError("VIDEO_UNAVAILABLE", "Video inspection requires ffmpeg and ffprobe.")
    raw = await run_process(
        ffprobe,
        "-v",
        "error",
        *_INPUT,
        "-show_entries",
        "stream=codec_type,width,height,duration,avg_frame_rate,nb_frames:format=duration",
        "-of",
        "json",
        "-i",
        str(path),
    )
    data = json.loads(raw)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    width, height = int(v.get("width", 0)), int(v.get("height", 0))
    total = _positive_number(data.get("format", {}).get("duration"))
    duration = _positive_number(v.get("duration")) or total
    frames = int(_positive_number(v.get("nb_frames"))) or None
    try:
        fps = _positive_number(Fraction(v.get("avg_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 0
    if not duration and fps and frames:
        duration = frames / fps
    if not width or not height or width * height > _MAX_PIXELS or not 0 < duration <= 86400:
        raise TgMcpError("VIDEO_UNSUPPORTED", "Missing duration or unsupported video dimensions.")
    return Video(
        duration,
        width,
        height,
        fps,
        frames,
        bool(a),
        _positive_number(a.get("duration")) or total or duration,
    )


def _samples(video: Video) -> tuple[int, float]:
    # First frame through the last decodable frame, including very short GIFs.
    duration = video.duration
    count = 4 if duration <= 2 else 6 if duration <= 6 else 9 if duration <= 18 else 12
    if video.frame_count is not None:
        count = min(count, video.frame_count)
    # Select the first PTS on or after each target. Leave half a frame for
    # rounding, e.g. GIF centisecond time bases at 8 fps alternate 12/13 ticks.
    frame_time = (
        duration / video.frame_count
        if video.frame_count
        else (1 / video.fps if video.fps else min(0.25, duration / 10))
    )
    tail = max(0.0, duration - 1.5 * frame_time)
    interval = tail / max(1, count - 1)
    return count, interval


async def extract_frames(path: Path, video: Video) -> list[tuple[int, Path]]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TgMcpError("VIDEO_UNAVAILABLE", "ffmpeg is not installed.")
    count, interval = _samples(video)
    out_path = path.parent / "frame_%d.jpg"

    async def render(start: float, number: int, filters: str) -> None:
        # Encode presentation time directly in milliseconds in each filename,
        # independent of GOP spacing, source orientation and variable frame rate.
        seek = ("-copyts", "-start_at_zero", "-ss", f"{start:.6f}") if start else ()
        await run_process(
            ffmpeg,
            *_FFMPEG,
            *seek,
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            str(number),
            "-vf",
            filters,
            "-q:v",
            "3",
            "-threads",
            "1",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1:1000",
            "-frame_pts",
            "1",
            str(out_path),
        )

    async with asyncio.timeout(23):
        if video.duration > 60:
            # Seek near each requested frame instead of decoding a long stream in full.
            for i in range(count):
                await render(max(0, i * interval - 0.001), 1, _SCALE)
        else:
            await render(0, count, f"select='gte(t,selected_n*{interval:.9f}-0.001)',{_SCALE}")
    frames = sorted((int(p.stem.split("_")[1]), p) for p in path.parent.glob("frame_*.jpg"))
    if not frames:
        raise TgMcpError("VIDEO_DECODE_FAILED", "The video contains no decodable frames.")
    return frames


async def extract_audio(path: Path, video: Video) -> Path:
    if not video.has_audio:
        raise TgMcpError("NO_AUDIO", "This video has no audio stream.")
    if video.audio_duration > 3600:
        raise TgMcpError("AUDIO_TOO_LONG", "The audio track exceeds one hour.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TgMcpError("VIDEO_UNAVAILABLE", "ffmpeg is not installed.")
    target = path.parent / "speech.mp3"
    await run_process(
        ffmpeg,
        *_FFMPEG,
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-threads",
        "1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "48k",
        "-t",
        "3601",
        "-fs",
        "22500000",
        str(target),
    )
    if not target.is_file() or target.stat().st_size < 256:
        raise TgMcpError("NO_AUDIO", "The audio stream is empty.")
    if target.stat().st_size > 21_605_000:
        raise TgMcpError("AUDIO_TOO_LONG", "The audio track exceeds one hour.")
    return target


def _timecode(ms: int) -> str:
    minutes, rest = divmod(ms, 60_000)
    return f"{minutes:02d}:{rest // 1000:02d}.{rest % 1000:03d}"


def _layout(n: int, width: int, height: int) -> tuple[int, int, int, int]:
    # Favor large uniform tiles, then few empty cells and a compact overall image.
    best = -1.0
    layout = (1, 1, width, height)
    for cols in range(1, min(5, n) + 1):
        rows = math.ceil(n / cols)
        scale = min(
            (_MAX_SIDE - _GAP * (cols + 1)) / (width * cols),
            (_MAX_SIDE - _GAP * (rows + 1) - rows * _FOOT) / (height * rows),
            1.0,
        )
        w, h = max(156, int(width * scale)), max(1, int(height * scale))
        ratio = cols * w / (rows * (h + _FOOT))
        score = scale**2 * n / (rows * cols) * min(ratio, 1 / ratio) ** 0.4
        if score > best:
            best = score
            layout = cols, rows, w, h
    return layout


def contact_sheet(frames: list[tuple[int, Path]]) -> tuple[bytes, dict[str, Any]]:
    with Image.open(frames[0][1]) as first:
        cols, rows, w, h = _layout(len(frames), *first.size)
    size = cols * (w + _GAP) + _GAP, rows * (h + _FOOT + _GAP) + _GAP
    manifest = []
    with Image.new("RGB", size, (12, 15, 20)) as canvas:
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default(size=17)
        for i, (ms, path) in enumerate(frames):
            row, col = divmod(i, cols)
            x, y = _GAP + col * (w + _GAP), _GAP + row * (h + _FOOT + _GAP)
            with Image.open(path) as frame:
                frame.thumbnail((w, h), Image.Resampling.LANCZOS)
                left, top = x + (w - frame.width) // 2, y + (h - frame.height) // 2
                canvas.paste(frame, (left, top))
                bbox = [left, top, left + frame.width, top + frame.height]
            timestamp = _timecode(ms)
            draw.rectangle((x, y + h, x + w - 1, y + h + _FOOT - 1), fill=(34, 40, 49))
            draw.text(
                (x + 9, y + h + _FOOT // 2), f"{i + 1:02d}", anchor="lm", font=font, fill=(113, 215, 221)
            )
            draw.text(
                (x + w - 9, y + h + _FOOT // 2), timestamp, anchor="rm", font=font, fill=(242, 246, 250)
            )
            manifest.append(
                dict(index=i + 1, row=row + 1, col=col + 1, time_sec=ms / 1000, timecode=timestamp, bbox=bbox)
            )
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=89, subsampling=0)
    return out.getvalue(), {
        "width": size[0],
        "height": size[1],
        "frames": len(frames),
        "frame_manifest": manifest,
        "grid": {"cols": cols, "rows": rows, "tile_width": w, "tile_height": h},
    }
