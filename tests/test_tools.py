"""Integration tests for the Telegram tool registry, serializers and request handlers."""

from __future__ import annotations

import asyncio
import io
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server import MCPServer
from mcp.types import ImageContent, TextContent
from PIL import Image as PILImage
from telethon import errors as tl_errors
from telethon.tl import functions, types

from gramgrep.audit import AuditLogger
from gramgrep.config import (
    ALL_TOOLS,
    READ_TOOLS,
    AccountConfig,
    AppConfig,
    HttpConfig,
    MirrorConfig,
    SecurityConfig,
    TranscribeConfig,
    parse_exposed_tools,
)
from gramgrep.event_bus import EventBus
from gramgrep.floodgate import FloodGate
from gramgrep.mirror import MirrorStore
from gramgrep.security import ChatAccessPolicy, PathSandbox
from gramgrep.server import TelegramServer
from gramgrep.tools.context import AppContext
from gramgrep.tools.registry import SERVER_INSTRUCTIONS, build_server_instructions, register_tools

# ---------------------------------------------------------------------------
# Helpers: synthetic images, PDFs, fake Telethon client & fake ClientPool
# ---------------------------------------------------------------------------


def make_png_bytes(
    width: int = 1600, height: int = 900, color: tuple[int, int, int] = (40, 120, 200)
) -> bytes:
    img = PILImage.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_simple_pdf_bytes(text: str = "Hello Telegram PDF Report") -> bytes:
    """Build a minimal valid 1-page PDF containing readable text (parseable by pypdf)."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return bytes(out)


class FakeSyncer:
    def status(self) -> dict[str, Any]:
        return {"running": True, "bootstrapped": True, "synced_chats": 3}


class FakeTelegramClient:
    """Programmable async fake matching Telethon TelegramClient surface used by all 10 tools."""

    def __init__(self) -> None:
        self.me = types.User(
            id=999,
            first_name="Ivan",
            last_name="Owner",
            username="ivan_owner",
            phone="79001112233",
            premium=True,
            status=types.UserStatusOnline(expires=datetime.now(UTC) + timedelta(minutes=5)),
        )
        self.entities: dict[Any, Any] = {}
        self.dialogs: list[Any] = []
        self.messages_by_chat: dict[int, list[Any]] = {}
        self.scheduled_by_chat: dict[int, list[Any]] = {}
        self.participants_by_chat: dict[int, list[Any]] = {}
        self.admins_by_chat: dict[int, list[Any]] = {}
        self.banned_by_chat: dict[int, list[Any]] = {}
        self.topics_by_chat: dict[int, list[Any]] = {}
        self.folders: list[Any] = []
        self.contacts: list[Any] = []
        self.common_chats: list[Any] = []
        self.profile_photos: dict[int, list[Any]] = {}
        self.stories_active: dict[int, list[Any]] = {}
        self.stories_pinned: dict[int, list[Any]] = {}
        self.stories_archive: dict[int, list[Any]] = {}
        self.stories_feed: list[Any] = []
        self.stories_by_id: dict[tuple[int, int], Any] = {}
        self.drafts: list[Any] = []
        self.media_bytes: dict[Any, bytes] = {}
        self.thumb_bytes: dict[Any, bytes] = {}
        self.public_chat_results: tuple[list[Any], list[Any]] = ([], [])
        self.public_posts_flood: Any = types.SearchPostsFlood(
            total_daily=10, remains=5, stars_amount=10, query_is_free=False, wait_till=None
        )
        self.public_posts_response: Any = None
        self.public_posts_error: Exception | None = None
        self.full_users: dict[int, Any] = {}
        self.full_channels: dict[int, Any] = {}
        self.peer_dialogs: dict[int, Any] = {}
        self.peer_dialog_messages: list[Any] = []
        self.topic_messages_by_chat: dict[int, list[Any]] = {}
        self.topic_users_by_chat: dict[int, list[Any]] = {}
        self.stats_response: Any = None
        self.msg_stats_response: Any = None
        self.read_participants: list[Any] = []

        # Call recording
        self.calls: list[tuple[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.sent_reactions: list[Any] = []
        self.saved_drafts: list[Any] = []
        self._next_msg_id = 5000

    async def get_me(self) -> Any:
        self.calls.append(("get_me", None))
        return self.me

    async def iter_dialogs(
        self,
        limit: int | None = None,
        *,
        archived: bool | None = None,
        offset_date: datetime | None = None,
        offset_id: int = 0,
        **kwargs: Any,
    ):
        self.calls.append(
            (
                "iter_dialogs",
                {
                    "limit": limit,
                    "archived": archived,
                    "offset_date": offset_date,
                    "offset_id": offset_id,
                },
            )
        )
        count = 0
        for d in self.dialogs:
            d_arch = bool(getattr(d, "archived", False) or getattr(d, "is_archived", False))
            inner = getattr(d, "dialog", None)
            if inner is not None and getattr(inner, "folder_id", None) is not None:
                d_arch = int(inner.folder_id) == 1
            elif getattr(d, "folder_id", None) is not None:
                d_arch = int(d.folder_id) == 1
            if archived is not None and d_arch != bool(archived):
                continue
            if offset_date is not None or offset_id:
                d_msg = getattr(d, "message", None)
                d_dt = getattr(d_msg, "date", None) if d_msg is not None else getattr(d, "date", None)
                d_mid = (
                    getattr(d_msg, "id", 0)
                    if d_msg is not None
                    else (getattr(inner, "top_message", 0) if inner is not None else 0)
                )
                if offset_date is not None and d_dt is not None:
                    if d_dt > offset_date:
                        continue
                    if d_dt == offset_date and offset_id and d_mid >= offset_id:
                        continue
                elif offset_id and d_mid >= offset_id:
                    continue
            if limit is not None and count >= limit:
                break
            count += 1
            yield d

    async def iter_messages(
        self,
        entity: Any,
        limit: int | None = None,
        *,
        min_id: int = 0,
        max_id: int = 0,
        search: str | None = None,
        filter: Any = None,
        reply_to: int | None = None,
        from_user: Any = None,
        scheduled: bool = False,
        reverse: bool = False,
        offset_date: datetime | None = None,
        **kwargs: Any,
    ):
        self.calls.append(
            (
                "iter_messages",
                {
                    "entity": entity,
                    "limit": limit,
                    "min_id": min_id,
                    "max_id": max_id,
                    "search": search,
                    "filter": filter,
                    "reply_to": reply_to,
                    "from_user": from_user,
                    "scheduled": scheduled,
                    "reverse": reverse,
                    "offset_date": offset_date,
                },
            )
        )
        if entity is None:
            pool: list[Any] = []
            for msgs in self.messages_by_chat.values():
                pool.extend(msgs)
        else:
            cid = _fake_eid(entity)
            pool = list(
                self.scheduled_by_chat.get(cid, []) if scheduled else self.messages_by_chat.get(cid, [])
            )

        from_uid = _fake_eid(from_user) if from_user is not None else None
        # Default newest-first unless reverse=True
        pool.sort(key=lambda m: m.id, reverse=not reverse)
        yielded = 0
        for m in pool:
            if min_id and m.id <= min_id:
                continue
            if max_id and m.id >= max_id:
                continue
            if reply_to is not None:
                rt = getattr(m, "reply_to", None)
                m_top = getattr(rt, "reply_to_top_id", None)
                if m_top is None and getattr(rt, "forum_topic", False):
                    m_top = getattr(rt, "reply_to_msg_id", None)
                if m_top is None:
                    m_top = getattr(m, "topic_id", None)
                if m_top != reply_to and getattr(m, "id", None) != reply_to:
                    continue
            if from_uid is not None:
                msid = getattr(m, "sender_id", None)
                if msid is None and getattr(m, "sender", None) is not None:
                    msid = _fake_eid(m.sender)
                if msid != from_uid:
                    continue
            if search:
                txt = (getattr(m, "raw_text", None) or getattr(m, "message", None) or "").lower()
                if search.lower() not in txt:
                    continue
            if filter is not None:
                fcls = filter if isinstance(filter, type) else type(filter)
                from gramgrep.tools.serializers import extract_links as _el
                from gramgrep.tools.serializers import media_kind as _mk

                if fcls is types.InputMessagesFilterPhotos and _mk(getattr(m, "media", None)) != "photo":
                    continue
                if fcls is types.InputMessagesFilterDocument and _mk(getattr(m, "media", None)) != "document":
                    continue
                if fcls is types.InputMessagesFilterPinned and not bool(getattr(m, "pinned", False)):
                    continue
                if fcls is types.InputMessagesFilterRoundVoice and _mk(getattr(m, "media", None)) not in {
                    "voice",
                    "video_note",
                }:
                    continue
                if fcls is types.InputMessagesFilterUrl and not _el(m):
                    continue
                if fcls is types.InputMessagesFilterPhoneCalls and not isinstance(
                    getattr(m, "action", None), types.MessageActionPhoneCall
                ):
                    continue
            if offset_date is not None and getattr(m, "date", None) is not None:
                if reverse:
                    if m.date < offset_date:
                        continue
                elif m.date > offset_date:
                    continue
            if limit is not None and yielded >= limit:
                break
            yielded += 1
            yield m

    async def get_messages(self, entity: Any, ids: int | list[int] | None = None, **kwargs: Any) -> Any:
        self.calls.append(("get_messages", {"entity": entity, "ids": ids}))
        cid = _fake_eid(entity)
        by_id = {m.id: m for m in self.messages_by_chat.get(cid, [])}
        if isinstance(ids, list):
            return [by_id.get(i) for i in ids]
        if isinstance(ids, int):
            return by_id.get(ids)
        return list(by_id.values())

    async def iter_participants(
        self, entity: Any, limit: int | None = None, *, filter: Any = None, **kwargs: Any
    ):
        cid = _fake_eid(entity)
        if filter is types.ChannelParticipantsAdmins:
            items = self.admins_by_chat.get(cid, [])
        elif filter is types.ChannelParticipantsKicked:
            items = self.banned_by_chat.get(cid, [])
        else:
            items = self.participants_by_chat.get(cid, [])
        for u in items[:limit]:
            yield u

    async def get_profile_photos(self, entity: Any, limit: int | None = None, **kwargs: Any) -> Any:
        self.calls.append(("get_profile_photos", {"entity": entity, "limit": limit}))
        cid = _fake_eid(entity)
        photos = self.profile_photos.get(cid, [])

        class _PhotoList(list):
            total: int

        res = _PhotoList(photos[:limit] if limit is not None else photos)
        res.total = len(photos)
        return res

    async def download_media(self, target: Any, file: Any = None, *, thumb: Any = None, **kwargs: Any) -> Any:
        self.calls.append(("download_media", {"target": target, "file": file, "thumb": thumb}))
        key = getattr(target, "id", id(target))
        if thumb is not None and key in self.thumb_bytes:
            raw = self.thumb_bytes[key]
        else:
            raw = self.media_bytes.get(key)
        if raw is None:
            return None
        if file is bytes:
            return raw
        if isinstance(file, (str, Path)):
            p = Path(file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            return str(p)
        return raw

    async def send_message(self, entity: Any, message: str = "", **kwargs: Any) -> Any:
        self._next_msg_id += 1
        rec = {"entity": entity, "message": message, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_msg_id, date=datetime(2026, 12, 14, 12, 0, tzinfo=UTC))

    async def send_file(self, entity: Any, file: str, **kwargs: Any) -> Any:
        self._next_msg_id += 1
        rec = {"entity": entity, "file": file, **kwargs}
        self.sent_files.append(rec)
        return SimpleNamespace(id=self._next_msg_id, date=datetime(2026, 12, 14, 12, 5, tzinfo=UTC))

    async def __call__(self, req: Any) -> Any:
        self.calls.append(("tl", req))
        if isinstance(req, functions.messages.GetDialogFiltersRequest):
            return SimpleNamespace(filters=self.folders)
        if isinstance(req, functions.users.GetFullUserRequest):
            uid = _fake_eid(req.id)
            return self.full_users.get(uid) or SimpleNamespace(
                full_user=SimpleNamespace(
                    about="", common_chats_count=0, bot_info=None, personal_channel_id=None, stories=None
                ),
                users=[req.id],
            )
        if isinstance(req, functions.channels.GetFullChannelRequest):
            cid = _fake_eid(req.channel)
            return self.full_channels.get(cid) or SimpleNamespace(
                full_chat=SimpleNamespace(
                    about="Channel bio",
                    participants_count=42,
                    online_count=7,
                    linked_chat_id=None,
                    slowmode_seconds=0,
                )
            )
        if isinstance(req, functions.messages.GetPeerDialogsRequest):
            dlgs: list[Any] = []
            chats_out: list[Any] = []
            users_out: list[Any] = []
            msgs_out: list[Any] = list(self.peer_dialog_messages)
            for dp in getattr(req, "peers", None) or []:
                raw_p = getattr(dp, "peer", dp)
                pid = self.me.id if isinstance(raw_p, types.InputPeerSelf) else _fake_eid(raw_p)
                if pid in self.peer_dialogs:
                    dlgs.append(self.peer_dialogs[pid])
                    ent = self.entities.get(pid)
                    if isinstance(ent, types.User):
                        users_out.append(ent)
                    elif ent is not None:
                        chats_out.append(ent)
            return SimpleNamespace(dialogs=dlgs, messages=msgs_out, chats=chats_out, users=users_out)
        if isinstance(req, functions.messages.GetForumTopicsRequest):
            cid = _fake_eid(req.peer)
            return SimpleNamespace(
                topics=self.topics_by_chat.get(cid, []),
                messages=self.topic_messages_by_chat.get(cid, []),
                users=self.topic_users_by_chat.get(cid, []),
                chats=[],
            )
        if isinstance(req, functions.messages.GetAllDraftsRequest):
            return SimpleNamespace(updates=self.drafts, chats=[], users=[])
        if isinstance(req, functions.messages.SaveDraftRequest):
            self.saved_drafts.append(req)
            return True
        if isinstance(req, functions.messages.SendReactionRequest):
            self.sent_reactions.append(req)
            return SimpleNamespace(updates=[])
        if isinstance(req, functions.messages.SearchGlobalRequest):
            hits = [msg async for msg in self.iter_messages(None, search=req.q)]
            if req.offset_id:
                hit = next((i for i, msg in enumerate(hits) if msg.id == req.offset_id), len(hits))
                hits = hits[hit + 1 :]
            return SimpleNamespace(messages=hits[: req.limit], count=len(hits), users=[], chats=[])
        if isinstance(req, functions.contacts.SearchRequest):
            chats, users = self.public_chat_results
            return SimpleNamespace(chats=chats, users=users)
        if isinstance(req, functions.channels.CheckSearchPostsFloodRequest):
            if self.public_posts_error is not None:
                raise self.public_posts_error
            return self.public_posts_flood
        if isinstance(req, functions.channels.SearchPostsRequest):
            if self.public_posts_error is not None:
                raise self.public_posts_error
            return self.public_posts_response
        if isinstance(req, functions.contacts.GetContactsRequest):
            return SimpleNamespace(users=self.contacts)
        if isinstance(req, functions.messages.GetCommonChatsRequest):
            return SimpleNamespace(chats=self.common_chats)
        if isinstance(req, functions.stories.GetPeerStoriesRequest):
            cid = _fake_eid(req.peer)
            return SimpleNamespace(stories=SimpleNamespace(stories=self.stories_active.get(cid, [])))
        if isinstance(req, functions.stories.GetPinnedStoriesRequest):
            cid = _fake_eid(req.peer)
            return SimpleNamespace(stories=self.stories_pinned.get(cid, []))
        if isinstance(req, functions.stories.GetStoriesArchiveRequest):
            cid = _fake_eid(req.peer)
            return SimpleNamespace(stories=self.stories_archive.get(cid, []))
        if isinstance(req, functions.stories.GetAllStoriesRequest):
            return SimpleNamespace(peer_stories=self.stories_feed, users=[self.me] + self.contacts, chats=[])
        if isinstance(req, functions.stories.GetStoriesByIDRequest):
            cid = _fake_eid(req.peer)
            found = [self.stories_by_id[(cid, sid)] for sid in req.id if (cid, sid) in self.stories_by_id]
            return SimpleNamespace(stories=found)
        if isinstance(
            req, (functions.stats.GetBroadcastStatsRequest, functions.stats.GetMegagroupStatsRequest)
        ):
            return self.stats_response
        if isinstance(req, functions.stats.GetMessageStatsRequest):
            return self.msg_stats_response
        if isinstance(req, functions.messages.GetMessageReadParticipantsRequest):
            return self.read_participants
        raise AssertionError(f"Unexpected TL request: {req!r}")


def _fake_eid(obj: Any) -> int:
    from gramgrep.tools.serializers import entity_id

    eid = entity_id(obj)
    assert eid is not None
    return eid


class FakePool:
    def __init__(self, client: FakeTelegramClient, label: str = "main") -> None:
        self.client = client
        self.label = label

    def resolve_account_label(self, account: str | None) -> str:
        return account or self.label

    async def ensure_connected(self, account: str | None = None) -> tuple[str, FakeTelegramClient, Any]:
        return (account or self.label), self.client, SimpleNamespace(connected=True, authorized=True)

    async def resolve_peer(
        self,
        client: FakeTelegramClient,
        account: str,
        chat: int | str,
        *,
        alias_lookup: Any = None,
    ) -> Any:
        if isinstance(chat, str) and alias_lookup is not None:
            alias_uid = alias_lookup(account, chat)
            if alias_uid is not None and alias_uid in client.entities:
                return client.entities[alias_uid]
        if chat in client.entities:
            return client.entities[chat]
        if isinstance(chat, str):
            norm = chat.lstrip("@").lower()
            if norm in client.entities:
                return client.entities[norm]
            if chat.lstrip("-").isdigit() and int(chat) in client.entities:
                return client.entities[int(chat)]
        return SimpleNamespace(id=int(chat) if str(chat).lstrip("-").isdigit() else 777, title=str(chat))

    def account_statuses(self) -> list[dict[str, Any]]:
        return [{"account": self.label, "connected": True, "authorized": True, "username": "ivan_owner"}]


def make_env(
    tmp_path: Path,
    *,
    exposed_spec: str = "all",
    allowed_chats: tuple[str, ...] = (),
    allowed_roots: tuple[Path, ...] | None = None,
    transcribe_api_key: str = "",
    tool_timeout_sec: float = 15.0,
    tool_prefix: str = "",
) -> tuple[MCPServer, AppContext, FakeTelegramClient]:
    exposed, allow_dl, allow_send = parse_exposed_tools(exposed_spec, tool_prefix=tool_prefix)
    roots = (tmp_path / "sandbox",) if allowed_roots is None else allowed_roots
    for r in roots:
        r.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "mirror.sqlite3"
    audit_path = tmp_path / "audit.jsonl"

    cfg = AppConfig(
        accounts=(AccountConfig(label="main", api_id=12345, api_hash="abc"),),
        default_account="main",
        security=SecurityConfig(
            exposed_tools=exposed,
            allow_media_download=allow_dl,
            allow_file_send=allow_send,
            allowed_chat_rules=allowed_chats,
            allowed_roots=roots,
            server_roots_only=True,
            download_subdir="downloads",
            audit_log_path=audit_path,
        ),
        transcribe=TranscribeConfig(
            engine="openai",
            api_url="https://stt.example.test/v1",
            api_key=transcribe_api_key,
            model="whisper-1",
        ),
        mirror=MirrorConfig(db_path=db_path),
        http=HttpConfig(),
        tool_prefix=tool_prefix,
        tool_timeout_sec=tool_timeout_sec,
    )
    client = FakeTelegramClient()
    pool = FakePool(client)
    mirror = MirrorStore(db_path)
    bus = EventBus()
    floodgate = FloodGate()
    policy = ChatAccessPolicy(allowed_chats)
    sandbox = PathSandbox(roots, download_subdir="downloads")
    audit = AuditLogger(audit_path)
    ctx = AppContext(
        config=cfg,
        pool=pool,
        mirror=mirror,
        syncer=FakeSyncer(),
        bus=bus,
        floodgate=floodgate,
        policy=policy,
        sandbox=sandbox,
        audit=audit,
    )
    server = TelegramServer("telegram", instructions=build_server_instructions(cfg))
    register_tools(server, ctx)
    return server, ctx, client


async def call_json(server: MCPServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await server.call_tool(name, args)
    assert res.structured_content is None
    assert len(res.content) >= 1
    assert isinstance(res.content[0], TextContent)
    return json.loads(res.content[0].text)


# ---------------------------------------------------------------------------
# 1. Tool Registration, Schema Size & Unhobbling Constraints
# ---------------------------------------------------------------------------


async def test_tool_registration_filtering_and_schema_budget(tmp_path: Path) -> None:
    srv_ro, ctx_ro, _ = make_env(tmp_path / "ro", exposed_spec="read-only")
    tools_ro = {t.name for t in await srv_ro.list_tools()}
    assert tools_ro == set(READ_TOOLS)
    assert "draft" not in tools_ro and "send" not in tools_ro
    ctx_ro.mirror.close()

    srv_draft, ctx_draft, _ = make_env(tmp_path / "dr", exposed_spec="read-only+draft")
    tools_draft = {t.name for t in await srv_draft.list_tools()}
    assert tools_draft == set(READ_TOOLS) | {"draft"}
    assert "send" not in tools_draft
    ctx_draft.mirror.close()

    # Optional TG_TOOL_PREFIX (e.g. "tg_") prefixes registered tools, health output, and instructions.
    srv_pref, ctx_pref, _ = make_env(tmp_path / "pref", exposed_spec="read-only+tg_draft", tool_prefix="tg_")
    tools_pref = {t.name for t in await srv_pref.list_tools()}
    assert tools_pref == {f"tg_{t}" for t in (READ_TOOLS | {"draft"})}
    assert "tg_send" not in tools_pref
    pref_instructions = build_server_instructions(ctx_pref.config)
    assert "`tg_chats`" in pref_instructions
    assert "`tg_health`" in pref_instructions
    pref_health = await call_json(srv_pref, "tg_health", {})
    assert pref_health["ok"] is True
    assert pref_health["data"]["security"]["tool_prefix"] == "tg_"
    assert "tg_draft" in pref_health["data"]["security"]["exposed_tools"]
    ctx_pref.mirror.close()

    srv_all, ctx_all, _ = make_env(tmp_path / "all", exposed_spec="all")
    all_tools = await srv_all.list_tools()
    assert {t.name for t in all_tools} == set(ALL_TOOLS)

    dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in all_tools]
    schema_bytes = len(json.dumps(dumped, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert schema_bytes <= 18 * 1024, f"Tool schema size {schema_bytes} exceeded 18KB budget"

    # Unhobbling checks: concise descriptions, zero ALL-CAPS boosters
    booster_re = re.compile(r"\b(IMPORTANT|CRITICAL|NEVER|MUST)\b")
    assert not booster_re.search(SERVER_INSTRUCTIONS)
    assert len(SERVER_INSTRUCTIONS.strip().splitlines()) <= 18
    for t in all_tools:
        desc = t.description or ""
        assert len(desc.splitlines()) <= 5, f"{t.name} description too long"
        assert not booster_re.search(desc), f"{t.name} contains ALL-CAPS booster"
    ctx_all.mirror.close()


# ---------------------------------------------------------------------------
# 2. tg_sql
# ---------------------------------------------------------------------------


async def test_tg_sql_reads_and_fts_and_allowlist_guard(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path)
    ctx.mirror.upsert_chats("main", [{"chat_id": 100, "chat_type": "user", "title": "Alice"}])
    ctx.mirror.upsert_messages(
        "main",
        [
            {
                "chat_id": 100,
                "msg_id": 1,
                "sender_name": "Alice",
                "text": "Invoice Q4 attached",
                "date_utc": "2026-12-10T10:00:00Z",
            },
            {
                "chat_id": 100,
                "msg_id": 2,
                "sender_name": "Alice",
                "text": "Lunch tomorrow?",
                "date_utc": "2026-12-11T10:00:00Z",
            },
        ],
    )

    out = await call_json(
        srv,
        "sql",
        {
            "sql": "SELECT m.msg_id, m.text FROM messages m JOIN messages_fts f ON m.rowid = f.rowid WHERE messages_fts MATCH ?",
            "params": ["Invoice"],
        },
    )
    assert out["ok"] is True
    assert out["data"]["columns"] == ["msg_id", "text"]
    assert out["data"]["rows"] == [[1, "Invoice Q4 attached"]]
    assert out["meta"]["returned"] == 1
    assert out["meta"]["truncated"] is False

    # Mutating SQL rejected cleanly as structured JSON error
    bad = await call_json(srv, "sql", {"sql": "DELETE FROM messages"})
    assert bad["ok"] is False
    assert bad["error"]["code"]
    ctx.mirror.close()

    # Omitted from registration and refused directly when chat allowlist is active
    from gramgrep.models import CallTimer, GramgrepError
    from gramgrep.tools.read_tools import tg_sql_impl

    srv2, ctx2, _ = make_env(tmp_path / "restricted", allowed_chats=("100",))
    tools_restricted = {t.name for t in await srv2.list_tools()}
    assert "sql" not in tools_restricted
    with pytest.raises(GramgrepError) as exc_sql:
        await tg_sql_impl(ctx2, timer=CallTimer(15.0), sql="SELECT 1")
    assert exc_sql.value.code == "SQL_DISABLED_WITH_CHAT_ALLOWLIST"
    ctx2.mirror.close()


# ---------------------------------------------------------------------------
# 3. tg_chats (filter-after-scan, folders, single chat include sections)
# ---------------------------------------------------------------------------


async def test_tg_chats_filters_after_scanning_and_folders(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

    # First 25 dialogs are muted or read; next 5 are unread & unmuted
    for i in range(1, 26):
        u = types.User(id=i, first_name=f"Muted{i}")
        client.dialogs.append(
            SimpleNamespace(
                id=i,
                entity=u,
                name=f"Muted{i}",
                unread_count=2 if i % 2 == 0 else 0,
                archived=False,
                is_muted=True,
                message=SimpleNamespace(id=i * 10, date=now, out=False, raw_text=f"hi {i}", media=None),
            )
        )
    for i in range(26, 31):
        u = types.User(id=i, first_name=f"Active{i}", contact=True)
        client.dialogs.append(
            SimpleNamespace(
                id=i,
                entity=u,
                name=f"Active{i}",
                unread_count=3,
                archived=False,
                is_muted=False,
                message=SimpleNamespace(id=i * 10, date=now, out=False, raw_text=f"urgent {i}", media=None),
            )
        )

    client.folders = [
        types.DialogFilter(
            id=2,
            title=types.TextWithEntities(text="Work", entities=[]),
            pinned_peers=[],
            include_peers=[types.InputPeerUser(user_id=26, access_hash=0)],
            exclude_peers=[types.InputPeerUser(user_id=27, access_hash=0)],
            contacts=False,
        )
    ]

    res = await call_json(
        srv,
        "chats",
        {"unread_only": True, "unmuted_only": True, "limit": 3, "include_last_message": True},
    )
    assert res["ok"] is True
    assert len(res["data"]["chats"]) == 3
    assert [c["id"] for c in res["data"]["chats"]] == [26, 27, 28]
    assert res["data"]["chats"][0]["last_message"]["text"] == "urgent 26"
    assert res["meta"]["scanned"] == 29  # scanned 25 skipped + 3 kept + 1 extra match to prove truncated
    assert res["meta"]["truncated"] is True

    # Folder listing & filtering
    fres = await call_json(srv, "chats", {"folder": "Work", "include": ["folders"], "limit": 10})
    assert fres["ok"] is True
    assert [c["id"] for c in fres["data"]["chats"]] == [26]
    assert fres["data"]["folders"][0]["title"] == "Work"

    # Mirror was populated
    assert ctx.mirror.stats()["chats"] >= 3
    ctx.mirror.close()


async def test_tg_chats_single_chat_includes_and_topic_scope(tmp_path: Path) -> None:
    chan = types.Channel(
        id=555,
        title="Dev Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="dev_forum",
        megagroup=True,
        forum=True,
    )
    marked_cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{marked_cid}:10",))
    client.entities["dev_forum"] = chan
    client.entities[marked_cid] = chan
    client.topics_by_chat[marked_cid] = [
        SimpleNamespace(
            id=10, title="Allowed Topic", closed=False, pinned=True, unread_count=2, top_message=99, date=None
        ),
        SimpleNamespace(
            id=20,
            title="Secret Topic",
            closed=False,
            pinned=False,
            unread_count=5,
            top_message=101,
            date=None,
        ),
    ]
    client.admins_by_chat[marked_cid] = [types.User(id=1, first_name="Admin", username="adm")]
    client.banned_by_chat[marked_cid] = [types.User(id=2, first_name="Spammer")]
    client.stats_response = SimpleNamespace(
        period=SimpleNamespace(
            min_date=datetime(2026, 12, 1, tzinfo=UTC), max_date=datetime(2026, 12, 14, tzinfo=UTC)
        ),
        members=SimpleNamespace(current=500, previous=480),
        messages=SimpleNamespace(current=1200, previous=900),
    )

    out = await call_json(
        srv,
        "chats",
        {"chat": "@dev_forum", "include": ["full", "topics", "admins", "banned", "stats"]},
    )
    assert out["ok"] is True
    assert out["data"]["about"] == "Channel bio"
    assert [t["id"] for t in out["data"]["topics"]] == [10]  # topic 20 filtered out by policy!
    assert out["data"]["admins"][0]["username"] == "adm"
    assert out["data"]["banned"][0]["name"] == "Spammer"
    assert out["data"]["stats"]["members"]["current"] == 500.0

    # Disallowed chat blocked
    client.entities["other"] = types.User(id=888, first_name="Other", username="other")
    denied = await call_json(srv, "chats", {"chat": "@other"})
    assert denied["ok"] is False
    assert denied["error"]["code"] == "CHAT_ACCESS_DENIED"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 4. tg_messages (filters, buttons, reactions, around_id, topic allowlist)
# ---------------------------------------------------------------------------


async def test_tg_messages_filters_reactions_buttons_and_around(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    chan = types.Channel(
        id=700,
        title="Updates",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="updates_ch",
        broadcast=True,
    )
    cid = _fake_eid(chan)
    client.entities[cid] = chan
    sender = types.User(id=50, first_name="Bot", username="upbot", bot=True)

    markup = types.ReplyInlineMarkup(
        rows=[
            types.KeyboardInlineButtonRow(
                buttons=[
                    types.KeyboardInlineButton(
                        text="Open", type=types.InlineButtonTypeUrl(url="https://example.com")
                    ),
                    types.KeyboardInlineButton(
                        text="Approve", type=types.InlineButtonTypeCallback(data=b"ok:1")
                    ),
                ]
            )
        ]
    )
    reactions = SimpleNamespace(
        results=[
            SimpleNamespace(reaction=types.ReactionEmoji(emoticon="🔥"), count=7, chosen_order=0),
            SimpleNamespace(
                reaction=types.ReactionCustomEmoji(document_id=987654), count=2, chosen_order=None
            ),
        ],
        recent_reactions=[
            types.MessagePeerReaction(
                peer_id=types.PeerUser(50),
                date=datetime(2026, 12, 14, 9, 6, tzinfo=UTC),
                reaction=types.ReactionEmoji(emoticon="🔥"),
                my=True,
                big=True,
            )
        ],
    )
    base_dt = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=i,
            chat_id=cid,
            date=base_dt + timedelta(minutes=i),
            sender=sender,
            sender_id=50,
            out=i == 5,
            raw_text=f"Msg {i} https://t.me/test/{i}",
            entities=[
                types.MessageEntityTextUrl(offset=0, length=3, url=f"https://example.org/{i}"),
                types.MessageEntityCustomEmoji(offset=0, length=1, document_id=12345),
            ],
            reply_to=None,
            media=None,
            views=100 + i,
            forwards=i,
            reactions=reactions,
            reply_markup=markup,
        )
        for i in range(1, 11)
    ]
    client.read_participants = [SimpleNamespace(user_id=77, date=base_dt)]

    res = await call_json(
        srv,
        "messages",
        {
            "chat": cid,
            "around_id": 5,
            "context_size": 1,
            "include": ["reactions", "buttons", "read_by"],
        },
    )
    assert res["ok"] is True
    msgs = res["data"]["messages"]
    assert [m["id"] for m in msgs] == [4, 5, 6]
    m5 = msgs[1]
    assert m5["link"] == "https://t.me/updates_ch/5"
    assert m5["links"] == ["https://example.org/5"]
    assert m5["custom_emojis"][0]["document_id"] == 12345
    assert m5["reactions"][0] == {"emoji": "🔥", "count": 7, "chosen": True}
    assert m5["recent_reactions"] == [
        {"peer_id": 50, "name": "Bot", "emoji": "🔥", "date": "2026-12-14T09:06:00Z", "my": True, "big": True}
    ]
    assert m5["buttons"][0][0] == {"text": "Open", "url": "https://example.com"}
    assert m5["buttons"][0][1] == {"text": "Approve", "callback_data": "ok:1"}
    assert m5["read_by"][0]["user_id"] == 77

    # Check kind="photos" passes InputMessagesFilterPhotos
    await call_json(srv, "messages", {"chat": cid, "kind": "photos", "limit": 5})
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_messages"]
    assert iter_calls[-1]["filter"] is types.InputMessagesFilterPhotos

    # Check kind="files" passes InputMessagesFilterDocument and kind="scheduled" passes scheduled=True
    await call_json(srv, "messages", {"chat": cid, "kind": "files"})
    await call_json(srv, "messages", {"chat": cid, "kind": "scheduled"})
    iter_calls = [c[1] for c in client.calls if c[0] == "iter_messages"]
    assert iter_calls[-2]["filter"] is types.InputMessagesFilterDocument
    assert iter_calls[-1]["scheduled"] is True

    # Normal messages synced into mirror
    assert ctx.mirror.stats()["messages"] == 3
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 5. tg_search (public_posts quota, no-Stars safety, cursor pagination)
# ---------------------------------------------------------------------------


async def test_tg_search_public_posts_quota_no_stars_and_cursor(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)

    # Case 1: check_only=True returns quota without calling SearchPostsRequest
    res = await call_json(srv, "search", {"query": "ai agents", "scope": "public_posts", "check_only": True})
    assert res["ok"] is True
    assert res["data"]["scope"] == "public_posts"
    assert res["data"]["results"] == []
    assert res["data"]["quota"]["remains"] == 5
    assert not any(isinstance(c[1], functions.channels.SearchPostsRequest) for c in client.calls)

    # Case 2: zero free slots -> refuses without spending Stars!
    client.public_posts_flood = types.SearchPostsFlood(
        total_daily=10, remains=0, stars_amount=10, query_is_free=False, wait_till=None
    )
    res_no = await call_json(srv, "search", {"query": "ai agents", "scope": "public_posts"})
    assert res_no["ok"] is True
    assert res_no["data"]["scope"] == "public_posts"
    assert res_no["data"]["reason"] == "no_free_search_slots"
    assert not any(isinstance(c[1], functions.channels.SearchPostsRequest) for c in client.calls)

    # Case 3: free slot available -> searches, returns cursor, never sets allow_paid_stars
    client.public_posts_flood = types.SearchPostsFlood(
        total_daily=10, remains=3, stars_amount=10, query_is_free=False, wait_till=None
    )
    pub_ch = types.Channel(
        id=9001,
        title="AI News",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        username="ainews",
        access_hash=123456789,
        broadcast=True,
    )
    client.public_posts_response = SimpleNamespace(
        messages=[
            SimpleNamespace(
                id=42,
                peer_id=types.PeerChannel(channel_id=9001),
                date=datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
                raw_text="MCP 2.3 released",
                views=500,
                forwards=12,
                out=False,
            )
        ],
        chats=[pub_ch],
        users=[],
        next_rate=1765700000,
    )
    res_ok = await call_json(srv, "search", {"query": "MCP", "scope": "public_posts", "limit": 5})
    assert res_ok["ok"] is True
    assert res_ok["data"]["scope"] == "public_posts"
    assert len(res_ok["data"]["results"]) == 1
    assert res_ok["data"]["results"][0]["link"] == "https://t.me/ainews/42"
    cursor = res_ok["meta"]["next_cursor"]
    assert cursor
    search_reqs = [c[1] for c in client.calls if isinstance(c[1], functions.channels.SearchPostsRequest)]
    assert search_reqs[-1].allow_paid_stars is None

    # Pass cursor back on page 2
    await call_json(srv, "search", {"query": "MCP", "scope": "public_posts", "cursor": cursor})
    search_reqs = [c[1] for c in client.calls if isinstance(c[1], functions.channels.SearchPostsRequest)]
    assert search_reqs[-1].offset_rate == 1765700000
    assert search_reqs[-1].offset_id == 42
    assert search_reqs[-1].offset_peer.channel_id == 9001

    # Case 4: PremiumAccountRequiredError handled cleanly
    client.public_posts_error = tl_errors.PremiumAccountRequiredError(request=None)
    res_prem = await call_json(srv, "search", {"query": "MCP", "scope": "public_posts"})
    assert res_prem["ok"] is True
    assert res_prem["data"]["scope"] == "public_posts"
    assert res_prem["data"]["reason"] == "telegram_premium_required"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 6. tg_people (profile, common_chats, photos, stories, aliases)
# ---------------------------------------------------------------------------


async def test_tg_people_profile_photos_stories_and_aliases(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(
        id=101,
        first_name="Alice",
        last_name="Dev",
        username="alice_dev",
        phone="79005556677",
        premium=True,
        status=types.UserStatusRecently(),
    )
    client.entities["alice_dev"] = alice
    client.entities[101] = alice
    client.contacts = [alice]
    client.full_users[101] = SimpleNamespace(
        full_user=SimpleNamespace(
            about="Building agents",
            common_chats_count=4,
            personal_channel_id=777000,
            bot_info=None,
            stories=SimpleNamespace(max_read_id=88, stories=[]),
        ),
        users=[alice],
    )
    photo0 = types.Photo(
        id=3001,
        access_hash=1,
        file_reference=b"",
        date=datetime(2026, 11, 1, tzinfo=UTC),
        sizes=[types.PhotoSize(type="x", w=640, h=640, size=12345)],
        dc_id=2,
        video_sizes=[],
    )
    client.profile_photos[101] = [photo0]
    client.common_chats = [
        types.Channel(id=800, title="Shared Group", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)
    ]
    story1 = types.StoryItem(
        id=71,
        date=datetime(2026, 12, 14, 6, 0, tzinfo=UTC),
        expire_date=datetime(2026, 12, 15, 6, 0, tzinfo=UTC),
        media=types.MessageMediaPhoto(),
        caption="Morning coffee",
        pinned=True,
        edited=False,
        views=types.StoryViews(views_count=120, forwards_count=3),
    )
    client.stories_active[101] = [story1]
    client.stories_feed = [SimpleNamespace(peer=types.PeerUser(user_id=101), stories=[story1])]
    ctx.mirror.set_alias("main", 101, "designer", username="alice_dev", first_name="Alice")

    # Profile
    prof = await call_json(srv, "people", {"action": "profile", "query": "@alice_dev"})
    assert prof["ok"] is True
    assert prof["data"]["status"] == "recently"
    assert prof["data"]["about"] == "Building agents"
    assert prof["data"]["personal_channel_id"] == -1000000777000
    assert prof["data"]["common_chats_count"] == 4
    assert prof["data"]["photos_count"] == 1
    assert prof["data"]["stories_max_id"] == 88

    # Profile photos
    ph = await call_json(srv, "people", {"action": "photos", "query": "@alice_dev"})
    assert ph["ok"] is True
    assert ph["data"]["photos"][0]["id"] == 3001
    assert ph["data"]["photos"][0]["index"] == 0

    # Common chats
    cc = await call_json(srv, "people", {"action": "common_chats", "query": "@alice_dev"})
    assert cc["ok"] is True
    assert cc["data"]["chats"][0]["title"] == "Shared Group"

    # Stories (active + feed)
    st_active = await call_json(
        srv, "people", {"action": "stories", "query": "@alice_dev", "story_scope": "active"}
    )
    assert st_active["ok"] is True
    s0 = st_active["data"]["stories"][0]
    assert s0["story_id"] == 71
    assert s0["caption"] == "Morning coffee"
    assert s0["views"] == 120 and s0["forwards"] == 3 and s0["pinned"] is True

    st_feed = await call_json(srv, "people", {"action": "stories", "story_scope": "feed"})
    assert st_feed["ok"] is True
    assert st_feed["data"]["stories"][0]["peer_username"] == "alice_dev"

    # Aliases
    al = await call_json(srv, "people", {"action": "aliases"})
    assert al["ok"] is True
    assert al["data"]["aliases"][0]["alias"] == "designer"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 7. tg_media (view/sheet native Image, stories, avatars, PDF/text inspect, STT cache, sandbox)
# ---------------------------------------------------------------------------


async def test_tg_media_view_sheet_stories_avatars_and_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, ctx, client = make_env(tmp_path, transcribe_api_key="test-key")
    alice = types.User(id=101, first_name="Alice", username="alice")
    client.entities[101] = alice
    client.entities["alice"] = alice

    img_bytes = make_png_bytes(1800, 900, (10, 180, 90))
    pdf_bytes = make_simple_pdf_bytes("Quarterly Audit Passed 2026")
    big_txt = ("line of code\n" * 3000).encode("utf-8")  # > 24KB

    photo_msg = SimpleNamespace(id=10, chat_id=101, raw_text="Photo cap", media=types.MessageMediaPhoto())
    photo_msg2 = SimpleNamespace(id=11, chat_id=101, raw_text="Photo 2", media=types.MessageMediaPhoto())
    pdf_msg = SimpleNamespace(
        id=12,
        chat_id=101,
        raw_text="",
        media=types.MessageMediaDocument(
            document=types.Document(
                id=12,
                access_hash=0,
                file_reference=b"",
                date=None,
                mime_type="application/pdf",
                size=len(pdf_bytes),
                dc_id=2,
                attributes=[types.DocumentAttributeFilename(file_name="report.pdf")],
            )
        ),
    )
    txt_msg = SimpleNamespace(
        id=13,
        chat_id=101,
        raw_text="",
        media=types.MessageMediaDocument(
            document=types.Document(
                id=13,
                access_hash=0,
                file_reference=b"",
                date=None,
                mime_type="text/plain",
                size=len(big_txt),
                dc_id=2,
                attributes=[types.DocumentAttributeFilename(file_name="notes.txt")],
            )
        ),
    )
    voice_msg = SimpleNamespace(
        id=14,
        chat_id=101,
        raw_text="",
        media=types.MessageMediaDocument(
            document=types.Document(
                id=14,
                access_hash=0,
                file_reference=b"",
                date=None,
                mime_type="audio/ogg",
                size=1024,
                dc_id=2,
                attributes=[types.DocumentAttributeAudio(duration=4.5, voice=True)],
            )
        ),
    )
    video_msg = SimpleNamespace(
        id=15,
        chat_id=101,
        raw_text="demo vid",
        media=types.MessageMediaDocument(
            document=types.Document(
                id=15,
                access_hash=0,
                file_reference=b"",
                date=None,
                mime_type="video/mp4",
                size=5000,
                dc_id=2,
                attributes=[types.DocumentAttributeVideo(duration=12, w=1280, h=720)],
            )
        ),
    )
    client.messages_by_chat[101] = [photo_msg, photo_msg2, pdf_msg, txt_msg, voice_msg, video_msg]
    client.media_bytes[10] = img_bytes
    client.media_bytes[11] = make_png_bytes(800, 600, (200, 50, 50))
    client.media_bytes[12] = pdf_bytes
    client.media_bytes[13] = big_txt
    client.media_bytes[14] = b"OggS-fake-voice-data"
    client.thumb_bytes[15] = make_png_bytes(640, 360, (90, 90, 200))

    # Story & profile photo targets
    story_media = SimpleNamespace(id=501, kind="photo")
    client.stories_by_id[(101, 501)] = SimpleNamespace(id=501, caption="Story snap", media=story_media)
    client.media_bytes[501] = make_png_bytes(1000, 1000, (250, 200, 10))
    avatar0 = types.Photo(id=901, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2)
    client.profile_photos[101] = [avatar0]
    client.media_bytes[901] = make_png_bytes(500, 500, (100, 100, 100))

    # 1) view returns native [TextContent, ImageContent] resized to <= 1280px JPEG
    view_res = await srv.call_tool("media", {"chat": 101, "msg_id": 10, "action": "view"})
    assert len(view_res.content) == 2
    assert isinstance(view_res.content[0], TextContent)
    assert isinstance(view_res.content[1], ImageContent)
    assert view_res.content[1].mime_type == "image/jpeg"
    meta_json = json.loads(view_res.content[0].text)
    assert meta_json["ok"] is True
    assert meta_json["data"]["width"] <= 1280 and meta_json["data"]["height"] <= 1280

    # 2) view works on story_id and profile_photo_index
    story_view = await srv.call_tool("media", {"chat": 101, "story_id": 501, "action": "view"})
    assert len(story_view.content) == 2 and isinstance(story_view.content[1], ImageContent)
    avatar_view = await srv.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "view"})
    assert len(avatar_view.content) == 2 and isinstance(avatar_view.content[1], ImageContent)

    # 3) contact sheet returns [TextContent, ImageContent] with labels
    sheet_res = await srv.call_tool("media", {"chat": 101, "msg_ids": [10, 11], "action": "sheet"})
    assert len(sheet_res.content) == 2 and isinstance(sheet_res.content[1], ImageContent)
    sheet_meta = json.loads(sheet_res.content[0].text)
    assert sheet_meta["data"]["labels"] == ["#10", "#11"]

    # 4) inspect PDF -> extracts text via pypdf
    pdf_out = await call_json(srv, "media", {"chat": 101, "msg_id": 12, "action": "inspect"})
    assert pdf_out["ok"] is True
    assert pdf_out["data"]["kind"] == "pdf"
    assert "Quarterly Audit Passed 2026" in pdf_out["data"]["text"]

    # 5) inspect large UTF-8 text -> capped at 24KB with truncated=True
    txt_out = await call_json(srv, "media", {"chat": 101, "msg_id": 13, "action": "inspect"})
    assert txt_out["ok"] is True
    assert txt_out["data"]["kind"] == "text"
    assert txt_out["meta"]["truncated"] is True
    assert len(txt_out["data"]["text"].encode("utf-8")) <= 24 * 1024

    # 6) inspect video without ffmpeg -> thumbnail ImageContent + ffmpeg_available=False
    monkeypatch.setattr("gramgrep.tools.media_tools.shutil.which", lambda name: None)
    vid_res = await srv.call_tool("media", {"chat": 101, "msg_id": 15, "action": "inspect"})
    assert len(vid_res.content) == 2 and isinstance(vid_res.content[1], ImageContent)
    vid_meta = json.loads(vid_res.content[0].text)
    assert vid_meta["data"]["ffmpeg_available"] is False

    # 7) transcribe with SQLite caching (mock httpx POST)
    ctx.floodgate = FloodGate()
    stt_calls = 0

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal stt_calls
            stt_calls += 1
            return httpx.Response(200, json={"text": "Deploy at five pm"})

    monkeypatch.setattr("gramgrep.tools.media_tools.httpx.AsyncClient", FakeAsyncClient)

    t1 = await call_json(srv, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert t1["ok"] is True
    assert t1["data"]["transcript"] == "Deploy at five pm"
    assert t1["data"]["cached"] is False
    assert stt_calls == 1

    # Second call hits SQLite cache without calling STT endpoint!
    t2 = await call_json(srv, "media", {"chat": 101, "msg_id": 14, "action": "transcribe"})
    assert t2["ok"] is True
    assert t2["data"]["transcript"] == "Deploy at five pm"
    assert t2["data"]["cached"] is True
    assert stt_calls == 1

    # 8) download saves inside sandbox and blocks traversal
    dl = await call_json(
        srv, "media", {"chat": 101, "msg_id": 12, "action": "download", "subdir": "invoices"}
    )
    assert dl["ok"] is True
    saved_path = Path(dl["data"]["path"])
    assert saved_path.exists()
    assert saved_path.is_relative_to(ctx.sandbox.roots[0])

    dl_esc = await call_json(
        srv, "media", {"chat": 101, "msg_id": 12, "action": "download", "subdir": "../../etc"}
    )
    assert dl_esc["ok"] is False
    assert dl_esc["error"]["code"] == "INVALID_SUBDIR"
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 8. tg_wait & tg_health
# ---------------------------------------------------------------------------


async def test_tg_wait_and_tg_health(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path)

    async def _publish_soon() -> None:
        await asyncio.sleep(0.05)
        await ctx.bus.publish(
            account="main",
            kind="new",
            chat_id=101,
            chat_type="user",
            chat_title="Alice",
            msg_id=77,
            date_utc="2026-12-14T12:00:00Z",
            text="Ping!",
        )

    pub_task = asyncio.create_task(_publish_soon())
    out = await call_json(srv, "wait", {"after_seq": -1, "timeout": 2.0, "include_text": False})
    await pub_task
    assert out["ok"] is True
    assert len(out["data"]["events"]) == 1
    assert out["data"]["events"][0]["msg_id"] == 77
    assert "text" not in out["data"]["events"][0]

    health = await call_json(srv, "health", {})
    assert health["ok"] is True
    for key in (
        "default_account",
        "accounts",
        "mirror",
        "mirror_config",
        "syncer",
        "floodgate",
        "event_bus",
        "transcribe",
        "security",
        "process",
    ):
        assert key in health["data"]
    assert health["data"]["default_account"] == "main"
    assert health["data"]["mirror_config"]["boot_chats"] == ctx.config.mirror.boot_chats
    assert (
        health["data"]["mirror_config"]["boot_messages_per_chat"] == ctx.config.mirror.boot_messages_per_chat
    )
    assert health["data"]["mirror_config"]["retention_days"] == ctx.config.mirror.retention_days
    assert health["data"]["mirror_config"]["periodic_refresh_sec"] == ctx.config.mirror.periodic_refresh_sec
    assert health["data"]["event_bus"]["boot_id"] == ctx.bus.boot_id
    assert health["data"]["event_bus"]["last_seq"] == ctx.bus.last_seq
    assert health["data"]["event_bus"]["buffered"] == 1
    assert health["data"]["process"]["rss_mb"] > 0
    ctx.mirror.close()


async def test_tg_wait_kinds_default_and_explicit_filtering(tmp_path: Path) -> None:
    srv, ctx, _ = make_env(tmp_path)
    try:
        await ctx.bus.publish(
            account="main",
            kind="reaction",
            chat_id=101,
            chat_type="user",
            chat_title="Alice",
            msg_id=10,
            date_utc="2026-12-14T12:00:00Z",
            text="[reaction 👍]",
        )
        await ctx.bus.publish(
            account="main",
            kind="edit",
            chat_id=101,
            chat_type="user",
            chat_title="Alice",
            msg_id=10,
            date_utc="2026-12-14T12:00:01Z",
            text="edited",
        )
        await ctx.bus.publish(
            account="main",
            kind="new",
            chat_id=101,
            chat_type="user",
            chat_title="Alice",
            msg_id=11,
            date_utc="2026-12-14T12:00:02Z",
            text="hello",
        )

        # Default wait returns only kind="new".
        default_res = await call_json(srv, "wait", {"after_seq": 0, "timeout": 0.5})
        assert default_res["ok"] is True
        assert [e["kind"] for e in default_res["data"]["events"]] == ["new"]
        assert [e["msg_id"] for e in default_res["data"]["events"]] == [11]

        # Explicit kinds returns only requested kinds.
        react_res = await call_json(
            srv,
            "wait",
            {"after_seq": 0, "kinds": ["reaction", "edit"], "timeout": 0.5},
        )
        assert react_res["ok"] is True
        assert [e["kind"] for e in react_res["data"]["events"]] == ["reaction", "edit"]

        # Empty kinds list is rejected with INVALID_ARGUMENT.
        empty_res = await call_json(srv, "wait", {"after_seq": 0, "kinds": [], "timeout": 0.5})
        assert empty_res["ok"] is False
        assert empty_res["error"]["code"] == "INVALID_ARGUMENT"
    finally:
        ctx.mirror.close()


# ---------------------------------------------------------------------------
# 9. tg_draft & tg_send (boundaries, sandbox, allowlist, audit log)
# ---------------------------------------------------------------------------


async def test_tg_draft_save_list_clear_and_audit(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path, exposed_spec="read-only+tg_draft")
    client.entities[202] = types.User(id=202, first_name="Bob", username="bob")

    client.messages_by_chat[202] = [SimpleNamespace(id=15, chat_id=202)]
    saved = await call_json(
        srv,
        "draft",
        {"action": "save", "chat": 202, "text": "Draft reply", "reply_to": 15},
    )
    assert saved["ok"] is True
    assert saved["data"]["saved"] is True
    assert len(client.saved_drafts) == 1
    assert client.saved_drafts[0].message == "Draft reply"

    # List active drafts
    client.drafts = [
        types.UpdateDraftMessage(
            peer=types.PeerUser(user_id=202),
            draft=types.DraftMessage(
                message="Draft reply",
                date=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
                reply_to=types.InputReplyToMessage(reply_to_msg_id=15),
            ),
        )
    ]
    listed = await call_json(srv, "draft", {"action": "list"})
    assert listed["ok"] is True
    assert listed["data"]["drafts"][0]["chat_id"] == 202
    assert listed["data"]["drafts"][0]["text"] == "Draft reply"

    # Clear draft
    cleared = await call_json(srv, "draft", {"action": "clear", "chat": 202})
    assert cleared["ok"] is True
    assert cleared["data"]["cleared"] is True
    assert client.saved_drafts[-1].message == ""

    # Audit log recorded save + clear without leaking message text
    lines = [json.loads(line) for line in ctx.audit.path.read_text(encoding="utf-8").splitlines()]
    assert [entry["ok"] for entry in lines] == [None, True, None, True]
    assert [(entry["tool"], entry["action"], entry["ok"]) for entry in lines if entry["ok"] is not None] == [
        ("draft", "save", True),
        ("draft", "clear", True),
    ]
    assert "Draft reply" not in ctx.audit.path.read_text(encoding="utf-8")
    ctx.mirror.close()


async def test_tg_send_sandbox_allowlist_and_audit(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    ok_file = allowed_dir / "doc.txt"
    ok_file.write_text("hello", encoding="utf-8")
    bad_file = outside_dir / "secret.txt"
    bad_file.write_text("nope", encoding="utf-8")

    srv, ctx, client = make_env(
        tmp_path,
        exposed_spec="all",
        allowed_chats=("303",),
        allowed_roots=(allowed_dir,),
    )
    client.entities[303] = types.User(id=303, first_name="Client", username="client")
    client.entities[404] = types.User(id=404, first_name="Stranger", username="stranger")

    # 1) Text send to allowed chat succeeds
    sent = await call_json(
        srv,
        "send",
        {
            "chat": 303,
            "text": "Hello!",
            "parse_mode": "md",
            "silent": True,
            "schedule_at": "2026-12-20T10:00:00Z",
        },
    )
    assert sent["ok"] is True
    assert sent["data"]["sent"] is True
    assert client.sent_messages[-1]["parse_mode"] == "md"
    assert client.sent_messages[-1]["silent"] is True
    assert client.sent_messages[-1]["schedule"] is not None

    # 2) File send inside sandbox succeeds
    sent_file = await call_json(srv, "send", {"chat": 303, "file_path": str(ok_file), "text": "See file"})
    assert sent_file["ok"] is True
    assert client.sent_files[-1]["file"].name == str(ok_file.resolve())
    assert client.sent_files[-1]["file"].closed

    # 3) File send outside sandbox blocked
    blocked_path = await call_json(srv, "send", {"chat": 303, "file_path": str(bad_file)})
    assert blocked_path["ok"] is False
    assert blocked_path["error"]["code"] == "PATH_OUTSIDE_ROOTS"

    # 4) Send to disallowed chat blocked
    blocked_chat = await call_json(srv, "send", {"chat": 404, "text": "hi"})
    assert blocked_chat["ok"] is False
    assert blocked_chat["error"]["code"] == "CHAT_ACCESS_DENIED"

    # 5) Every attempt (2 ok + 2 failed) logged to audit trail
    entries = [json.loads(line) for line in ctx.audit.path.read_text(encoding="utf-8").splitlines()]
    assert [e["ok"] for e in entries] == [None, True, None, True, False, False]
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 10. Timeout & unexpected error wrapping
# ---------------------------------------------------------------------------


async def test_tool_timeout_and_error_wrapping(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path, tool_timeout_sec=0.1)

    async def slow_get_me() -> Any:
        await asyncio.sleep(1.0)
        return client.me

    client.get_me = slow_get_me  # type: ignore[method-assign]
    timed = await call_json(srv, "people", {"action": "profile"})
    assert timed["ok"] is False
    assert timed["error"]["code"] == "TIMEOUT"

    async def boom_get_me() -> Any:
        raise RuntimeError("unexpected crash")

    client.get_me = boom_get_me  # type: ignore[method-assign]
    err = await call_json(srv, "people", {"action": "profile"})
    assert err["ok"] is False
    assert err["error"]["code"] in {"TELEGRAM_ERROR", "RuntimeError"}
    assert "unexpected crash" in err["error"]["message"]
    ctx.mirror.close()


# ---------------------------------------------------------------------------
# 11. Extra edge cases: date bounds, topic denial, my_chats/public_chats search,
#     pinned/archive stories, story/avatar sheets, disabled download/file_send
# ---------------------------------------------------------------------------


async def test_tg_messages_dates_ids_stats_and_topic_denial(tmp_path: Path) -> None:
    chan = types.Channel(
        id=701,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        megagroup=True,
        forum=True,
    )
    cid = _fake_eid(chan)
    srv, ctx, client = make_env(tmp_path, allowed_chats=(f"{cid}:10",))
    client.entities[cid] = chan
    client.messages_by_chat[cid] = [
        SimpleNamespace(
            id=1,
            chat_id=cid,
            date=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            raw_text="old",
            topic_id=10,
            out=False,
        ),
        SimpleNamespace(
            id=2,
            chat_id=cid,
            date=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
            raw_text="mid",
            topic_id=10,
            out=False,
        ),
        SimpleNamespace(
            id=3,
            chat_id=cid,
            date=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
            raw_text="new",
            topic_id=10,
            out=False,
        ),
    ]
    client.msg_stats_response = SimpleNamespace(
        views_graph=SimpleNamespace(json=SimpleNamespace(data='{"x":[1,2]}'), zoom_token=None),
        reactions_by_emotion_graph=None,
    )

    # Disallowed topic blocked
    denied = await call_json(srv, "messages", {"chat": cid, "topic_id": 99})
    assert denied["ok"] is False
    assert denied["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # Date window YYYY-MM-DD + stats include
    dated = await call_json(
        srv,
        "messages",
        {
            "chat": cid,
            "topic_id": 10,
            "from_date": "2026-12-11",
            "to_date": "2026-12-13",
            "include": ["stats"],
        },
    )
    assert dated["ok"] is True
    assert [m["id"] for m in dated["data"]["messages"]] == [2]
    assert "views_graph" in dated["data"]["messages"][0]["stats"]

    # Exact ids fetch
    by_ids = await call_json(srv, "messages", {"chat": cid, "topic_id": 10, "ids": [1, 3]})
    assert by_ids["ok"] is True
    assert [m["id"] for m in by_ids["data"]["messages"]] == [1, 3]
    ctx.mirror.close()


async def test_tg_search_my_chats_and_public_chats_and_stories_scopes(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path, allowed_chats=("101",))
    alice = types.User(id=101, first_name="Alice", username="alice")
    bob = types.User(id=202, first_name="Bob", username="bob")
    client.entities["alice"] = alice
    client.entities[101] = alice
    client.contacts = [alice, bob]
    client.messages_by_chat[101] = [
        SimpleNamespace(
            id=1, chat_id=101, chat=alice, date=datetime(2026, 12, 14, tzinfo=UTC), raw_text="secret roadmap"
        )
    ]
    client.messages_by_chat[202] = [
        SimpleNamespace(
            id=2,
            chat_id=202,
            chat=bob,
            date=datetime(2026, 12, 14, tzinfo=UTC),
            raw_text="secret roadmap hidden",
        )
    ]
    client.public_chat_results = (
        [
            types.Channel(
                id=900,
                title="Python Hub",
                photo=types.ChatPhotoEmpty(),
                date=None,
                username="pyhub",
                broadcast=True,
            )
        ],
        [],
    )
    client.stories_pinned[101] = [
        types.StoryItem(
            id=81,
            date=datetime(2026, 12, 1, tzinfo=UTC),
            expire_date=None,
            media=types.MessageMediaPhoto(),
            caption="Pinned!",
            pinned=True,
        )
    ]
    client.stories_archive[101] = [
        types.StoryItem(
            id=82,
            date=datetime(2026, 11, 1, tzinfo=UTC),
            expire_date=None,
            media=types.MessageMediaPhoto(),
            caption="Archived!",
        )
    ]

    # my_chats enforces allowlist (drops chat 202)
    my = await call_json(srv, "search", {"query": "roadmap", "scope": "my_chats"})
    assert my["ok"] is True
    assert [r["chat_id"] for r in my["data"]["results"]] == [101]

    # public_chats enforces allowlist when active (pyhub is not allowed)
    pub_restricted = await call_json(srv, "search", {"query": "python", "scope": "public_chats"})
    assert pub_restricted["ok"] is True
    assert pub_restricted["data"]["results"] == []

    # pinned & archive stories + contacts filter (enforces allowlist: bob hidden, alice allowed) + resolve
    p_st = await call_json(srv, "people", {"action": "stories", "query": "@alice", "story_scope": "pinned"})
    assert p_st["ok"] is True and p_st["data"]["stories"][0]["story_id"] == 81
    a_st = await call_json(srv, "people", {"action": "stories", "query": "@alice", "story_scope": "archive"})
    assert a_st["ok"] is True and a_st["data"]["stories"][0]["story_id"] == 82
    cts_bob = await call_json(srv, "people", {"action": "contacts", "query": "bob"})
    assert cts_bob["ok"] is True and cts_bob["data"]["contacts"] == []
    cts_alice = await call_json(srv, "people", {"action": "contacts", "query": "alice"})
    assert cts_alice["ok"] is True and [c["username"] for c in cts_alice["data"]["contacts"]] == ["alice"]
    rsv = await call_json(srv, "people", {"action": "resolve", "query": "@alice"})
    assert rsv["ok"] is True and rsv["data"]["id"] == 101
    ctx.mirror.close()

    # public_chats returns matching channels when no allowlist restricts it
    srv_open, ctx_open, client_open = make_env(tmp_path / "open")
    client_open.public_chat_results = (
        [
            types.Channel(
                id=900,
                title="Python Hub",
                photo=types.ChatPhotoEmpty(),
                date=None,
                username="pyhub",
                broadcast=True,
            )
        ],
        [],
    )
    pub = await call_json(srv_open, "search", {"query": "python", "scope": "public_chats"})
    assert pub["ok"] is True
    assert pub["data"]["results"][0]["username"] == "pyhub"
    ctx_open.mirror.close()


async def test_media_and_file_send_disabled_boundaries(tmp_path: Path) -> None:
    # read-only disables downloads even though tg_media is exposed for info/view/inspect
    srv_ro, ctx_ro, client_ro = make_env(tmp_path / "ro", exposed_spec="read-only")
    alice = types.User(id=101, first_name="Alice")
    client_ro.entities[101] = alice
    client_ro.messages_by_chat[101] = [
        SimpleNamespace(id=1, chat_id=101, raw_text="", media=types.MessageMediaPhoto())
    ]
    client_ro.profile_photos[101] = [
        types.Photo(id=901, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
        types.Photo(id=902, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2),
    ]
    client_ro.media_bytes[901] = make_png_bytes(400, 400, (10, 20, 30))
    client_ro.media_bytes[902] = make_png_bytes(400, 400, (30, 20, 10))

    dl_denied = await call_json(srv_ro, "media", {"chat": 101, "msg_id": 1, "action": "download"})
    assert dl_denied["ok"] is False
    assert dl_denied["error"]["code"] == "DOWNLOAD_DISABLED"

    # Profile photo sheet & info work even in read-only mode!
    info_av = await call_json(srv_ro, "media", {"chat": 101, "profile_photo_index": 0, "action": "info"})
    assert info_av["ok"] is True and info_av["data"]["target_type"] == "profile_photo"
    av_sheet = await srv_ro.call_tool("media", {"chat": 101, "profile_photo_index": 0, "action": "sheet"})
    assert len(av_sheet.content) == 2 and isinstance(av_sheet.content[1], ImageContent)
    assert json.loads(av_sheet.content[0].text)["data"]["labels"] == ["avatar#0", "avatar#1"]
    ctx_ro.mirror.close()

    # Legacy send_message without send_file allows text tg_send but blocks file_path!
    srv_txt, ctx_txt, client_txt = make_env(tmp_path / "txt", exposed_spec="read-only+send_message")
    client_txt.entities[101] = alice
    f = ctx_txt.sandbox.roots[0] / "a.txt"
    f.write_text("hi", encoding="utf-8")
    blocked = await call_json(srv_txt, "send", {"chat": 101, "file_path": str(f)})
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "FILE_SEND_DISABLED"
    ctx_txt.mirror.close()


async def test_send_reactions_set_big_multi_custom_and_remove(tmp_path: Path) -> None:
    from telethon import utils as tl_utils

    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice", username="alice")
    chan = types.Channel(
        id=200,
        title="Dev Group",
        photo=types.ChatPhotoEmpty(),
        date=None,
        username="dev_group",
        megagroup=True,
    )
    chan_id = int(tl_utils.get_peer_id(chan))
    client.entities[101] = alice
    client.entities["@alice"] = alice
    client.entities[chan_id] = chan
    client.entities["@dev_group"] = chan

    client.messages_by_chat[101] = [SimpleNamespace(id=i, chat_id=101) for i in (42, 43)]
    client.messages_by_chat[chan_id] = [SimpleNamespace(id=77, chat_id=chan_id)]
    # 1. Single standard emoji reaction
    r1 = await call_json(srv, "send", {"chat": 101, "msg_id": 42, "reaction": "😆"})
    assert r1["ok"] is True
    assert r1["data"]["reacted"] is True
    assert r1["data"]["removed"] is False
    assert r1["data"]["chat_id"] == 101
    assert r1["data"]["message_id"] == 42
    assert r1["data"]["reactions"] == ["😆"]
    assert r1["data"]["big"] is False
    req1 = client.sent_reactions[-1]
    assert isinstance(req1, functions.messages.SendReactionRequest)
    assert req1.msg_id == 42
    assert req1.big is None
    assert len(req1.reaction) == 1
    assert isinstance(req1.reaction[0], types.ReactionEmoji)
    assert req1.reaction[0].emoticon == "😆"

    # 2. Big reaction on supergroup returns t.me link
    r2 = await call_json(srv, "send", {"chat": "@dev_group", "msg_id": 77, "reaction": "😈", "big": True})
    assert r2["ok"] is True
    assert r2["data"]["big"] is True
    assert r2["data"]["link"] == "https://t.me/dev_group/77"
    req2 = client.sent_reactions[-1]
    assert req2.big is True
    assert req2.msg_id == 77
    assert req2.reaction == [types.ReactionEmoji(emoticon="😈")]

    # 3. Multiple reactions with deduplication + custom emoji
    r3 = await call_json(
        srv,
        "send",
        {"chat": 101, "msg_id": 43, "reaction": ["👍", "👍", "custom:5368324170671202286"]},
    )
    assert r3["ok"] is True
    assert r3["data"]["reactions"] == ["👍", "custom:5368324170671202286"]
    req3 = client.sent_reactions[-1]
    assert req3.reaction == [
        types.ReactionEmoji(emoticon="👍"),
        types.ReactionCustomEmoji(document_id=5368324170671202286),
    ]

    # 4. Remove reactions via remove_reaction=True, reaction="", and reaction=[]
    for payload in (
        {"chat": 101, "msg_id": 42, "remove_reaction": True},
        {"chat": 101, "msg_id": 42, "reaction": ""},
        {"chat": 101, "msg_id": 42, "reaction": []},
    ):
        rm = await call_json(srv, "send", payload)
        assert rm["ok"] is True
        assert rm["data"]["reacted"] is False
        assert rm["data"]["removed"] is True
        assert rm["data"]["reactions"] == []
        req_rm = client.sent_reactions[-1]
        assert req_rm.msg_id == 42
        assert req_rm.big is None
        assert req_rm.reaction == []

    # 5. Audit log captured all 6 reaction writes with expected actions
    audit_lines = [
        json.loads(line)
        for line in ctx.config.security.audit_log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [a["ok"] for a in audit_lines] == [None, True] * 6
    audit_lines = [a for a in audit_lines if a["ok"] is not None]
    assert len(audit_lines) == 6
    assert [a["action"] for a in audit_lines] == [
        "send_reaction",
        "send_reaction",
        "send_reaction",
        "remove_reaction",
        "remove_reaction",
        "remove_reaction",
    ]
    assert all(a["tool"] == "send" and a["ok"] is True for a in audit_lines)
    assert audit_lines[0]["detail"]["message_id"] == 42
    assert audit_lines[0]["detail"]["reaction_count"] == 1
    assert "reactions" not in audit_lines[0]["detail"]
    assert audit_lines[3]["detail"]["removed"] is True
    ctx.mirror.close()


async def test_send_reactions_security_topic_allowlist_and_floodgate(tmp_path: Path) -> None:
    from telethon import utils as tl_utils

    from gramgrep.models import CallTimer, GramgrepError
    from gramgrep.tools.write_tools import tg_send_impl

    # 1. Disabled when exposed_tools excludes send (read-only+draft)
    srv_ro, ctx_ro, _ = make_env(tmp_path / "ro", exposed_spec="read-only+draft")
    tools_ro = {t.name for t in await srv_ro.list_tools()}
    assert "send" not in tools_ro
    with pytest.raises(GramgrepError) as exc_disabled:
        await tg_send_impl(ctx_ro, timer=CallTimer(None), chat=101, msg_id=10, reaction="👍")
    assert exc_disabled.value.code == "TOOL_DISABLED"
    ctx_ro.mirror.close()

    # 2. Chat and topic allowlist enforcement
    forum = types.Channel(
        id=300,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=None,
        username="my_forum",
        megagroup=True,
        forum=True,
    )
    forum_id = int(tl_utils.get_peer_id(forum))
    other_user = types.User(id=202, first_name="Bob")

    srv, ctx, client = make_env(
        tmp_path / "scoped",
        allowed_chats=(f"{forum_id}:10",),
    )
    client.entities[forum_id] = forum
    client.entities[202] = other_user
    client.messages_by_chat[forum_id] = [
        SimpleNamespace(
            id=501,
            chat_id=forum_id,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
        ),
        SimpleNamespace(
            id=601,
            chat_id=forum_id,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=20, forum_topic=True),
        ),
    ]

    # Disallowed chat
    denied_chat = await call_json(srv, "send", {"chat": 202, "msg_id": 1, "reaction": "👍"})
    assert denied_chat["ok"] is False
    assert denied_chat["error"]["code"] == "CHAT_ACCESS_DENIED"
    assert client.sent_reactions == []

    # Missing topic_id on topic-scoped chat
    denied_missing_topic = await call_json(srv, "send", {"chat": forum_id, "msg_id": 501, "reaction": "👍"})
    assert denied_missing_topic["ok"] is False
    assert denied_missing_topic["error"]["code"] == "TOPIC_ACCESS_DENIED"

    # Cross-topic reaction (claiming topic 10, targeting msg 601 in topic 20)
    denied_cross = await call_json(
        srv,
        "send",
        {"chat": forum_id, "topic_id": 10, "msg_id": 601, "reaction": "👍"},
    )
    assert denied_cross["ok"] is False
    assert denied_cross["error"]["code"] == "TOPIC_ACCESS_DENIED"
    assert client.sent_reactions == []

    # Allowed topic + message in that topic succeeds
    ok_res = await call_json(
        srv,
        "send",
        {"chat": forum_id, "topic_id": 10, "msg_id": 501, "reaction": "🤝"},
    )
    assert ok_res["ok"] is True
    assert ok_res["data"]["topic_id"] == 10
    assert ok_res["data"]["link"] == "https://t.me/my_forum/10/501"
    assert len(client.sent_reactions) == 1

    # 3. FloodGate write category rate limit applies (default write peer_max_calls=5 / 20s)
    for _ in range(4):
        res_ok = await call_json(
            srv,
            "send",
            {"chat": forum_id, "topic_id": 10, "msg_id": 501, "reaction": "👍"},
        )
        assert res_ok["ok"] is True

    rate_limited = await call_json(
        srv,
        "send",
        {"chat": forum_id, "topic_id": 10, "msg_id": 501, "reaction": "😂"},
    )
    assert rate_limited["ok"] is False
    assert rate_limited["error"]["code"] == "RATE_LIMITED"
    assert rate_limited["error"]["detail"]["category"] == "write"
    ctx.mirror.close()


async def test_send_reactions_argument_validation(tmp_path: Path) -> None:
    srv, ctx, client = make_env(tmp_path)
    alice = types.User(id=101, first_name="Alice")
    client.entities[101] = alice

    bad_payloads = [
        {"chat": 101, "msg_id": 10, "reaction": "👍", "text": "hi"},
        {"chat": 101, "msg_id": 10, "reaction": "👍", "reply_to": 5},
        {"chat": 101, "msg_id": 10, "reaction": "👍", "silent": True},
        {"chat": 101, "msg_id": 10, "reaction": "👍", "parse_mode": "md"},
        {"chat": 101, "msg_id": 10, "reaction": "👍", "clear_draft": True},
        {"chat": 101, "reaction": "👍"},
        {"chat": 101, "msg_id": 0, "reaction": "👍"},
        {"chat": 101, "msg_id": -5, "reaction": "👍"},
        {"chat": 101, "msg_id": 10, "remove_reaction": True, "reaction": "👍"},
        {"chat": 101, "msg_id": 10, "remove_reaction": True, "big": True},
        {"chat": 101, "msg_id": 10, "reaction": [], "big": True},
        {"chat": 101, "msg_id": 10, "reaction": [""]},
        {"chat": 101, "msg_id": 10, "reaction": "custom:notanumber"},
        {"chat": 101, "msg_id": 10},
        {"chat": 101, "msg_id": 10, "text": "hi"},
        {"chat": 101, "text": "hi", "big": True},
    ]
    for payload in bad_payloads:
        res = await call_json(srv, "send", payload)
        assert res["ok"] is False, f"Expected INVALID_ARGUMENT for {payload}"
        assert res["error"]["code"] == "INVALID_ARGUMENT", f"Unexpected error for {payload}: {res}"

    assert client.sent_reactions == []
    assert client.sent_messages == []
    ctx.mirror.close()


@pytest.mark.parametrize("spec,rules", [("read-only", ("10:7",)), ("chats", ()), ("health", ())])
async def test_registered_tools_match_health_resources_and_instructions(tmp_path, spec, rules):
    from gramgrep.tools.registry import register_resources

    srv, ctx, c = make_env(tmp_path, exposed_spec=spec, allowed_chats=rules, tool_prefix="tg_")
    try:
        assert register_resources(srv, ctx) == ["telegram://health", "telegram://changelog"]
        assert "telegram://changelog" in srv.instructions
        tools = {t.name for t in await srv.list_tools()}
        health = await call_json(srv, "tg_health", {})
        assert set(health["data"]["security"]["exposed_tools"]) == tools
        assert "tg_sql" not in tools
        assert "telegram://schema" not in srv.instructions
        assert "`tg_send`" not in srv.instructions and "`tg_triage`" not in srv.instructions
    finally:
        ctx.mirror.close()


async def test_maximum_prefix_stays_in_budget_and_actions_are_discoverable(tmp_path):
    from gramgrep.tools.message_actions import _FIELDS as actions
    from gramgrep.tools.triage import _FIELDS as triage

    prefix = "t" * 32
    srv, ctx, c = make_env(tmp_path, tool_prefix=prefix)
    try:
        tools = [t.model_dump(by_alias=True, exclude_none=True) for t in await srv.list_tools()]
        assert len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()) <= 18 * 1024
        for name, fields in (("message_action", actions), ("triage", triage)):
            tool = next(t for t in tools if t["name"] == prefix + name)
            schema = tool["inputSchema"]["properties"]
            assert set(schema["action"]["enum"]) == fields.keys()
            assert set().union(*fields.values()) <= schema.keys()
            assert tool["annotations"]["destructiveHint"] is True
    finally:
        ctx.mirror.close()


@pytest.mark.parametrize("prefix", ["", "tg_"])
async def test_unknown_arguments_rejected_before_target_resolution(tmp_path, prefix):
    from mcp.server.mcpserver.exceptions import ToolError

    server, ctx, client = make_env(tmp_path, tool_prefix=prefix)
    try:
        # First call after startup, before discovery. A typo must never send to General.
        for tool, args in [
            ("send", {"chat": 10, "text": "test", "topicID": 42}),
            ("triage", {"action": "mark_read", "chat": 10, "maxId": 75}),
            ("message_action", {"action": "delete", "chat": 10, "msg_id": 25, "for_everyone": False}),
            ("media", {"action": "inspect", "chat": 10, "msg_id": 2, "stt": False}),
            ("watch", {"action": "create", "webhook_url": "http://localhost", "chat_id": 10}),
        ]:
            with pytest.raises(ToolError, match="Unknown argument"):
                await server.call_tool(prefix + tool, args)
        assert not client.sent_messages and not client.calls
        assert not ctx.audit.path.exists()
        assert all(t.input_schema["additionalProperties"] is False for t in await server.list_tools())
    finally:
        ctx.mirror.close()
