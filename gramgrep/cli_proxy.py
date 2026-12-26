"""Connect a stdio-only client to the configured local HTTP server through the MCP SDK."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server

from gramgrep.config import load_config


async def _bridge(url: str, token: str) -> None:
    async with (
        httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(30, read=None),
            trust_env=False,
        ) as http,
        streamable_http_client(url, http_client=http) as (remote_input, remote_output),
        stdio_server() as (local_input, local_output),
        anyio.create_task_group() as tasks,
    ):

        async def forward(source: Any, destination: Any) -> None:
            async with destination:
                async for message in source:
                    if isinstance(message, Exception):
                        raise message
                    await destination.send(message)
                tasks.cancel_scope.cancel()

        tasks.start_soon(forward, local_input, remote_output)
        tasks.start_soon(forward, remote_input, local_output)


def proxy_target(env_file: Path) -> tuple[str, str]:
    # Only send the secret to the loopback port specified in this file. Ignore client overrides.
    config = load_config(env_file=env_file, environ={}).http
    if not config.http_token or not 1 <= config.port <= 65535:
        raise ValueError("Missing server token or invalid port")
    host = {"localhost": "localhost", "127.0.0.1": "127.0.0.1", "::1": "[::1]"}.get(config.host.lower())
    if not host:
        raise ValueError("Expected a loopback HTTP server")
    return f"http://{host}:{config.port}/mcp", config.http_token


def run_proxy_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="gramgrep proxy", description=__doc__, allow_abbrev=False)
    parser.add_argument("--env-file", type=Path, required=True)
    env_file = parser.parse_args(argv).env_file
    if not env_file.is_file():
        raise SystemExit("Missing gramgrep environment file.")
    try:
        asyncio.run(_bridge(*proxy_target(env_file)))
    except Exception:
        raise SystemExit(
            "Cannot reach the authenticated gramgrep server. Check that it is running."
        ) from None
