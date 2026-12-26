"""Selection contracts over real media, including short-lived content and uneven PTS."""

import io
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from gramgrep import motion
from gramgrep.models import GramgrepError
from gramgrep.motion_selection import Inspection, candidates, overview_size, uniform

video_tools = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe"
)


def clip(path: Path, vf: str = "null", *, seconds=8, rate=60, size="320x180"):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-filter_threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            f"color=c=gray:s={size}:r={rate}:d={seconds}",
            "-vf",
            vf,
            "-fps_mode",
            "vfr",
            "-c:v",
            "mpeg4",
            "-g",
            str(rate),
            "-threads",
            "1",
            str(path),
        ],
        check=True,
        timeout=15,
    )
    return path


async def inspect(path, **kw):
    video = await motion.probe(path)
    samples = await motion.extract_frames(path, video, Inspection(**kw))
    return motion.contact_sheet(samples)


def test_sampling_is_bounded_and_preserves_endpoints():
    assert overview_size(30) > overview_size(4)
    assert overview_size(3, 8) > overview_size(3)
    assert overview_size(86400, 5000) == 16
    assert uniform([0, 5, 50], 8) == [0, 5, 50]
    assert uniform([0, 10, 20, 30, 40, 50, 1000], 5) == [0, 30, 40, 50, 1000]
    for budget in (4, 9, 16):
        for n in (1, 2, 20, 200):
            times = [i**2 for i in range(n)]
            subset = uniform(times, budget)
            assert len(set(subset)) == min(budget, n)
            assert subset == sorted(subset) and set(subset) <= set(times)
            assert subset[0] == 0 and subset[-1] == times[-1]
            scores = dict.fromkeys(times, 0.0)
            scores[times[n // 2]] = 10.0
            proposed = candidates(scores, budget)
            assert times[n // 2] in proposed
            assert len(proposed) <= 3 * budget


@video_tools
@pytest.mark.parametrize("point,expected", [(None, [0, 7983]), (2.09, [2000]), (7.997, [7983]), (0, [0])])
async def test_real_vfr_tail_and_held_frame(tmp_path, point, expected):
    # Seven seconds of 5 fps, then 60 fps. Average frame duration used to cut off 100 ms.
    p = clip(tmp_path / "vfr.mp4", "select='gte(t,7)+lt(t,7)*not(mod(n,12))'")
    _, m = await inspect(p, at_sec=point)
    assert [round(f["time_sec"] * 1000) for f in m["frame_manifest"]] == expected
    if point is not None:
        assert m["selection"] == "frame" and round(m["time_sec"] * 1000) == expected[0]


@video_tools
@pytest.mark.parametrize("start,duration", [(0.7, 0.1), (2.733, 0.05), (6.1, 0.24)])
async def test_short_overlay_survives_duplicate_suppression(tmp_path, start, duration):
    p = clip(
        tmp_path / "flash.mp4",
        f"drawbox=x=80:y=50:w=120:h=50:c=red:t=fill:enable='between(t,{start},{start + duration})'",
    )
    jpeg, m = await inspect(p)
    assert m["selection"] == "adaptive"
    assert m["frames"] == 3
    frame = m["frame_manifest"][1]
    assert start - 0.001 <= frame["time_sec"] <= start + duration
    with Image.open(io.BytesIO(jpeg)) as image:
        with image.crop(tuple(frame["bbox"])) as tile:
            r, _, b = tile.getpixel((tile.width // 3, tile.height // 3))
            assert r > b + 100


@video_tools
async def test_uniform_interval_keeps_repeated_pixels_and_uses_absolute_time(tmp_path):
    p = clip(tmp_path / "screen.mp4", rate=30)
    jpeg, m = await inspect(p, start_sec=2.1, end_sec=7.1, frames=16)
    assert m["selection"] == "uniform" and m["frames"] == 16
    times = [f["time_sec"] for f in m["frame_manifest"]]
    assert times == sorted(set(times))
    assert (times[0], times[-1]) == (2.1, 7.066667)
    with Image.open(io.BytesIO(jpeg)) as image:
        assert max(image.size) <= 1664


@video_tools
async def test_manifest_points_round_trip_at_submillisecond_precision(tmp_path):
    p = clip(tmp_path / "subsecond.mp4", seconds=1, rate=30)
    (tmp_path / "frame_9.jpg").write_bytes(b"stale")
    _, sheet = await inspect(p, start_sec=0.03, end_sec=0.12, frames=3)
    assert [f["time_sec"] for f in sheet["frame_manifest"]] == [0.033333, 0.066667, 0.1]
    for frame in sheet["frame_manifest"]:
        _, still = await inspect(p, at_sec=frame["time_sec"])
        assert still["time_sec"] == frame["time_sec"]
        assert still["timecode"] == frame["timecode"]
    assert (tmp_path / "frame_9.jpg").read_bytes() == b"stale"


@video_tools
@pytest.mark.parametrize(
    "size,expected", [("1920x1080", (1920, 1080)), ("1080x1920", (1080, 1920)), ("3200x1800", (2560, 1440))]
)
async def test_high_resolution_still_does_not_add_a_footer(tmp_path, size, expected):
    p = clip(tmp_path / "detail.mp4", size=size, seconds=1, rate=4)
    jpeg, m = await inspect(p, at_sec=0.62)
    assert m["time_sec"] == 0.5
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.size == expected
    assert m["frame_manifest"][0]["bbox"] == [0, 0, *expected]


@pytest.mark.parametrize(
    "fields",
    [
        {"at_sec": -1},
        {"end_sec": float("inf")},
        {"start_sec": float("nan")},
        {"frames": True},
        {"frames": 1},
        {"frames": 17},
        {"frames": 1.25},
        {"at_sec": False},
        {"at_sec": 0, "start_sec": 0},
        {"at_sec": 1, "frames": 3},
        {"start_sec": 2, "end_sec": 2},
        {"start_sec": 4, "end_sec": 3},
        {"end_sec": 0},
        {"at_sec": 10},
        {"start_sec": 12},
        {"end_sec": 10.2},
    ],
)
def test_bad_intervals(fields):
    with pytest.raises(GramgrepError) as err:
        Inspection(**fields).bounds(10.0)
    assert err.value.code == "INVALID_ARGUMENT"
