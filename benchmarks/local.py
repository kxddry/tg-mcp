"""Use the project's read-only MCP server with its test Telegram client."""

from tests.test_tools import FakePool, FakeTelegramClient
from gramgrep.config import load_config
from gramgrep.server import build_server


async def measure(chats, limit, *, project=True):
    cfg = load_config(
        environ={
            "TELEGRAM_API_ID": "1",
            "TELEGRAM_API_HASH": "demo",
            "TELEGRAM_SESSION_NAME_PERSONAL": "personal",
        }
    )
    server, ctx = build_server(cfg)
    client = FakeTelegramClient()
    ctx.pool = FakePool(client, cfg.default_account)
    try:
        for uid, messages in chats.items():
            client.entities[uid] = messages[0].sender
            client.messages_by_chat[uid] = messages
        tools = [t.model_dump(by_alias=True, exclude_none=True) for t in await server.list_tools()]
        if project:
            name = "batch"
            args = {
                "steps": [
                    {
                        "id": str(uid),
                        "tool": "messages",
                        "args": {"chat": uid, "limit": limit},
                        "select": ["id", "text"],
                    }
                    for uid in chats
                ]
            }
        else:
            name, args = "messages", {"chats": list(chats), "limit": limit}

        result = await server.call_tool(name, args)
        return tools, [(name, args, [block.text for block in result.content])]
    finally:
        ctx.mirror.close()
