"""Update discovery never needs Telegram credentials, an installer or a live network."""

import asyncio
import json
import tomllib
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import ResourceUpdated
from packaging.version import Version

from gramgrep import __version__, updates
from gramgrep.config import load_config
from gramgrep.server import build_server
from gramgrep.transport import create_http_app
from gramgrep.updates import Release, UpdateChecker
from tests.test_e2e_server import RealisticFakeTelegramClient, make_e2e_config
from tests.test_tools import call_json, make_env

ROOT = Path(__file__).resolve().parents[1]
SHA = "6a" * 20


def tag(name, sha=SHA):
    return {"name": name, "commit": {"sha": sha, "url": "https://invalid.local"}, "body": "untrusted"}


def test_packaged_notes_match_current_release():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__
    notes = updates.changelog()
    assert notes == (ROOT / "gramgrep/CHANGELOG.md").read_text(encoding="utf-8")
    assert notes.split("\n## ", 1)[1].startswith(__version__ + " (")


def test_stable_tags_use_numeric_order_and_ignore_untrusted_fields():
    assert updates._latest_tag(
        [
            tag("v2.0.0-rc.3"),
            tag("release"),
            tag("v1.09.9"),
            tag("v1.2.3+local"),
            tag("v1.10.0"),
            tag("v1.9.9", "8" * 40),
            tag("v9.0.0\n"),
        ]
    ) == Release(Version("1.10.0"), SHA)


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        [None],
        [tag("v1.2")],
        [tag("v1.2.0", "7" * 39)],
        [tag("v1.2.0", "--debug")],
        [tag("v1.2.0", "1" * 40 + "\n")],
        [{"name": "v1.2.0"}],
        [tag("v1.2.0", None)],
    ],
)
def test_bad_tags_cannot_select_an_update(value):
    with pytest.raises(ValueError):
        updates._latest_tag(value)


@pytest.mark.parametrize("mode", ["", "off", "daily", "MANUAL", "yes"])
def test_check_mode(tmp_path, mode):
    def config():
        return load_config(
            env_file=ROOT / ".env.example",
            environ={
                "TG_UPDATE_CHECK": mode,
                "TG_DATA_DIR": str(tmp_path),
            },
        )

    if mode == "yes":
        with pytest.raises(ValueError, match="TG_UPDATE_CHECK"):
            config()
    else:
        assert config().update_check == (mode.lower() or "manual")


def mock_api(monkeypatch, response):
    requests = []

    def reply(request):
        requests.append(request)
        return response

    constructor = httpx.AsyncClient

    def client(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return constructor(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(updates.httpx, "AsyncClient", client)
    return requests


async def test_manual_check_is_bounded_coalesced_and_does_not_send_credentials(tmp_path, monkeypatch):
    cfg, _, _ = make_e2e_config(tmp_path, exposed_spec="health")
    server, ctx = build_server(cfg)
    requests = mock_api(monkeypatch, httpx.Response(200, json=[tag("v77.0.0")]))
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    ctx.subscriptions.publish = AsyncMock()
    try:
        (tool,) = await server.list_tools()
        assert tool.annotations.read_only_hint and tool.annotations.open_world_hint
        assert set(tool.input_schema["properties"]) == {"check_updates"}
        health = await call_json(server, "health", {})
        assert health["data"]["updates"]["status"] == "not_checked"
        assert not requests
        results = await asyncio.gather(
            *(call_json(server, "health", {"check_updates": True}) for _ in range(10))
        )
        for result in results:
            info = result["data"]["updates"]
            assert info["status"] == "available"
            assert info["latest"] == "77.0.0" and info["current"] == __version__
            assert info["changelog_url"] == f"https://github.com/kxddry/gramgrep/blob/{SHA}/CHANGELOG.md"
            assert "untrusted" not in json.dumps(info) and "invalid.local" not in json.dumps(info)
        assert len(requests) == 1
        request = requests[0]
        assert request.method == "GET" and not request.content
        assert str(request.url) == "https://api.github.com/repos/kxddry/gramgrep/tags?per_page=100"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        assert "test-token" not in str(request.headers) and "fake-session-string" not in str(request.headers)
        ctx.subscriptions.publish.assert_awaited_once_with(ResourceUpdated("telegram://health"))
        with pytest.raises(ToolError, match="Unknown argument"):
            await server.call_tool("health", {"apply": True})
        assert len(requests) == 1
    finally:
        ctx.mirror.close()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://invalid.local"}),
        httpx.Response(429, text="SECRET USER CONTENT"),
        httpx.Response(200, content=b" " * (updates._MAX_BYTES + 1) + b"[]"),
        httpx.Response(200, content=b"malformed"),
        httpx.Response(200, content=b"[]", headers={"content-encoding": "unknown"}),
    ],
)
async def test_api_failure_is_cached_and_does_not_break_health(response, tmp_path, monkeypatch):
    server, ctx, _ = make_env(tmp_path, exposed_spec="health")
    requests = mock_api(monkeypatch, response)
    try:
        for _ in range(2):
            result = await call_json(server, "health", {"check_updates": True})
            assert result["ok"] and result["data"]["updates"]["status"] == "unavailable"
            assert "SECRET" not in json.dumps(result)
        assert len(requests) == 1
    finally:
        ctx.mirror.close()


async def test_expired_result_and_failure_recover_with_backoff(monkeypatch):
    fetch = AsyncMock(
        side_effect=[
            Release(Version("0.1.0"), SHA),
            httpx.ConnectError("network detail"),
            Release(Version(__version__), SHA),
        ]
    )
    monkeypatch.setattr(updates, "fetch_latest", fetch)
    checker = UpdateChecker()
    await checker.check()
    assert checker.status()["status"] == "ahead"
    checker._next_check = 0
    await checker.check()
    assert checker.status()["status"] == "unavailable" and checker.status()["latest"] is None
    await checker.check()
    assert fetch.await_count == 2
    checker._next_check = 0
    await checker.check()
    assert checker.status()["status"] == "up_to_date"


async def test_disabled_no_network_even_on_explicit_check_and_batch(tmp_path, monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(updates, "fetch_latest", fetch)
    cfg, _, _ = make_e2e_config(tmp_path, exposed_spec="read-only")
    server, ctx = build_server(replace(cfg, update_check="off"))
    try:
        health = next(t for t in await server.list_tools() if t.name == "health")
        assert not health.annotations.open_world_hint
        result = await call_json(server, "health", {"check_updates": True})
        assert result["data"]["updates"]["status"] == "disabled"
        result = await call_json(
            server,
            "batch",
            {
                "steps": [
                    {"id": "h", "tool": "health", "args": {"check_updates": True}},
                ]
            },
        )
        assert result["error"]["code"] == "INVALID_ARGUMENT"
        fetch.assert_not_awaited()
    finally:
        ctx.mirror.close()


@pytest.mark.parametrize("mode", ["manual", "daily", "off"])
async def test_only_daily_background_check_is_started_and_cancelled(tmp_path, monkeypatch, mode):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(updates, "fetch_latest", hang)
    cfg, _, _ = make_e2e_config(tmp_path, exposed_spec="read-only")
    server, _ = build_server(
        replace(cfg, update_check=mode), client_factory=RealisticFakeTelegramClient, start_syncer=False
    )
    app = create_http_app(server, cfg.http)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        if mode == "daily":
            await asyncio.wait_for(started.wait(), 1)
        result = await call_json(server, "health", {})
        assert result["ok"]
        assert started.is_set() == (mode == "daily")
    assert cancelled.is_set() == (mode == "daily")


async def test_cancelled_check_keeps_cooldown_and_propagates(monkeypatch):
    started = asyncio.Event()
    calls = 0

    async def stalled():
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(updates, "fetch_latest", stalled)
    checker = UpdateChecker()
    task = asyncio.create_task(checker.check())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(checker.check(), 1)
    assert checker.status()["status"] == "unavailable"
    assert calls == 1


async def test_short_tool_timeout_preserves_diagnostics(tmp_path, monkeypatch):
    async def offline():
        await asyncio.Event().wait()

    monkeypatch.setattr(updates, "fetch_latest", offline)
    server, ctx, _ = make_env(tmp_path, exposed_spec="health", tool_timeout_sec=0.5)
    try:
        response = await call_json(server, "health", {"check_updates": True})
        assert response["ok"] and response["data"]["updates"]["status"] == "unavailable"
        assert response["data"]["accounts"][0]["connected"]
    finally:
        ctx.mirror.close()
