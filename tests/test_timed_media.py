"""Opt-in STT, source validation and alignment with local video frames."""

import subprocess
from dataclasses import replace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from telethon.tl import types as t

from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_motion import make_video
from tests.test_tools import call_json, make_env
from tests.test_video_sampling import video_tools


@pytest.fixture
def stt(tmp_path, monkeypatch):
    s, ctx, c = make_env(tmp_path, transcribe_api_key="test-key")
    c.entities[101] = t.User(101)
    c.messages_by_chat[101] = [
        _make_doc_msg(
            20, 101, mime_type="audio/ogg", size=5, extra_attrs=[t.DocumentAttributeAudio(5, voice=True)]
        )
    ]
    c.media_bytes[20] = b"OggS1"
    uploads = []
    response = {
        "text": "first second",
        "segments": [
            {"start": 1.5, "end": 2.7, "speaker": "B", "text": "second"},
            {"start": 0, "end": 1.5, "speaker": "A", "text": "first"},
            {"text": "missing time"},
        ],
    }

    async def post(self, url, *, headers, data, files):
        assert url == "https://stt.example.test/v1/audio/transcriptions"
        _, stream, mime = files["file"]
        uploads.append((data, mime, stream.read()))
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    yield s, ctx, c, uploads, response
    ctx.close_decoder()
    ctx.mirror.close()


TARGET = {"action": "transcribe", "chat": 101, "msg_id": 20}
TIMED = dict(TARGET, timestamps=True)
FIRST = {"start": 0.0, "end": 1.5, "text": "first"}
SECOND = {"start": 1.5, "end": 2.7, "text": "second"}


async def test_timing_is_opt_in_and_upgrades_plain_cache_once(stt):
    s, ctx, c, uploads, response = stt
    old = response.pop("segments")
    plain = (await call_json(s, "media", TARGET))["data"]
    assert plain["transcript"] == "first second" and not plain["cached"] and "segments" not in plain
    assert uploads == [({"model": "whisper-1"}, "audio/ogg", b"OggS1")]
    response["segments"] = old
    timed = (await call_json(s, "media", TIMED))["data"]
    assert timed["segments"] == [FIRST, SECOND] and not timed["cached"]
    assert uploads[-1][0] == {
        "model": "whisper-1",
        "response_format": "verbose_json",
        "timestamp_granularities[]": "segment",
    }
    assert ctx.mirror.get_transcript("main", 101, 20)["source_id"] == "document:20"
    cached = (await call_json(s, "media", dict(TIMED, action="inspect")))["data"]
    assert cached["segments"] == timed["segments"] and cached["cached"]
    plain = (await call_json(s, "media", TARGET))["data"]
    assert plain["cached"] and "segments" not in plain
    assert len(uploads) == 2
    assert sum(name == "download_media" for name, _ in c.calls) == 2
    assert "first second" not in ctx.audit.path.read_text()


async def test_explicit_timed_model_and_unsupported_provider(stt):
    s, ctx, c, uploads, _ = stt
    cfg = replace(ctx.config.transcribe, model="gpt-transcribe")
    ctx.config = replace(ctx.config, transcribe=cfg)
    assert (await call_json(s, "media", TIMED))["error"]["code"] == "TIMESTAMPS_UNAVAILABLE"
    assert not uploads and not any(n == "download_media" for n, _ in c.calls)
    ctx.config = replace(ctx.config, transcribe=replace(cfg, timed_model="gpt-4o-transcribe-diarize"))
    timed = (await call_json(s, "media", TIMED))["data"]
    assert timed["model"] == "gpt-4o-transcribe-diarize" and timed["segments"] == [FIRST, SECOND]
    assert uploads[-1][0] == {
        "model": "gpt-4o-transcribe-diarize",
        "response_format": "diarized_json",
        "chunking_strategy": "auto",
    }
    await call_json(s, "media", dict(TARGET, force=True))
    assert uploads[-1][0] == {"model": "gpt-transcribe"}


@pytest.mark.parametrize(
    "bad,code",
    [
        ({"segments": [{"text": "x", "start": 4, "end": 2}]}, "TIMESTAMPS_UNAVAILABLE"),
        ({"segments": None}, "TIMESTAMPS_UNAVAILABLE"),
        ({"text": "   "}, "EMPTY_TRANSCRIPT"),
    ],
)
async def test_missing_timing_does_not_retry_or_replace_cached_speech(stt, bad, code):
    s, ctx, _, uploads, response = stt
    await call_json(s, "media", TIMED)
    saved = ctx.mirror.get_transcript("main", 101, 20)
    response.update(bad)
    assert (await call_json(s, "media", dict(TIMED, force=True)))["error"]["code"] == code
    assert len(uploads) == 2
    assert ctx.mirror.get_transcript("main", 101, 20) == saved


async def test_transcript_from_replaced_or_deleted_document_is_inaccessible(stt):
    s, ctx, c, uploads, response = stt
    assert (await call_json(s, "media", TIMED))["data"]["segments"] == [FIRST, SECOND]
    c.messages_by_chat[101][0].media.document.id = 21
    response.update(text="changed", segments=[{"start": 0, "end": 1, "text": "changed"}])
    reread = (await call_json(s, "media", TIMED))["data"]
    assert not reread["cached"] and reread["transcript"] == "changed"
    assert ctx.mirror.get_transcript("main", 101, 20)["source_id"] == "document:21"
    c.messages_by_chat[101] = []
    assert (await call_json(s, "media", TIMED))["error"]["code"] == "MESSAGE_NOT_FOUND"
    assert len(uploads) == 2


async def test_timestamp_controls_apply_only_to_one_full_speech_request(stt):
    s, _, c, uploads, _ = stt
    for args in (
        dict(TIMED, action="info"),
        dict(TIMED, action="inspect", frames=3),
        dict(TIMED, action="inspect", at_sec=1),
        dict(action="transcribe", timestamps=True, targets=[dict(chat=101, msg_id=20)]),
    ):
        assert (await call_json(s, "media", args))["error"]["code"] == "INVALID_ARGUMENT"
    with pytest.raises(ToolError):
        await s.call_tool("media", dict(TIMED, timestamps="yes"))
    assert not c.calls and not uploads


@video_tools
async def test_video_uses_extracted_audio_and_local_overlap_only(stt, tmp_path):
    s, _, c, uploads, _ = stt
    path = tmp_path / "video.mp4"
    make_video(path, 3, "320x180", audio=True)
    c.media_bytes[20] = path.read_bytes()
    c.messages_by_chat[101] = [
        _make_doc_msg(
            20,
            101,
            mime_type="video/mp4",
            size=path.stat().st_size,
            extra_attrs=[t.DocumentAttributeVideo(3, 320, 180)],
        )
    ]
    target = dict(TARGET, action="inspect")
    full = (await call_json(s, "media", dict(target, timestamps=True)))["data"]
    assert full["segments"] == [FIRST, SECOND] and full["has_audio"]
    assert uploads[0][1] == "audio/mpeg" and uploads[0][2] and uploads[0][2] != c.media_bytes[20]
    for params, expected in [
        ({"at_sec": 1.5}, [SECOND]),
        ({"at_sec": 2.95}, []),
        ({"start_sec": 1, "end_sec": 1.5}, [FIRST]),
        ({"start_sec": 0.5, "end_sec": 2}, [FIRST, SECOND]),
    ]:
        data = (await call_json(s, "media", dict(target, **params)))["data"]
        assert data["transcribe_skipped"] == "visual_only" and data["segments"] == expected
        assert data["cached"] and "transcript" not in data
    assert len(uploads) == 1


@video_tools
@pytest.mark.parametrize("delay_video", [False, True])
async def test_container_offsets_align_speech_with_the_whole_video(stt, tmp_path, delay_video):
    s, _, c, uploads, response = stt
    path = tmp_path / "offset.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-filter_threads",
            "1",
            "-itsoffset",
            "1" if delay_video else "0",
            "-f",
            "lavfi",
            "-i",
            "color=c=gray:s=256x144:r=10:d=3",
            "-itsoffset",
            "0" if delay_video else "1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=900:duration=2",
            "-fps_mode",
            "passthrough",
            "-c:a",
            "aac",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(path),
        ],
        check=True,
        timeout=10,
    )
    c.media_bytes[20] = path.read_bytes()
    c.messages_by_chat[101] = [
        _make_doc_msg(
            20,
            101,
            mime_type="video/mp4",
            size=path.stat().st_size,
            extra_attrs=[t.DocumentAttributeVideo(3, 256, 144)],
        )
    ]
    response.update(text="first", segments=[FIRST])
    full = (await call_json(s, "media", dict(TIMED, action="inspect")))["data"]
    assert full["duration"] == (4 if delay_video else 3)
    assert full["frame_manifest"][-1]["time_sec"] == (3.9 if delay_video else 2.9)
    assert full["segments"][0]["start"] == pytest.approx(0 if delay_video else 1, abs=0.03)
    assert full["segments"][0]["end"] == pytest.approx(1.5 if delay_video else 2.5, abs=0.03)
    direct = (await call_json(s, "media", dict(TIMED, force=True)))["data"]
    assert direct["segments"] == full["segments"] and len(uploads) == 2


async def test_force_refreshes_external_and_keeps_native_only_for_same_document(stt):
    srv, ctx, client, uploads, response = stt
    ctx.config = replace(ctx.config, transcribe=replace(ctx.config.transcribe, priority="telegram"))
    ctx.mirror.save_transcript(
        "main", 101, 20, "telegram", "native", source_id="document:20", origin="telegram"
    )
    assert (await call_json(srv, "media", TARGET))["data"]["transcript"] == "native"
    assert not uploads
    segments = response.pop("segments")
    forced = (await call_json(srv, "media", dict(TARGET, force=True)))["data"]
    assert not forced["cached"] and forced["transcript"] == "first second"
    response["segments"] = segments
    assert (await call_json(srv, "media", TIMED))["data"]["segments"] == [FIRST, SECOND]
    assert (await call_json(srv, "media", dict(TARGET, action="inspect")))["data"]["transcript"] == "native"
    assert len(uploads) == 2

    client.messages_by_chat[101][0].media.document.id = 21
    response["text"] = "replacement"
    assert (await call_json(srv, "media", TARGET))["data"]["transcript"] == "replacement"
    assert ctx.mirror.get_transcript("main", 101, 20, prefer_telegram=True)["text"] == "replacement"
    assert len(uploads) == 3
