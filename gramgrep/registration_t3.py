"""Use T3 Code's MCP management tools with a one-time OAuth sign-in."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
from mcp import ClientSession
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl

from gramgrep.registration import Client, RegistrationError

_SIGN_IN_TIMEOUT = 180
_READ = "t3_mcp_servers_read"
_UPDATE = "t3_mcp_server_update"


def t3_client(server: dict[str, Any]) -> Client:
    try:
        binary = shutil.which("t3") or str(Path.home() / ".t3/bin/t3")
        output = subprocess.check_output(
            [binary, "mcp", "url", "--json"],
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        url = json.loads(output)["url"]
        parts = urlsplit(url)
        if (
            parts.path != "/mcp"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or not (
                parts.scheme == "https"
                or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))
            )
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise RegistrationError("Open T3 Code and enable its t3 command, then retry setup.") from exc
    return Client("t3-code", "T3 Code", url, ["telegram"], "mcp", server, True)


class _Session:
    # The SDK requires TokenStorage. Never persist an environment management grant.
    token: OAuthToken | None = None
    info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.token

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.token = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.info = client_info


async def _edit(session: ClientSession, entry: dict[str, Any], remove: bool) -> str:
    async def call(tool: str, **params: Any) -> dict[str, Any] | None:
        result = await session.call_tool(tool, params)
        if result.is_error:
            raise RegistrationError("T3 Code denied the change.")
        data = result.structured_content or json.loads(getattr(result.content[0], "text", ""))
        value = data["servers"].get("telegram")
        if value is not None:
            value = dict(value)
            if value.get("enabled") is True:
                del value["enabled"]
            if value.get("env") == {}:
                del value["env"]
        return value

    current = await call(_READ)
    if current is not None and current != entry:
        return "conflict"
    desired = None if remove else entry
    if current == desired:
        return "absent" if remove else "present"
    if await call(_UPDATE, name="telegram", server=desired) != desired:
        raise RegistrationError("T3 Code did not confirm the change.")
    return "removed" if remove else "added"


async def _authorize(client: Client, remove: bool) -> str:
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    storage = _Session()

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass  # The request URL contains an authorization code.

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            params = parse_qs(parts.query)
            if parts.path != "/callback" or "state" not in params:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to your terminal to finish gramgrep setup.")
            loop.call_soon_threadsafe(finish, params)

    def finish(params: dict[str, list[str]]) -> None:
        if not result.done():
            result.set_result(params)

    async def redirect(url: str) -> None:
        if not await asyncio.to_thread(webbrowser.open, url):
            raise RegistrationError("Could not open the T3 Code approval page.")

    async def receive() -> AuthorizationCodeResult:
        params = await asyncio.wait_for(result, timeout=_SIGN_IN_TIMEOUT)
        return AuthorizationCodeResult(
            code=params["code"][0], state=params["state"][0], iss=params.get("iss", [None])[0]
        )

    with ThreadingHTTPServer(("127.0.0.1", 0), Callback) as server:
        auth = OAuthClientProvider(
            client.path,
            client_metadata=OAuthClientMetadata(
                client_name="gramgrep setup",
                redirect_uris=[AnyUrl(f"http://127.0.0.1:{server.server_port}/callback")],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code"],
                scope="orchestration:read orchestration:operate",
            ),
            storage=storage,
            redirect_handler=redirect,
            callback_handler=receive,
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            async with (
                httpx2.AsyncClient(auth=auth, trust_env=False, timeout=30) as http,
                streamable_http_client(client.path, http_client=http) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                return await _edit(session, client.entry, remove)
        finally:
            server.shutdown()
            thread.join()
            if storage.token:
                async with httpx2.AsyncClient(trust_env=False, timeout=5) as http:
                    try:
                        response = await http.post(
                            client.path.removesuffix("/mcp") + "/oauth/mcp/revoke",
                            data={"token": storage.token.access_token},
                        )
                        response.raise_for_status()
                    except httpx2.HTTPError:
                        print(
                            "Check the gramgrep setup grant in T3 Code > Settings > Sharing & access.",
                            file=sys.stderr,
                        )


def edit_t3(client: Client, *, remove: bool) -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RegistrationError("T3 Code needs interactive approval. Run setup in a terminal.")
    print("      Approve Full access in T3 Code for this change. Setup then revokes its grant.")
    try:
        return asyncio.run(_authorize(client, remove))
    except Exception as exc:
        raise RegistrationError("Could not confirm the change in T3 Code. Check Settings > Tools.") from exc
