"""One fixed Telegram history shared by all benchmark environments."""

import asyncio
import importlib
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from telethon.tl import types


def inbox():
    chats = {}
    blocks = Path(__file__).with_name("inbox.txt").read_text(encoding="utf-8").strip().split("\n\n")
    for index, block in enumerate(blocks):
        name, *lines = block.splitlines()
        user = types.User(id=810000001 + index, first_name=name, username=f"{name.lower()}_demo")
        peer = types.PeerUser(user.id)
        messages = []
        for n, line in enumerate(lines):
            offset = n * len(blocks) + index
            msg = types.Message(
                id=610001 + offset,
                date=datetime(2026, 6, 1, 8, tzinfo=UTC) + timedelta(minutes=offset),
                peer_id=peer,
                from_id=peer,
                message=line,
                out=False,
            )
            msg._sender = msg._chat = user
            msg.text = line
            messages.append(msg)
        chats[user.id] = messages[::-1]
    return chats


def verify(adapter, chats, limit, calls):
    """Compare the actual (chat ID, message ID, body) triples, independent of order."""
    expected = sorted((uid, m.id, m.message) for uid, msgs in chats.items() for m in msgs[:limit])
    found = []
    for _, args, blocks in calls:
        (text,) = blocks
        if adapter in ("local", "full"):
            data = json.loads(text)["data"]
            assert not data["errors"]
            groups = data["results"].values() if adapter == "local" else data["chats"]
            for group in groups:
                found.extend((group["chat_id"], m["id"], m["text"]) for m in group["messages"])
        elif adapter == "chigwell":
            for line in text.splitlines():
                match = re.fullmatch(r"ID: (\d+) \| .*? \| Message: (.*)", line)
                assert match, line
                found.append((args["chat_id"], int(match[1]), match[2]))
        elif adapter == "dryeab":
            for m in json.loads(text)["messages"]:
                found.append((int(args["entity"]), m["message_id"], m["message"]))
        elif adapter == "fast":
            for m in json.loads(text)["messages"]:
                found.append((int(args["chat_id"]), m["id"], m["text"]))
    assert len(expected) == len(chats) * limit and sorted(found) == expected, (adapter, found, expected)


if __name__ == "__main__":
    adapter, count, limit = sys.argv[1:]
    chats = dict(list(inbox().items())[: int(count)])
    if adapter == "full":
        from local import measure

        task = measure(chats, int(limit), project=False)
    else:
        task = importlib.import_module(adapter).measure(chats, int(limit))
    tools, calls = asyncio.run(task)
    verify(adapter, chats, int(limit), calls)
    Path("trace.json").write_text(json.dumps({"tools": tools, "calls": calls}, ensure_ascii=False))
