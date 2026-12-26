"""Decode small Telegram videos into timestamped contact sheets and mono speech tracks."""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from PIL import Image, ImageDraw, ImageFont

from gramgrep.models import GramgrepError
from gramgrep.motion_selection import (
    SCENE_CUT,
    SECOND,
    Inspection,
    Samples,
    candidates,
    overview_size,
    uniform,
)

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


# High-resolution stills stay within 2560 pixels and never enlarge the source.
_DETAIL = (
    "scale=w='max(2,trunc(min(min(iw*sar,2560),2560*dar)/2)*2)':"
    "h='max(2,trunc(min(min(ih,2560),2560/dar)/2)*2)',setsar=1"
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
    audio_offset: float = 0.0


async def run_process(binary: str, *args: str, source: BinaryIO | None = None) -> bytes:
    """Run a bounded decoder with an optional, explicitly authorized file descriptor."""
    env = {"PATH": os.defpath, "LC_ALL": "C", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    if os.name == "nt":
        for key in ("SystemRoot", "SystemDrive"):
            if key in os.environ:
                env[key] = os.environ[key]
    proc = await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdin=source if source is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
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
        raise GramgrepError("VIDEO_DECODE_FAILED", "Unsupported or corrupt video stream.")
    return stdout


async def voice_waveform(source: BinaryIO) -> tuple[int, bytes | None] | None:
    """Read only the open upload descriptor. Return duration and up to 100 five-bit samples."""
    probe_bin, decode_bin = shutil.which("ffprobe"), shutil.which("ffmpeg")
    if not probe_bin or not decode_bin:
        return None
    inputs = (
        "-v",
        "error",
        "-max_alloc",
        "33554432",
        "-max_streams",
        "1",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        "ogg",
        "-threads",
        "1",
        "-i",
        "fd:",
    )
    duration = 0
    try:
        raw = await run_process(
            probe_bin,
            *inputs,
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            source=source,
        )
        seconds = float(raw)
        if not 0 < seconds <= 3600:
            return None
        duration = max(1, round(seconds))
        source.seek(0)
        # Aggregate RMS levels in FFmpeg to avoid materializing PCM samples in Python.
        af = (
            f"aformat=channel_layouts=mono:sample_rates=8000,asetnsamples=n={math.ceil(seconds * 80)}:p=0,"
            "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
            "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
        )
        data = await run_process(
            decode_bin,
            "-nostdin",
            "-filter_threads",
            "1",
            *inputs,
            "-map",
            "0:a:0",
            "-af",
            af,
            "-frames:a",
            "100",
            "-f",
            "null",
            "-",
            source=source,
        )
        levels = [float(v) for v in re.findall(rb"lavfi\.astats\.Overall\.RMS_level=([^\n]+)", data)[:100]]
        if levels:
            peak = max(levels)
            return duration, bytes(
                round(31 * 10 ** ((db - peak) / 20)) if math.isfinite(db) else 0 for db in levels
            )
    except (OSError, ValueError, GramgrepError):
        # Older FFmpeg builds without fd: can still send through Telethon.
        pass
    finally:
        source.seek(0)
    return (duration, None) if duration else None


def _positive_number(value: Any) -> float:
    try:
        n = float(value)
        return n if 0 < n and math.isfinite(n) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _stream_offset(stream: dict[str, Any], container: dict[str, Any]) -> float:
    """Measure from the container origin, matching FFmpeg's -copyts -start_at_zero."""
    try:
        offset = float(stream["start_time"]) - float(container.get("start_time", 0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0
    return offset if 0 < offset <= 86400 else 0.0


async def probe(path: Path) -> Video:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise GramgrepError("VIDEO_UNAVAILABLE", "Video inspection requires ffmpeg and ffprobe.")
    raw = await run_process(
        ffprobe,
        "-v",
        "error",
        *_INPUT,
        "-show_entries",
        "stream=codec_type,width,height,start_time,duration,avg_frame_rate,nb_frames:format=start_time,duration",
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
    container = data.get("format", {})
    total = _positive_number(container.get("duration"))
    duration = _positive_number(v.get("duration"))
    frames = int(_positive_number(v.get("nb_frames"))) or None
    try:
        fps = _positive_number(Fraction(v.get("avg_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 0
    if not duration and not total and fps and frames:
        duration = frames / fps
    duration = duration + _stream_offset(v, container) if duration else total
    if not width or not height or width * height > _MAX_PIXELS or not 0 < duration <= 86400:
        raise GramgrepError("VIDEO_UNSUPPORTED", "Missing duration or unsupported video dimensions.")
    return Video(
        duration,
        width,
        height,
        fps,
        frames,
        bool(a),
        _positive_number(a.get("duration")) or total or duration,
        _stream_offset(a, container),
    )


_MAX_SCAN = 4096
_MAX_SCAN_SECONDS = 60


# The frame may have started before the requested position. Decode from the
# preceding keyframe and retain presentation timestamps through the position.
def _input(path: Path, seek_us: int, *, previous: bool = False) -> tuple[str, ...]:
    seek = ("-ss", f"{seek_us / SECOND:.6f}") if seek_us > 0 else ()
    return (
        *_FFMPEG,
        "-copyts",
        "-start_at_zero",
        *(("-noaccurate_seek",) if previous and seek else ()),
        *seek,
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
    )


async def _scan(ffmpeg: str, path: Path, start: int, end: int, *, tail: bool = False) -> dict[int, float]:
    """Collect actual frame times and scene scores. No raw pixel stream crosses into Python."""
    seek = max(start, end - SECOND) if tail else start
    # scdet also prints a zero score for the first frame and unchanged frames.
    # Limit the decoder's output before reading the bounded metadata pipe.
    vf = (
        f"settb=AVTB,trim=start_pts={start}:end_pts={end},"
        "scale=96:54:flags=area,format=yuv420p,scdet,"
        "metadata=mode=print:key=lavfi.scd.score:file=-"
    )
    data = await run_process(
        ffmpeg,
        *_input(path, seek, previous=tail),
        "-vf",
        vf,
        "-frames:v",
        str(_MAX_SCAN + 1),
        "-fps_mode",
        "passthrough",
        "-f",
        "null",
        "-",
    )
    pairs = re.findall(rb"pts:\s*(-?\d+)[^\n]*\nlavfi.scd.score=([0-9.]+)", data)
    if len(pairs) > _MAX_SCAN:
        raise GramgrepError("VIDEO_SCAN_LIMIT", "Too many frames in the selected video interval.")
    return {int(t): float(score) for t, score in pairs if start <= int(t) < end}


async def _render(
    ffmpeg: str,
    path: Path,
    start: int,
    end: int,
    *,
    timestamps: list[int] | None = None,
    detail: bool = False,
) -> dict[int, Path]:
    """Keep the original presentation clock, independent of encoder rounding or file names."""
    select = ""
    if timestamps:
        select = "select='" + "+".join(f"eq(pts,{t})" for t in timestamps) + "',"
    scale = _DETAIL if detail else _SCALE
    count = len(timestamps) if timestamps else 1
    vf = (
        f"settb=AVTB,trim=start_pts={start}:end_pts={end},{select}trim=end_frame={count},{scale},"
        "metadata=mode=add:key=tg.pts:value=1,metadata=mode=print:key=tg.pts:file=-"
    )
    # Each invocation writes a fresh sequence under the caller's private temporary directory.
    output = Path(tempfile.mkdtemp(prefix="frames-", dir=path.parent))
    data = await run_process(
        ffmpeg,
        *_input(path, start),
        "-vf",
        vf,
        "-frames:v",
        str(count),
        "-q:v",
        "2" if detail else "3",
        "-threads",
        "1",
        "-fps_mode",
        "passthrough",
        str(output / "%d.jpg"),
    )
    times = [int(t) for t in re.findall(rb"pts:\s*(-?\d+)[^\n]*\ntg\.pts=1", data)]
    frames = {t: output / f"{i}.jpg" for i, t in enumerate(times, 1)}
    if (timestamps and times != timestamps) or any(not p.is_file() for p in frames.values()):
        raise GramgrepError("VIDEO_FRAME_UNAVAILABLE", "Could not render the requested video frame.")
    return frames


async def _last_timestamp(ffmpeg: str, path: Path, start: int, end: int) -> int:
    scores = await _scan(ffmpeg, path, start, end, tail=True)
    if not scores:
        raise GramgrepError("VIDEO_FRAME_UNAVAILABLE", "No video frame is available at that position.")
    return max(scores)


async def extract_frames(path: Path, video: Video, request: Inspection | None = None) -> Samples:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise GramgrepError("VIDEO_UNAVAILABLE", "ffmpeg is not installed.")
    request = request or Inspection()
    start, end = request.bounds(video.duration)
    seconds = (end - start) / SECOND
    scores: dict[int, float] = {}
    async with asyncio.timeout(23):
        if request.at_sec is not None:
            timestamp = await _last_timestamp(ffmpeg, path, start, end)
            frames = await _render(
                ffmpeg, path, max(0, timestamp - SECOND), end, timestamps=[timestamp], detail=True
            )
            mode, budget = "frame", 1
        else:
            if seconds <= _MAX_SCAN_SECONDS:
                try:
                    async with asyncio.timeout(8):
                        scores = await _scan(ffmpeg, path, start, end)
                except GramgrepError as e:
                    if e.code != "VIDEO_SCAN_LIMIT":
                        raise
                except TimeoutError:
                    pass  # Keep a time budget for bounded seeks on expensive streams.
            cuts = sum(s >= SCENE_CUT for s in scores.values())
            budget = request.frames or overview_size(seconds, cuts)
            if scores:
                mode = "uniform" if request.frames else "adaptive"
                wanted = uniform(sorted(scores), budget) if request.frames else candidates(scores, budget)
                frames = await _render(ffmpeg, path, start, end, timestamps=wanted)
            else:
                # Long streams: seek to a bounded set of candidates instead of decoding
                # every frame. Still use a real final timestamp, even with variable FPS.
                mode = "uniform" if request.frames else "sparse"
                last = await _last_timestamp(ffmpeg, path, start, end)
                count = budget if request.frames else 2 * budget
                frames = {}
                for i in range(count - 1):
                    if last <= start:
                        break
                    frames.update(await _render(ffmpeg, path, start + (last - start) * i // (count - 1), end))
                frames.update(await _render(ffmpeg, path, max(start, last - SECOND), end, timestamps=[last]))
    if not frames:
        raise GramgrepError("VIDEO_FRAME_UNAVAILABLE", "No decodable frames in the requested interval.")
    return Samples(
        sorted(frames.items()), mode, budget, {t: score for t, score in scores.items() if score > 0}
    )


async def extract_audio(path: Path, video: Video) -> Path:
    if not video.has_audio:
        raise GramgrepError("NO_AUDIO", "This video has no audio stream.")
    if video.audio_duration > 3600:
        raise GramgrepError("AUDIO_TOO_LONG", "The audio track exceeds one hour.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise GramgrepError("VIDEO_UNAVAILABLE", "ffmpeg is not installed.")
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
        raise GramgrepError("NO_AUDIO", "The audio stream is empty.")
    if target.stat().st_size > 21_605_000:
        raise GramgrepError("AUDIO_TOO_LONG", "The audio track exceeds one hour.")
    return target


def _timecode(us: int) -> str:
    ms = round(us / 1000)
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


def contact_sheet(samples: Samples) -> tuple[bytes, dict[str, Any]]:
    frames = samples.choose()
    with Image.open(frames[0][1]) as first:
        if samples.mode == "frame":
            us, path = frames[0]
            item = dict(
                index=1, row=1, col=1, time_sec=us / SECOND, timecode=_timecode(us), bbox=[0, 0, *first.size]
            )
            return path.read_bytes(), {
                "selection": "frame",
                "width": first.width,
                "height": first.height,
                "frames": 1,
                "time_sec": us / SECOND,
                "timecode": _timecode(us),
                "frame_manifest": [item],
            }
        cols, rows, w, h = _layout(len(frames), *first.size)
    size = cols * (w + _GAP) + _GAP, rows * (h + _FOOT + _GAP) + _GAP
    manifest = []
    with Image.new("RGB", size, (12, 15, 20)) as canvas:
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default(size=17)
        for i, (us, path) in enumerate(frames):
            row, col = divmod(i, cols)
            x, y = _GAP + col * (w + _GAP), _GAP + row * (h + _FOOT + _GAP)
            with Image.open(path) as frame:
                frame.thumbnail((w, h), Image.Resampling.LANCZOS)
                left, top = x + (w - frame.width) // 2, y + (h - frame.height) // 2
                canvas.paste(frame, (left, top))
                bbox = [left, top, left + frame.width, top + frame.height]
            timestamp = _timecode(us)
            draw.rectangle((x, y + h, x + w - 1, y + h + _FOOT - 1), fill=(34, 40, 49))
            draw.text(
                (x + 9, y + h + _FOOT // 2), f"{i + 1:02d}", anchor="lm", font=font, fill=(113, 215, 221)
            )
            draw.text(
                (x + w - 9, y + h + _FOOT // 2), timestamp, anchor="rm", font=font, fill=(242, 246, 250)
            )
            manifest.append(
                dict(
                    index=i + 1, row=row + 1, col=col + 1, time_sec=us / SECOND, timecode=timestamp, bbox=bbox
                )
            )
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=89, subsampling=0)
    return out.getvalue(), {
        "selection": samples.mode,
        "width": size[0],
        "height": size[1],
        "frames": len(frames),
        "frame_manifest": manifest,
        "grid": {"cols": cols, "rows": rows, "tile_width": w, "tile_height": h},
    }
