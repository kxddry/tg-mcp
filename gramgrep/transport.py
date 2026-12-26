"""Streamable HTTP ASGI transport with Bearer auth, Origin guard, CORS, and /healthz."""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gramgrep.config import HttpConfig
from gramgrep.security import verify_bearer_token

MCP_PATH = "/mcp"
HEALTHZ_PATH = "/healthz"

_CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = (
    "Authorization, Content-Type, Accept, MCP-Protocol-Version, MCP-Session-Id, "
    "Last-Event-ID, Mcp-Method, Mcp-Name"
)
_CORS_EXPOSE_HEADERS = "MCP-Protocol-Version, MCP-Session-Id"


def _extract_header_values(
    headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...],
    name: bytes,
) -> list[str]:
    target = name.lower()
    return [v.decode("latin-1").strip() for k, v in headers if k.lower() == target]


def _match_host_or_origin(value: str, allowed_patterns: tuple[str, ...]) -> bool:
    """Match a Host or Origin value against exact entries or `base:*` port wildcards."""
    if not value:
        return False
    if "*" in allowed_patterns:
        return True
    if value in allowed_patterns:
        return True
    for pattern in allowed_patterns:
        if pattern.endswith(":*"):
            base = pattern[:-2]
            if value.startswith(base + ":"):
                port_part = value[len(base) + 1 :]
                if port_part.isdigit() and 1 <= int(port_part) <= 65535:
                    return True
    return False


def _extract_bearer_token(
    headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...],
) -> str | None:
    auth_values = _extract_header_values(headers, b"authorization")
    if len(auth_values) != 1:
        return None
    parts = auth_values[0].split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


class HttpGuardMiddleware:
    """ASGI guard for Origin validation, CORS preflight, and constant-time Bearer auth."""

    def __init__(
        self,
        app: ASGIApp,
        http_config: HttpConfig,
        mcp_path: str = MCP_PATH,
    ) -> None:
        self.app = app
        self._http_config = http_config
        self._mcp_path = mcp_path.rstrip("/") or "/"

    def _is_mcp_path(self, path: str) -> bool:
        return path == self._mcp_path or path.startswith(self._mcp_path + "/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers") or ()
        path = scope.get("path", "")
        method = scope.get("method", "").upper()
        is_mcp = self._is_mcp_path(path)

        # 1. Reject duplicate or disallowed Origin headers on any HTTP request.
        origins = _extract_header_values(raw_headers, b"origin")
        if len(origins) > 1:
            response = JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32003, "message": "Forbidden: duplicate Origin header"},
                },
                status_code=403,
            )
            await response(scope, receive, send)
            return

        origin: str | None = None
        if len(origins) == 1:
            origin = origins[0]
            if not _match_host_or_origin(origin, self._http_config.allowed_origins):
                response = JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32003, "message": "Forbidden: disallowed Origin header"},
                    },
                    status_code=403,
                )
                await response(scope, receive, send)
                return

        # 2. Enforce strict Host validation on /mcp for all methods and handle CORS preflight.
        if is_mcp:
            hosts = _extract_header_values(raw_headers, b"host")
            if len(hosts) > 1:
                await Response("Invalid Host header", status_code=421)(scope, receive, send)
                return

            host = hosts[0] if hosts else ""
            if not _match_host_or_origin(host, self._http_config.allowed_hosts):
                await Response("Invalid Host header", status_code=421)(scope, receive, send)
                return

            if method == "OPTIONS":
                preflight_headers: dict[str, str] = {
                    "Access-Control-Allow-Methods": _CORS_ALLOW_METHODS,
                    "Access-Control-Allow-Headers": _CORS_ALLOW_HEADERS,
                    "Access-Control-Expose-Headers": _CORS_EXPOSE_HEADERS,
                    "Access-Control-Max-Age": "600",
                }
                if origin is not None:
                    preflight_headers["Access-Control-Allow-Origin"] = origin
                    preflight_headers["Vary"] = "Origin"
                await Response(status_code=204, headers=preflight_headers)(scope, receive, send)
                return

            # 3. Validate static Bearer token on /mcp when configured.
            expected_token = self._http_config.http_token
            if expected_token:
                provided = _extract_bearer_token(raw_headers)
                if not verify_bearer_token(provided, expected_token):
                    unauth_headers: dict[str, str] = {"WWW-Authenticate": "Bearer"}
                    if origin is not None:
                        unauth_headers["Access-Control-Allow-Origin"] = origin
                        unauth_headers["Access-Control-Expose-Headers"] = _CORS_EXPOSE_HEADERS
                        unauth_headers["Vary"] = "Origin"
                    response = JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32001, "message": "Unauthorized"},
                        },
                        status_code=401,
                        headers=unauth_headers,
                    )
                    await response(scope, receive, send)
                    return

        if not (is_mcp and origin is not None):
            await self.app(scope, receive, send)
            return

        # 4. Attach CORS headers to /mcp responses for allowed browser origins.
        allowed_origin_bytes = origin.encode("latin-1")
        expose_bytes = _CORS_EXPOSE_HEADERS.encode("ascii")

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                existing = {k.lower() for k, _ in headers}
                if b"access-control-allow-origin" not in existing:
                    headers.append((b"access-control-allow-origin", allowed_origin_bytes))
                if b"access-control-expose-headers" not in existing:
                    headers.append((b"access-control-expose-headers", expose_bytes))
                vary_found = False
                for idx, (k, v) in enumerate(headers):
                    if k.lower() == b"vary":
                        tokens = [item.strip().lower() for item in v.decode("latin-1").split(",")]
                        if "origin" not in tokens:
                            headers[idx] = (k, v + b", Origin")
                        vary_found = True
                        break
                if not vary_found:
                    headers.append((b"vary", b"Origin"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cors)


async def _healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def create_http_app(mcp_server: MCPServer[Any], http_config: HttpConfig) -> Starlette:
    """Create the hardened Streamable HTTP Starlette app for gramgrep."""
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(http_config.allowed_hosts),
        allowed_origins=list(http_config.allowed_origins),
    )
    app = mcp_server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=transport_security,
        host=http_config.host,
    )
    app.add_route(HEALTHZ_PATH, _healthz, methods=["GET"])
    app.add_middleware(HttpGuardMiddleware, http_config=http_config, mcp_path=MCP_PATH)
    return app
