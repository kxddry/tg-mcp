from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace as NS

from telethon.tl import types as t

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
