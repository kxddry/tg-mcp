"""Loopback integration tests. No real Telegram account, T3 environment or browser."""

import asyncio
import sys
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gramgrep.config import HttpConfig
from gramgrep.registration import Client
from gramgrep.registration_t3 import _authorize
from gramgrep.transport import create_http_app
from tests.test_transport import _make_minimal_mcp_server


@asynccontextmanager
async def running(app, port):
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(30):
            while not server.started:
                if task.done():
                    await task
                    raise AssertionError("Server exited during startup")
                await asyncio.sleep(0.02)
            yield
    finally:
        server.should_exit = True
        await task


async def test_stdio_proxy_for_shared_http(tmp_path, unused_tcp_port):
    cfg = HttpConfig(port=unused_tcp_port, http_token="synthetic-secret")
    env_file = tmp_path / "example.env"
    env_file.write_text(
        "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=test\nTELEGRAM_SESSION_NAME=personal\n"
        f"MCP_PORT={cfg.port}\nTELEGRAM_MCP_HTTP_TOKEN={cfg.http_token}\n"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "gramgrep.cli", "proxy", "--env-file", str(env_file)]
    )
    async with (
        running(create_http_app(_make_minimal_mcp_server(), cfg), cfg.port),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        assert [t.name for t in (await session.list_tools()).tools] == ["echo"]
        reply = await session.call_tool("echo", {"text": "connected"})
        assert "echo:connected" in reply.content[0].text


async def test_t3_approval_and_removal_without_saving_grant(unused_tcp_port, monkeypatch):
    issuer = f"http://127.0.0.1:{unused_tcp_port}"
    endpoint = issuer + "/mcp"
    calls = []
    servers = {"other": {"command": "keep"}}
    mcp = MCPServer(name="T3 Code test")

    @mcp.tool()
    def t3_mcp_servers_read() -> dict:
        return {"servers": servers}

    @mcp.tool()
    def t3_mcp_server_update(name: str, server: dict | None) -> dict:
        calls.append((name, server))
        if server is None:
            del servers[name]
        else:
            servers[name] = dict(server, enabled=True, env={})
        return {"servers": servers}

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)

    async def auth(request: Request):
        if request.url.path.endswith("oauth-protected-resource/mcp"):
            return JSONResponse({"resource": endpoint, "authorization_servers": [issuer]})
        if request.url.path.endswith("oauth-authorization-server"):
            return JSONResponse(
                {
                    "issuer": issuer,
                    "authorization_endpoint": issuer + "/approve",
                    "token_endpoint": issuer + "/token",
                    "registration_endpoint": issuer + "/register",
                    "response_types_supported": ["code"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                }
            )
        if request.url.path == "/register":
            return JSONResponse({**await request.json(), "client_id": "test"}, status_code=201)
        if request.url.path == "/token":
            return JSONResponse({"access_token": "synthetic", "token_type": "Bearer", "expires_in": 600})
        if request.url.path == "/oauth/mcp/revoke":
            assert (await request.form())["token"] == "synthetic"
            calls.append("revoked")
            return Response(status_code=200)
        return Response(status_code=404)

    for route in [
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/register",
        "/token",
        "/oauth/mcp/revoke",
    ]:
        app.add_route(route, auth, methods=["GET", "POST"])

    async def protected(scope, receive, send):
        if (
            scope["type"] == "http"
            and scope["path"] == "/mcp"
            and dict(scope["headers"]).get(b"authorization") != b"Bearer synthetic"
        ):
            challenge = f'Bearer resource_metadata="{issuer}/.well-known/oauth-protected-resource/mcp"'
            return await Response(status_code=401, headers={"WWW-Authenticate": challenge})(
                scope, receive, send
            )
        return await app(scope, receive, send)

    def approve(url):
        query = parse_qs(urlsplit(url).query)
        assert query["code_challenge_method"] == ["S256"]
        result = httpx.get(
            query["redirect_uri"][0], params={"code": "test", "state": query["state"][0]}, trust_env=False
        )
        return result.is_success

    monkeypatch.setattr("webbrowser.open", approve)
    entry = {"command": "/test/gramgrep", "args": ["--transport", "stdio"]}
    client = Client("t3-code", "T3 Code", endpoint, ["telegram"], "mcp", entry, True)
    async with running(protected, unused_tcp_port):
        assert await _authorize(client, False) == "added"
        assert await _authorize(client, True) == "removed"
        servers["telegram"] = {"command": "unrelated"}
        assert await _authorize(client, True) == "conflict"
    assert calls == [("telegram", entry), "revoked", ("telegram", None), "revoked", "revoked"]
    assert servers == {"other": {"command": "keep"}, "telegram": {"command": "unrelated"}}
