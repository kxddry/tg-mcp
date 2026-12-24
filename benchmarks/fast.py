"""Use fast-mcp-telegram's stdio tools without starting its session or telemetry tasks."""

from unittest.mock import patch

from fastmcp import Client, FastMCP
from src.client import connection
from src.config.server_config import ServerConfig, set_config
from src.server_components.tools_register import register_tools
from telethon.tl.types import Message, User


async def measure(
    chats: dict[int, list[Message]], limit: int
) -> tuple[list[dict], list[tuple[str, dict, list[str]]]]:
    class Telegram:
        def is_connected(self):
            return True

        async def get_me(self):
            return User(id=1, premium=False)

        async def get_entity(self, peer):
            return chats[peer][0].chat

        async def iter_messages(self, entity, **kwargs):
            for message in chats[entity.id]:
                yield message

    set_config(ServerConfig(_cli_parse_args=False, _env_file=None, session_dir="."))
    server = FastMCP("Telegram MCP Server")
    register_tools(server)
    calls = []
    with patch.object(connection, "_get_client_by_token", return_value=Telegram()):
        async with Client(server) as client:
            tools = [t.model_dump(by_alias=True, exclude_none=True) for t in await client.list_tools()]
            for peer in chats:
                args = {"chat_id": str(peer), "limit": limit}
                result = await client.call_tool_mcp("get_messages", args)
                if result.isError:
                    raise RuntimeError(result.content)
                calls.append(("get_messages", args, [block.text for block in result.content]))
    return tools, calls
