"""Tests for Streamable HTTP transport, Bearer auth, Origin/Host security, CORS, and CLI args."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp.server import CacheHint, MCPServer

from gramgrep.cli import apply_cli_overrides, build_parser, configure_logging
from gramgrep.config import HttpConfig, load_config
from gramgrep.transport import create_http_app


def _make_minimal_mcp_server() -> MCPServer:
    server = MCPServer(
        name="telegram-test",
        version="1.1.0",
        cache_hints={
            "tools/list": CacheHint(ttl_ms=300_000, scope="private"),
            "resources/list": CacheHint(ttl_ms=300_000, scope="private"),
            "server/discover": CacheHint(ttl_ms=300_000, scope="private"),
        },
    )

    @server.tool()
    def echo(text: str) -> str:
        """Echo back input text."""
        return f"echo:{text}"

    return server


@asynccontextmanager
async def _http_client(
    http_config: HttpConfig,
    *,
    base_url: str = "http://127.0.0.1:8765",
) -> AsyncGenerator[httpx.AsyncClient]:
    server = _make_minimal_mcp_server()
    app = create_http_app(server, http_config)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base_url,
        ) as client:
            yield client


class TestHealthzAndAuth:
    async def test_healthz_returns_200_without_auth(self) -> None:
        cfg = HttpConfig(http_token="super-secret-token")
        async with _http_client(cfg) as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}

    async def test_mcp_rejects_missing_and_invalid_bearer_tokens(self) -> None:
        cfg = HttpConfig(http_token="super-secret-token")
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {},
        }
        expected_body = {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32001, "message": "Unauthorized"},
        }

        async with _http_client(cfg) as client:
            # Missing Authorization header
            r_missing = await client.post(
                "/mcp",
                json=payload,
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert r_missing.status_code == 401
            assert r_missing.headers.get("www-authenticate") == "Bearer"
            assert r_missing.json() == expected_body

            # Wrong Bearer token
            r_wrong = await client.post(
                "/mcp",
                json=payload,
                headers={
                    "Authorization": "Bearer wrong-token",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_wrong.status_code == 401
            assert r_wrong.headers.get("www-authenticate") == "Bearer"
            assert r_wrong.json() == expected_body

            # Non-Bearer scheme
            r_basic = await client.post(
                "/mcp",
                json=payload,
                headers={
                    "Authorization": "Basic dXNlcjpwYXNz",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_basic.status_code == 401
            assert r_basic.headers.get("www-authenticate") == "Bearer"

            # Duplicate Authorization headers must be rejected
            r_dup_auth = await client.post(
                "/mcp",
                json=payload,
                headers=[
                    ("authorization", "Bearer super-secret-token"),
                    ("authorization", "Bearer super-secret-token"),
                    ("accept", "application/json, text/event-stream"),
                ],
            )
            assert r_dup_auth.status_code == 401
            assert r_dup_auth.headers.get("www-authenticate") == "Bearer"

            # Empty Bearer token
            r_empty = await client.post(
                "/mcp",
                json=payload,
                headers={
                    "Authorization": "Bearer ",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_empty.status_code == 401

    async def test_mcp_without_configured_token_allows_unauthenticated_calls(self) -> None:
        cfg = HttpConfig(http_token=None)
        async with _http_client(cfg) as client:
            resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "open"}},
                },
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["result"]["content"][0]["text"] == "echo:open"


class TestMcpJsonRpcFlows:
    async def test_direct_stateless_tools_call_with_bearer_token(self) -> None:
        """Mimics stateless automation clients calling tools/call directly without initialize."""
        cfg = HttpConfig(http_token="client-secret")
        async with _http_client(cfg) as client:
            resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "stateless-client"}},
                },
                headers={
                    "Authorization": "Bearer client-secret",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["jsonrpc"] == "2.0"
            assert body["id"] == 42
            assert body["result"]["isError"] is False
            assert body["result"]["content"][0]["text"] == "echo:stateless-client"

    async def test_full_initialize_list_call_flow(self) -> None:
        cfg = HttpConfig(http_token="mcp-secret")
        headers = {
            "Authorization": "Bearer mcp-secret",
            "Accept": "application/json, text/event-stream",
        }
        async with _http_client(cfg) as client:
            # 1. initialize
            r_init = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest-client", "version": "0.1"},
                    },
                },
                headers=headers,
            )
            assert r_init.status_code == 200
            init_data = r_init.json()
            assert init_data["result"]["serverInfo"]["name"] == "telegram-test"

            # 2. notifications/initialized
            r_notif = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
            )
            assert r_notif.status_code == 202

            # 3. tools/list
            r_list = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=headers,
            )
            assert r_list.status_code == 200
            tool_names = [t["name"] for t in r_list.json()["result"]["tools"]]
            assert "echo" in tool_names

            # 4. tools/call
            r_call = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "handshake"}},
                },
                headers=headers,
            )
            assert r_call.status_code == 200
            assert r_call.json()["result"]["content"][0]["text"] == "echo:handshake"

    async def test_protocol_2026_07_28_discover_and_cache_hints(self) -> None:
        cfg = HttpConfig(http_token="mcp-2026-secret")
        meta = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        base_headers = {
            "Authorization": "Bearer mcp-2026-secret",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        }
        async with _http_client(cfg) as client:
            r_discover = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
                headers={**base_headers, "Mcp-Method": "server/discover"},
            )
            assert r_discover.status_code == 200
            discover_res = r_discover.json()["result"]
            assert "2026-07-28" in discover_res["supportedVersions"]
            assert discover_res["ttlMs"] == 300_000
            assert discover_res["cacheScope"] == "private"

            r_list = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": meta}},
                headers={**base_headers, "Mcp-Method": "tools/list"},
            )
            assert r_list.status_code == 200
            list_res = r_list.json()["result"]
            assert list_res["ttlMs"] == 300_000
            assert list_res["cacheScope"] == "private"
            assert any(t["name"] == "echo" for t in list_res["tools"])


class TestHostOriginAndCorsProtection:
    async def test_disallowed_host_rejected_dns_rebinding(self) -> None:
        cfg = HttpConfig(http_token="tok")
        async with _http_client(cfg) as client:
            r_post = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Host": "evil.example:8765",
                    "Authorization": "Bearer tok",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_post.status_code == 421

            r_opt = await client.options(
                "/mcp",
                headers={
                    "Host": "evil.example:8765",
                    "Origin": "http://localhost:3000",
                },
            )
            assert r_opt.status_code == 421

    @pytest.mark.parametrize(
        "spoofed_host",
        [
            "localhost:80@evil.com",
            "127.0.0.1:8765.evil.com",
            "localhost:99999",
            "localhost:0",
            "localhost:abc",
        ],
    )
    async def test_spoofed_host_port_rejected_with_421_on_all_methods(self, spoofed_host: str) -> None:
        cfg = HttpConfig(http_token="tok")
        async with _http_client(cfg) as client:
            r_post = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Host": spoofed_host,
                    "Authorization": "Bearer tok",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_post.status_code == 421

            r_get = await client.get(
                "/mcp",
                headers={
                    "Host": spoofed_host,
                    "Authorization": "Bearer tok",
                    "Accept": "text/event-stream",
                },
            )
            assert r_get.status_code == 421

            r_del = await client.delete(
                "/mcp",
                headers={
                    "Host": spoofed_host,
                    "Authorization": "Bearer tok",
                },
            )
            assert r_del.status_code == 421

            r_opt = await client.options("/mcp", headers={"Host": spoofed_host})
            assert r_opt.status_code == 421

    async def test_disallowed_and_duplicate_origin_rejected_with_403(self) -> None:
        cfg = HttpConfig(http_token="tok")
        async with _http_client(cfg) as client:
            # Disallowed Origin on POST /mcp (even with valid token)
            r_bad = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": "Bearer tok",
                    "Origin": "https://evil.example",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_bad.status_code == 403

            # Prefix-spoofed Origin must also be rejected
            r_spoof = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": "Bearer tok",
                    "Origin": "http://localhost:3000.evil.example",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_spoof.status_code == 403

            # Disallowed Origin on OPTIONS preflight
            r_opt_bad = await client.options(
                "/mcp",
                headers={"Origin": "https://evil.example"},
            )
            assert r_opt_bad.status_code == 403

            # Duplicate Origin headers (even if identical & allowed) must be rejected with 403
            r_dup = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers=[
                    ("authorization", "Bearer tok"),
                    ("accept", "application/json, text/event-stream"),
                    ("origin", "http://localhost:3000"),
                    ("origin", "http://localhost:3000"),
                ],
            )
            assert r_dup.status_code == 403
            assert "duplicate Origin" in r_dup.json()["error"]["message"]

            # Empty Origin header value must also be rejected with 403
            r_empty_origin = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": "Bearer tok",
                    "Origin": "",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_empty_origin.status_code == 403

    async def test_allowed_origin_options_preflight_and_post(self) -> None:
        cfg = HttpConfig(http_token="tok")
        async with _http_client(cfg) as client:
            # Browser CORS preflight (no Authorization header)
            r_opt = await client.options(
                "/mcp",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version",
                },
            )
            assert r_opt.status_code == 204
            assert r_opt.headers.get("access-control-allow-origin") == "http://localhost:3000"
            assert "POST" in r_opt.headers.get("access-control-allow-methods", "")
            allow_headers = r_opt.headers.get("access-control-allow-headers", "")
            assert "Mcp-Method" in allow_headers
            assert "Mcp-Name" in allow_headers
            expose = r_opt.headers.get("access-control-expose-headers", "")
            assert "MCP-Protocol-Version" in expose
            assert "MCP-Session-Id" in expose
            assert "Origin" in r_opt.headers.get("vary", "")

            # Non-browser OPTIONS without Origin
            r_opt_no_origin = await client.options("/mcp")
            assert r_opt_no_origin.status_code == 204
            assert "access-control-allow-origin" not in r_opt_no_origin.headers
            expose_no_origin = r_opt_no_origin.headers.get("access-control-expose-headers", "")
            assert "MCP-Protocol-Version" in expose_no_origin
            assert "MCP-Session-Id" in expose_no_origin

            # Actual POST /mcp with allowed Origin and valid Bearer token
            r_post = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "cors"}},
                },
                headers={
                    "Authorization": "Bearer tok",
                    "Origin": "http://localhost:3000",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert r_post.status_code == 200
            assert r_post.headers.get("access-control-allow-origin") == "http://localhost:3000"
            assert "MCP-Protocol-Version" in r_post.headers.get("access-control-expose-headers", "")
            assert "MCP-Session-Id" in r_post.headers.get("access-control-expose-headers", "")
            assert r_post.json()["result"]["content"][0]["text"] == "echo:cors"


class TestCliHelpers:
    def test_parser_and_overrides(self, tmp_path) -> None:
        cfg = load_config(
            environ={
                "TELEGRAM_API_ID": "10",
                "TELEGRAM_API_HASH": "hash",
                "TELEGRAM_SESSION_NAME": "sess",
                "TELEGRAM_SESSION_DIR": str(tmp_path),
                "MCP_TRANSPORT": "http",
                "MCP_HOST": "127.0.0.1",
                "MCP_PORT": "8765",
            }
        )
        parser = build_parser()
        args = parser.parse_args(
            ["--transport", "stdio", "--host", "0.0.0.0", "--port", "9001", "--log-level", "DEBUG"]
        )
        updated = apply_cli_overrides(cfg, args)
        assert updated.http.transport == "stdio"
        assert updated.http.host == "0.0.0.0"
        assert updated.http.port == 9001
        # Original config stays immutable
        assert cfg.http.transport == "http"
        assert cfg.http.port == 8765

    def test_configure_logging_writes_to_stderr(self) -> None:
        level = configure_logging("WARNING")
        assert level == logging.WARNING
        root = logging.getLogger()
        assert root.handlers
        assert all(isinstance(h, logging.StreamHandler) and h.stream is sys.stderr for h in root.handlers)

    def test_cli_main_dispatches_http_and_stdio(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        import types

        import gramgrep.cli as cli_mod

        env_file = tmp_path / ".env"
        env_file.write_text(
            "TELEGRAM_API_ID=10\nTELEGRAM_API_HASH=hash\nTELEGRAM_SESSION_NAME=sess\n",
            encoding="utf-8",
        )

        # Stub build_server so CLI dispatch can be verified without live Telethon/syncer.
        stdio_called: list[bool] = []
        uvicorn_calls: list[dict] = []

        class _FakeServer:
            async def run_stdio_async(self) -> None:
                stdio_called.append(True)

        fake_server_mod = types.ModuleType("gramgrep.server")
        fake_server_mod.build_server = lambda cfg: (_FakeServer(), object())  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "gramgrep.server", fake_server_mod)
        monkeypatch.setattr(
            "gramgrep.transport.create_http_app", lambda srv, http_cfg: ("fake_app", srv, http_cfg)
        )
        monkeypatch.setattr(
            cli_mod,
            "_run_http",
            lambda app, **kwargs: uvicorn_calls.append({"app": app, **kwargs}),
        )

        cli_mod.main(
            [
                "--env-file",
                str(env_file),
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "9123",
                "--log-level",
                "WARNING",
            ]
        )
        assert len(uvicorn_calls) == 1
        assert uvicorn_calls[0]["host"] == "127.0.0.1"
        assert uvicorn_calls[0]["port"] == 9123
        assert uvicorn_calls[0]["log_level"] == "warning"
        assert uvicorn_calls[0]["access_log"] is False

        cli_mod.main(["--env-file", str(env_file), "--transport", "stdio"])
        assert stdio_called == [True]

    def test_cli_warns_on_non_loopback_http_without_token(
        self,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import types

        import gramgrep.cli as cli_mod

        env_file = tmp_path / ".env"
        env_file.write_text(
            "TELEGRAM_API_ID=10\nTELEGRAM_API_HASH=hash\nTELEGRAM_SESSION_NAME=sess\n",
            encoding="utf-8",
        )

        class _FakeServer:
            async def run_stdio_async(self) -> None:
                return None

        fake_server_mod = types.ModuleType("gramgrep.server")
        fake_server_mod.build_server = lambda cfg: (_FakeServer(), object())  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "gramgrep.server", fake_server_mod)
        monkeypatch.setattr(
            "gramgrep.transport.create_http_app", lambda srv, http_cfg: ("fake_app", srv, http_cfg)
        )
        monkeypatch.setattr(cli_mod, "configure_logging", lambda _: logging.INFO)
        monkeypatch.setattr(cli_mod, "_run_http", lambda app, **kwargs: None)
        monkeypatch.delenv("TELEGRAM_MCP_HTTP_TOKEN", raising=False)

        # Non-loopback without token -> logs WARNING
        with caplog.at_level(logging.WARNING, logger="gramgrep.cli"):
            cli_mod.main(["--env-file", str(env_file), "--transport", "http", "--host", "0.0.0.0"])
        assert any(
            rec.levelno == logging.WARNING and "TELEGRAM_MCP_HTTP_TOKEN" in rec.message
            for rec in caplog.records
        )

        # Loopback without token -> no warning
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="gramgrep.cli"):
            cli_mod.main(["--env-file", str(env_file), "--transport", "http", "--host", "127.0.0.1"])
        assert not any("TELEGRAM_MCP_HTTP_TOKEN" in rec.message for rec in caplog.records)

        # Non-loopback WITH token -> no warning
        caplog.clear()
        monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", "strong-secret")
        with caplog.at_level(logging.WARNING, logger="gramgrep.cli"):
            cli_mod.main(["--env-file", str(env_file), "--transport", "http", "--host", "0.0.0.0"])
        assert not any("TELEGRAM_MCP_HTTP_TOKEN" in rec.message for rec in caplog.records)
