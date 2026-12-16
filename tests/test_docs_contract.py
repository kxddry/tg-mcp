"""Run the documented queries against the actual MCP registration and a local mirror."""

import json
import re
from pathlib import Path

from PIL import Image

from tests.test_batch_tools import _make_dialog, _make_msg, _make_user
from tests.test_tools import call_json, make_env
from tg_mcp import __version__
from tg_mcp.config import READ_TOOLS, load_config
from tg_mcp.server import build_server
from tg_mcp.webhooks import WatchStore, WebhookConfig, WebhookDispatcher, _matches_contains

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
GUIDE = (ROOT / "docs" / "guide.md").read_text()
EXAMPLES = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", GUIDE, re.S)]


def test_readme_uses_the_release_and_example_frames():
    assert f"uv tool install git+https://github.com/kxddry/tg-mcp@v{__version__}" in README
    data = json.loads((ROOT / "docs/assets/inspect.json").read_text())
    with Image.open(ROOT / "docs/assets/inspect.jpg") as sheet:
        assert sheet.size == (data["width"], data["height"])
        assert sheet.format == "JPEG"
        sheet.verify()
    assert len(data["frame_manifest"]) == data["frames"]
    assert data["frame_manifest"][1]["timecode"] in README
    assert data["transcribe_skipped"] == "no_audio"


def test_local_document_links_resolve():
    for doc in (*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md")):
        for href in re.findall(r"\]\(([^()\s]+)\)", doc.read_text()):
            if "://" in href:
                continue
            relative, _, anchor = href.partition("#")
            path = doc.parent / relative if relative else doc
            assert path.is_file(), (doc, href)
            if anchor:
                headings = re.findall(r"^#+ (.*)$", path.read_text(), re.M)
                assert anchor in {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}, (
                    doc,
                    href,
                )


def test_example_env_is_read_only(tmp_path):
    cfg = load_config(env_file=ROOT / ".env.example", environ={"TG_DATA_DIR": str(tmp_path)})
    assert cfg.security.registered_tools == READ_TOOLS
    assert not cfg.security.allow_file_send and not cfg.security.allow_media_download
    assert not cfg.transcribe.configured and not cfg.transcribe.auto_chats
    _, ctx = build_server(cfg)
    try:
        assert ctx.webhooks is None and not (tmp_path / "watches.sqlite3").exists()
    finally:
        ctx.mirror.close()


async def test_guide_pipeline_and_sql(tmp_path):
    server, ctx, client = make_env(tmp_path, exposed_spec="read-only")
    user = _make_user(123456789, "Alice")
    message = _make_msg(42, user.id, "budget report", sender=user)
    dialog = _make_dialog(user, unread_count=1, read_inbox_max_id=41, last_msg=message)
    client.entities[user.id] = user
    client.dialogs = [dialog]
    client.peer_dialogs[user.id] = dialog.dialog
    client.messages_by_chat[user.id] = [message]
    try:
        pipeline = next(e for e in EXAMPLES if "steps" in e)
        response = await call_json(server, "batch", pipeline)
        assert response["ok"], response
        assert response["data"]["results"]["recent"][0]["messages"][0]["text"] == "budget report"
        (query,) = re.findall(r"```sql\n(.*?)\n```", GUIDE, re.S)
        result = await call_json(server, "sql", {"sql": query})
        assert result["ok"] and result["data"]["rows"][0][2] == 42, result
        assert "[budget]" in result["data"]["rows"][0][5]
    finally:
        ctx.mirror.close()


async def test_guide_watch_example_is_valid_without_dispatch(tmp_path):
    server, ctx, _ = make_env(tmp_path, exposed_spec="read-only+watch")
    cfg = WebhookConfig(tmp_path / "watch.sqlite3")
    store = WatchStore(cfg.db_path)
    ctx.webhooks = WebhookDispatcher(store=store, config=cfg, policy=ctx.policy, audit=ctx.audit)
    try:
        example = next(e for e in EXAMPLES if "webhook_url" in e)
        response = await call_json(server, "watch", example)
        assert response["ok"], response
        (rule,) = store.list_watches()
        assert rule["kinds"] == ["new"]
        assert _matches_contains(rule["contains"], "Invoice for December")
        assert not _matches_contains(rule["contains"], "unrelated")
        assert example["secret"] not in json.dumps(response)
    finally:
        store.close()
        ctx.mirror.close()
