import base64
import io
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageChops
from telethon.tl import types as t

from gramgrep import motion
from gramgrep.models import GramgrepError
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_tools import call_json, make_env

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires ffmpeg and ffprobe"
)


def make_video(path, duration, size, *, audio):
    inputs = ["-f", "lavfi", "-i", f"testsrc2=s={size}:r=8:d={duration}"]
    if audio:
        inputs.extend(["-f", "lavfi", "-i", f"sine=frequency=800:duration={duration}"])
    options = [] if path.suffix == ".gif" else ["-c:v", "mpeg4", "-g", "8", "-c:a", "aac"]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-filter_threads",
            "1",
            *inputs,
            *options,
            "-threads",
            "1",
            str(path),
        ],
        check=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("duration", "size", "kind", "audio"),
    [
        (8, "240x136", "video", True),
        (5, "192x192", "video_note", True),
        (61, "128x224", "video", False),
        (2, "160x96", "animation", False),
    ],
)
async def test_real_motion_sheet_and_stt_boundary(tmp_path, monkeypatch, duration, size, kind, audio):
    path = tmp_path / ("clip.gif" if kind == "animation" else "clip.mp4")
    make_video(path, duration, size, audio=audio)
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    client.entities[101] = t.User(101)
    w, h = map(int, size.split("x"))
    attrs = [t.DocumentAttributeVideo(duration, w, h, round_message=kind == "video_note")]
    if kind == "animation":
        attrs = []
    client.messages_by_chat[101] = [
        _make_doc_msg(
            20,
            101,
            mime_type="image/gif" if kind == "animation" else "video/mp4",
            size=path.stat().st_size,
            extra_attrs=attrs,
        )
    ]
    client.media_bytes[20] = path.read_bytes()
    uploaded = []

    async def stt(_client, url, **kwargs):
        name, fp, mime = kwargs["files"]["file"]
        assert name == "speech.mp3" and mime == "audio/mpeg"
        streams = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type,sample_rate,channels",
                    "-of",
                    "json",
                    "-i",
                    fp.name,
                ]
            )
        )["streams"]
        assert streams == [{"codec_type": "audio", "channels": 1, "sample_rate": "16000"}]
        uploaded.append(Path(fp.name))
        return httpx.Response(200, json={"text": "sound" if len(uploaded) == 1 else " "})

    monkeypatch.setattr(httpx.AsyncClient, "post", stt)
    target = dict(chat=101, msg_id=20, action="inspect")
    result = await srv.call_tool("media", target)
    meta = json.loads(result.content[0].text)["data"]
    assert (
        meta["kind"] == kind
        and meta["has_audio"] is audio
        and meta["duration"] == pytest.approx(duration, abs=0.15)
    )
    assert len(result.content) == 2
    frames = meta["frame_manifest"]
    assert meta["selection"] == ("sparse" if duration > 60 else "adaptive")
    assert len(frames) == meta["frames"] and 4 <= len(frames) <= 16
    assert [f["index"] for f in frames] == list(range(1, 1 + len(frames)))
    assert frames[0]["time_sec"] == 0 and frames[-1]["time_sec"] >= duration - 0.3
    assert all(prev["time_sec"] < cur["time_sec"] for prev, cur in zip(frames, frames[1:], strict=False))
    with Image.open(io.BytesIO(base64.b64decode(result.content[1].data))) as sheet:
        assert sheet.size == (meta["width"], meta["height"]) and max(sheet.size) <= 1664
        for f in frames:
            left, top, right, bottom = f["bbox"]
            assert 0 <= left < right <= sheet.width and 0 <= top < bottom < sheet.height
            assert (right - left) / (bottom - top) == pytest.approx(w / h, rel=0.025)
            # The label strip has both a dark background and a bright printed timecode.
            footer = sheet.crop((right - 102, bottom, right, bottom + 30)).convert("L")
            assert footer.getextrema()[1] > 190 and footer.getextrema()[0] < 70
        assert ImageChops.difference(sheet.crop(frames[0]["bbox"]), sheet.crop(frames[-1]["bbox"])).getbbox()
    assert len([c for c in client.calls if c[0] == "download_media"]) == 1
    assert len(uploaded) == int(audio) and not any(p.exists() for p in uploaded)
    if audio:
        assert meta["transcript"] == "sound"
        assert (await call_json(srv, "media", dict(target, action="transcribe")))["data"]["cached"]
        retry = await srv.call_tool("media", dict(target, force=True))
        assert json.loads(retry.content[0].text)["data"]["transcribe_error"] == "EMPTY_TRANSCRIPT"
        assert ctx.mirror.get_transcript("main", 101, 20)["text"] == "sound"
    else:
        assert meta["transcribe_skipped"] == "no_audio"
        retry = await call_json(srv, "media", dict(target, action="transcribe"))
        assert retry["error"]["code"] == "NO_AUDIO" and not uploaded
    ctx.mirror.close()


async def test_probe_rejects_playlists_corrupt_data_and_embedded_urls(tmp_path):
    path = tmp_path / "video.bin"
    for payload in (
        b"ffconcat version 1.0\nfile 'file:///nonexistent'\n",
        b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttps://invalid.invalid/seg.ts\n",
        b"random",
    ):
        path.write_bytes(payload)
        with pytest.raises(GramgrepError, match="corrupt"):
            await motion.probe(path)
