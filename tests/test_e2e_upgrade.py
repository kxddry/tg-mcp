"""Exercise opt-in tools and security boundaries through a stateless MCP HTTP session."""

from dataclasses import replace

import httpx
from telethon.tl import functions

from gramgrep.config import WebhookSettings
from gramgrep.server import build_server
from gramgrep.transport import create_http_app
from tests.test_e2e_server import (
    BASE_URL,
    MCP_HEADERS,
    RealisticFakeTelegramClient,
    call_tool_json,
    make_e2e_config,
    read_audit_lines,
    wait_for_boot_sync,
)


async def test_alias_pin_unread_and_watch_lifecycle(tmp_path):
    cfg, _, audit = make_e2e_config(tmp_path, exposed_spec="read-only+triage,message_action,watch")
    cfg = replace(cfg, webhooks=WebhookSettings(tmp_path / "watches.sqlite3"))
    requests = []

    class Client(RealisticFakeTelegramClient):
        def __init__(self, account):
            super().__init__(account)
            self.alice.access_hash = 123456

        async def __call__(self, request):
            if isinstance(
                request,
                (functions.messages.UpdatePinnedMessageRequest, functions.messages.MarkDialogUnreadRequest),
            ):
                assert bytes(request)
                requests.append(request)
                return True
            return await super().__call__(request)

    server, ctx = build_server(cfg, client_factory=Client)
    app = create_http_app(server, cfg.http)
    async with app.router.lifespan_context(app):
        await wait_for_boot_sync(ctx)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as http:
            # Direct calls must honor the same schema even before tools/list.
            response = await http.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "triage",
                        "arguments": {"action": "mark_read", "chat": 2001, "maxId": 7},
                    },
                },
                headers=MCP_HEADERS,
            )
            assert response.json()["result"]["isError"]
            assert not requests and not read_audit_lines(audit)

            async def call(tool, **args):
                result = await call_tool_json(http, tool, args)
                assert result["ok"], result
                return result["data"]

            assert (await call("triage", action="set_alias", chat=2001, alias="Команда"))[
                "alias"
            ] == "Команда"
            info = await call("media", action="info", chat="команда", msg_ids=[102])
            assert info["items"][0]["msg_id"] == 102
            pin = await call("message_action", action="pin", chat="КоМаНдА", msg_id=102)
            assert pin["chat_id"] == 2001 and pin["pinned"]
            assert (await call("triage", action="unread_mark", chat=2001))["enabled"]
            assert len(requests) == 2
            assert requests[0].peer.user_id == requests[1].peer.peer.user_id == 2001
            assert requests[0].id == 102 and requests[1].unread

            watch = (
                await call(
                    "watch",
                    action="create",
                    chat=2001,
                    account="main",
                    webhook_url="http://127.0.0.1:4123/hidden-path",
                    secret="private-key",
                )
            )["watch"]
            listed = await call("watch", account="main")
            assert [w["id"] for w in listed["watches"]] == [watch["id"]]
            assert "private-key" not in str(listed) and "hidden-path" not in str(listed)
            assert (await call("watch", action="delete", watch_id=watch["id"]))["deleted"]
            assert not (await call("watch"))["watches"]
            state = await call(
                "sql",
                sql="""
                SELECT p.alias,c.unread_mark,m.is_pinned FROM chats c
                JOIN contacts p ON p.account=c.account AND p.user_id=c.chat_id
                JOIN messages m USING(account, chat_id)
                WHERE c.account='main' AND c.chat_id=2001 AND m.msg_id=102
            """,
            )
            assert state["rows"] == [["Команда", 1, 1]]

    records = read_audit_lines(audit)
    assert [(r["action"], r["ok"]) for r in records] == [
        (action, ok)
        for action in ("set_alias", "pin", "unread_mark", "create", "delete")
        for ok in (None, True)
    ]
    assert "private-key" not in str(records) and "hidden-path" not in str(records)
