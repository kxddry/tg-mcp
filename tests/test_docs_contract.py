"""Run the documented queries against the actual MCP registration and a local mirror."""

import json
import re
from pathlib import Path

from defusedxml.ElementTree import parse

from benchmarks import local, worker
from gramgrep.config import READ_TOOLS, load_config
from gramgrep.server import build_server
from gramgrep.webhooks import WatchStore, WebhookConfig, WebhookDispatcher, _matches_contains
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_batch_tools import _make_dialog, _make_msg, _make_user
from tests.test_tools import call_json, make_env

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "guide.md").read_text(encoding="utf-8")
EXAMPLES = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", GUIDE, re.S)]
README_EXAMPLES = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", README, re.S)]


def test_readme_uses_the_installer():
    url = "https://raw.githubusercontent.com/kxddry/gramgrep/main/install.sh"
    assert f"curl -fsSL {url} | bash\n" in README
    assert f"curl -fsSL {url} | bash -s -- --no-setup" in README
    assert f"curl -fsSL {url} | bash -s -- --uninstall" in README
    windows_url = "https://raw.githubusercontent.com/kxddry/gramgrep/main/install.ps1"
    assert f"irm {windows_url} | iex" in README
    for flag in ("-NoSetup", "-Uninstall"):
        assert f"& ([scriptblock]::Create((irm {windows_url}))) {flag}" in README
    for block in re.findall(r"```(?:powershell|bash)\n(.*?)\n```", README, re.S):
        if "raw.githubusercontent.com" in block:
            assert len(block.splitlines()) == 1
            assert "git clone" not in block and "cd " not in block
    assert "same [install command](#install)" in README
    assert "gramgrep setup" in README


async def test_readme_folder_demo(tmp_path):
    server, ctx, client = make_env(tmp_path, exposed_spec="read-only")
    maya = _make_user(101, "Maya")
    client.entities[maya.id] = maya
    spec = b"# Storage\n\nfiles.folder_id ON DELETE SET NULL"
    doc = _make_doc_msg(44, maya.id, mime_type="text/markdown", size=len(spec), filename="storage.md")
    client.media_bytes[doc.id] = spec
    client.messages_by_chat[-202] = [
        _make_msg(41, -202, "If I delete a folder, do the files go too?", sender=maya),
    ]
    client.messages_by_chat[maya.id] = [
        _make_msg(42, maya.id, "About that folder question.", sender=maya),
        _make_msg(43, maya.id, "Keep them. They should show up in All Files.", sender=maya),
        _make_msg(doc.id, maya.id, "", sender=maya, media=doc.media),
    ]
    try:
        example = next(e for e in README_EXAMPLES if isinstance(e, list))
        search, context, inspection = [
            await call_json(server, call["name"], call["arguments"]) for call in example
        ]
        dm, question = search["data"]["results"]
        anchor, decision, attachment = context["data"]["messages"]
        assert dm["id"] == anchor["id"] and dm["chat_id"] == maya.id
        assert question["chat_id"] == -202 and decision["sender"] == "Maya"
        filename = attachment["media"]["filename"]
        assert filename == inspection["data"]["media"]["filename"] == "storage.md"
        assert inspection["data"]["text"] == spec.decode()
        rule = inspection["data"]["text"].splitlines()[-1]
        diagram = "".join(parse(ROOT / "docs/assets/decision.svg").getroot().itertext())
        assert question["text"] in diagram and decision["text"] in diagram and rule in diagram
        assert "ON DELETE SET NULL" in README
        print(f"\nTeam chat   {question['text']}\nMaya · DM   {decision['text']}\n{filename}  {rule}")
    finally:
        ctx.mirror.close()


async def test_benchmark_batch_returns_all_messages(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    chats = worker.inbox()
    assert len(chats) == 8
    _, calls = await local.measure(chats, 10)
    worker.verify("local", chats, 10, calls)
    (call,) = calls
    assert {"steps": call[1]["steps"][:2]} in README_EXAMPLES


def test_readme_benchmark_chart():
    results = json.loads((ROOT / "benchmarks/results.json").read_text())
    chart = parse(ROOT / "docs/assets/benchmark.svg")
    bars = chart.find(".//*[@id='bars']")
    rows = [results[name]["8x10"] for name in ("local", "chigwell", "dryeab", "fast")]
    assert [int(rect.attrib["width"]) for rect in bars] == [r["requests"] + r["responses"] for r in rows]
    labels = [int(el.text.replace(",", "")) for el in chart.find(".//*[@class='number']")]
    assert labels == [r["total"] for r in rows] + [r["calls"] for r in rows]
    savings = [round(100 * (1 - rows[0]["total"] / row["total"])) for row in rows[1:]]
    assert f"{min(savings)}–{max(savings)}% fewer tokens" in README


def test_local_document_links_resolve():
    for doc in (*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md"), ROOT / "benchmarks/README.md"):
        for href in re.findall(r"\]\(([^()\s]+)\)", doc.read_text(encoding="utf-8")):
            if "://" in href:
                continue
            relative, _, anchor = href.partition("#")
            path = doc.parent / relative if relative else doc
            assert path.is_file(), (doc, href)
            if anchor:
                headings = re.findall(r"^#+ (.*)$", path.read_text(encoding="utf-8"), re.M)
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
