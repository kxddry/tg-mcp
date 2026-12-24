"""chigwell/telegram-mcp · single account, default tool exposure."""

import os
from unittest.mock import patch

from telethon.tl.functions.help import GetNearestDcRequest
from telethon.tl.types import Message


async def measure(
    chats: dict[int, list[Message]], limit: int
) -> tuple[list[dict], list[tuple[str, dict, list[str]]]]:
    # Import registers the tools and constructs an unconnected client.
    with patch.dict(
        os.environ,
        PYTHON_DOTENV_DISABLED="1",
        TELEGRAM_API_ID="1",
        TELEGRAM_API_HASH="demo",
        TELEGRAM_SESSION_NAME=":memory:",
    ):
        from telegram_mcp import runtime
        from telegram_mcp.server import mcp

    class Telegram:
        def is_connected(self):
            return True

        async def __call__(self, request):
            assert isinstance(request, GetNearestDcRequest)  # Connection probe.

        async def get_entity(self, peer):
            return chats[peer][0].chat

        async def get_messages(self, entity, *, limit, add_offset):
            return chats[entity.id][add_offset : add_offset + limit]

    calls = []
    with patch.dict(runtime.clients, {"default": Telegram()}, clear=True):
        tools = [tool.model_dump(by_alias=True, exclude_none=True) for tool in await mcp.list_tools()]
        # get_messages_after_batch needs a checkpoint per chat. Here only the chat IDs are known.
        for peer in chats:
            args = {"chat_id": peer, "page_size": limit}
            content, _ = await mcp.call_tool("get_messages", args)
            calls.append(("get_messages", args, [block.text for block in content]))
    return tools, calls
