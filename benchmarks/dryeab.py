"""dryeab/mcp-telegram: the registered get_messages tool, with offline Telethon reads."""

from unittest.mock import patch

from mcp_telegram.server import mcp, tg
from telethon.tl.types import Message


async def measure(
    chats: dict[int, list[Message]], limit: int
) -> tuple[list[dict], list[tuple[str, dict, list[str]]]]:
    class Client:
        async def get_entity(self, chat_id):
            return chats[chat_id][0].chat

        async def iter_messages(self, entity, *, offset_date):
            for message in chats[entity.id]:
                if message.date < offset_date:
                    yield message

    tools = [tool.model_dump(by_alias=True, exclude_none=True) for tool in await mcp.list_tools()]
    schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "get_messages")
    default_limit = schema["properties"]["limit"]["default"]
    calls = []
    with patch.object(tg, "_client", Client()):
        for chat_id in chats:
            args: dict = {"entity": str(chat_id)}
            if limit != default_limit:
                args["limit"] = limit
            blocks = await mcp.call_tool("get_messages", args)
            calls.append(("get_messages", args, [block.text for block in blocks]))
    return tools, calls
