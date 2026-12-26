"""Talk to a separate MCP process over real pipes, with an offline Telegram account."""

import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client

from gramgrep.config import READ_TOOLS
from gramgrep.server import build_server
from tests.test_e2e_server import RealisticFakeTelegramClient, make_e2e_config


async def test_stdio_round_trip(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tests.test_stdio", str(tmp_path / "Данные #1")],
        cwd=Path(__file__).resolve().parents[1],
    )
    async with (
        asyncio.timeout(30),
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        assert {tool.name for tool in (await session.list_tools()).tools} == READ_TOOLS
        health = await session.call_tool("health", {})
        assert json.loads(health.content[0].text)["data"]["process"]["rss_mb"] > 0
        result = await session.call_tool("messages", {"chat": 2001, "limit": 1})
        assert json.loads(result.content[0].text)["data"]["messages"]
        result = await session.call_tool("sql", {"sql": "SELECT 'Привет' AS greeting"})
        assert json.loads(result.content[0].text)["data"]["rows"] == [["Привет"]]


if __name__ == "__main__":
    config, _, _ = make_e2e_config(Path(sys.argv[1]), exposed_spec="read-only")
    server, _ = build_server(config, client_factory=RealisticFakeTelegramClient, start_syncer=False)
    asyncio.run(server.run_stdio_async())
