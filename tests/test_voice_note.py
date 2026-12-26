from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from telethon import utils
from telethon.tl import types as t

from gramgrep import motion
from tests.test_tools import call_json, make_env


async def test_send_voice_note_passes_flag_and_rejects_invalid_combos(tmp_path):
    srv, ctx, cli = make_env(tmp_path)
    try:
        cid = 1001
        cli.entities[cid] = t.User(cid, first_name="Test", access_hash=1)
        recorded: list[dict] = []

        async def fake_send_file(entity, file, **kwargs):
            recorded.append({"entity": entity, "file": file, "kwargs": kwargs})
            return NS(id=777, date=datetime.now(UTC))

        cli.send_file = fake_send_file

        voice_file = ctx.sandbox.roots[0] / "sample.ogg"
        voice_file.write_bytes(b"OggS-fake-voice")

        res = await call_json(srv, "send", {"chat": cid, "file_path": str(voice_file), "voice_note": True})
        assert res["ok"], res
        assert len(recorded) == 1
        assert recorded[0]["kwargs"].get("voice_note") is True

        # Reject voice_note without file_path
        err_no_file = await call_json(srv, "send", {"chat": cid, "text": "hi", "voice_note": True})
        assert not err_no_file["ok"]
        assert err_no_file["error"]["code"] == "INVALID_ARGUMENT"

        # Reject voice_note with album file_paths
        second = ctx.sandbox.roots[0] / "sample2.ogg"
        second.write_bytes(b"OggS-fake-voice-2")
        err_album = await call_json(
            srv,
            "send",
            {"chat": cid, "file_paths": [str(voice_file), str(second)], "voice_note": True},
        )
        assert not err_album["ok"]
        assert err_album["error"]["code"] == "INVALID_ARGUMENT"

        # Reject voice_note with reaction
        err_react = await call_json(
            srv,
            "send",
            {"chat": cid, "msg_id": 10, "reaction": "👍", "voice_note": True},
        )
        assert not err_react["ok"]
        assert err_react["error"]["code"] == "INVALID_ARGUMENT"
    finally:
        ctx.mirror.close()


async def test_voice_waveform_reads_checked_file_with_bounded_output(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")
    if "fd" not in subprocess.check_output(["ffmpeg", "-v", "error", "-protocols"], text=True).split():
        pytest.skip("FFmpeg lacks fd: input")
    s, ctx, client = make_env(tmp_path)
    try:
        client.entities[101] = t.User(101)
        path = ctx.sandbox.roots[0] / "voice.ogg"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=600:duration=2",
                "-c:a",
                "libopus",
                "-threads",
                "1",
                str(path),
            ],
            check=True,
            timeout=10,
        )
        original = path.read_bytes()
        with ctx.sandbox.open_upload(path) as source:
            if os.name == "nt":
                # The checked Windows handle denies deletion until the upload closes.
                with pytest.raises(PermissionError):
                    path.unlink()
            else:
                path.unlink()
                path.write_bytes(b"replacement")
            result = await motion.voice_waveform(source)
            assert source.tell() == 0 and source.read() == original
        assert result and result[0] == 2 and result[1]
        assert 90 <= len(result[1]) <= 100 and max(result[1]) == 31
        path.write_bytes(original)
        sent = []

        async def send_file(entity, file, **kwargs):
            assert file.read() == original
            sent.append(kwargs)
            return NS(id=777, date=datetime.now(UTC))

        client.send_file = send_file
        reply = await call_json(s, "send", dict(chat=101, file_path=str(path), voice_note=True))
        assert reply["ok"]
        (attr,) = sent[0]["attributes"]
        assert attr.voice and attr.duration == 2 and attr.waveform == utils.encode_waveform(result[1])
    finally:
        ctx.mirror.close()


async def test_voice_probe_cancellation_rewinds_descriptor(tmp_path, monkeypatch):
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"OggS-audio")

    async def cancel(*args, source):
        source.read(4)
        raise asyncio.CancelledError

    monkeypatch.setattr(motion.shutil, "which", lambda b: b)
    monkeypatch.setattr(motion, "run_process", cancel)
    with path.open("rb") as source, pytest.raises(asyncio.CancelledError):
        try:
            await motion.voice_waveform(source)
        finally:
            assert source.tell() == 0
