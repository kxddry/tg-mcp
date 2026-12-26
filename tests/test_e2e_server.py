"""End-to-end integration tests wiring the full gramgrep HTTP server stack.

Wires together the REAL:
- build_server(config, client_factory=...)
- create_http_app(server, config.http)
- MirrorStore (SQLite + FTS5)
- MirrorSyncer (background boot sync + live Telethon event bridge)
- EventBus
- FloodGate
- AuditLogger + PathSandbox + ChatAccessPolicy
- httpx.AsyncClient(transport=httpx.ASGITransport(app=app))

Uses a realistic in-memory fake Telethon client with real Telethon TL objects
and ZERO network calls.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from PIL import Image as PILImage
from telethon import events, utils
from telethon.helpers import TotalList
from telethon.tl import functions, types

from gramgrep import __version__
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
from gramgrep.server import build_server
from gramgrep.transport import create_http_app

# ---------------------------------------------------------------------------
# Helpers: synthetic images & realistic Telethon wrappers
# ---------------------------------------------------------------------------


def make_png_bytes(
    width: int = 640,
    height: int = 480,
    color: tuple[int, int, int] = (32, 128, 224),
) -> bytes:
    """Create a valid in-memory PNG image for tg_media view/sheet/download tests."""
    img = PILImage.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _peer_for_entity(entity: Any) -> types.TypePeer:
    if isinstance(entity, types.User):
        return types.PeerUser(user_id=entity.id)
    if isinstance(entity, types.Channel):
        return types.PeerChannel(channel_id=entity.id)
    if isinstance(entity, types.Chat):
        return types.PeerChat(chat_id=entity.id)
    raise ValueError(f"Unsupported entity type: {type(entity)!r}")


@dataclass
class FakeMessage:
    """Telethon-compatible high-level Message wrapper backed by real TL types."""

    id: int
    chat_id: int
    date: datetime
    message: str = ""
    sender: Any = None
    chat: Any = None
    out: bool = False
    media: Any = None
    reply_to_msg_id: int | None = None
    reply_to: Any = None
    topic_id: int | None = None
    views: int | None = None
    forwards: int | None = None
    edit_date: datetime | None = None
    entities: list[Any] = field(default_factory=list)
    pinned: bool = False
    mentioned: bool = False

    @property
    def raw_text(self) -> str:
        return self.message

    @property
    def text(self) -> str:
        return self.message

    @property
    def sender_id(self) -> int | None:
        return getattr(self.sender, "id", None) if self.sender is not None else None

    @property
    def photo(self) -> Any:
        if isinstance(self.media, types.MessageMediaPhoto):
            return self.media.photo
        return None


@dataclass
class FakeDialog:
    """Telethon-compatible high-level Dialog wrapper with marked peer ID."""

    entity: Any
    message: FakeMessage | None = None
    unread_count: int = 0
    is_archived: bool = False
    is_muted: bool = False
    folder_id: int | None = None

    @property
    def id(self) -> int:
        return int(utils.get_peer_id(self.entity))

    @property
    def name(self) -> str:
        title = getattr(self.entity, "title", None)
        if title:
            return str(title)
        first = getattr(self.entity, "first_name", "") or ""
        last = getattr(self.entity, "last_name", "") or ""
        return f"{first} {last}".strip()

    @property
    def title(self) -> str:
        return self.name

    @property
    def archived(self) -> bool:
        return self.is_archived

    @property
    def date(self) -> datetime | None:
        return self.message.date if self.message is not None else None

    @property
    def is_user(self) -> bool:
        return isinstance(self.entity, types.User)

    @property
    def is_group(self) -> bool:
        return isinstance(self.entity, types.Chat) or (
            isinstance(self.entity, types.Channel) and bool(getattr(self.entity, "megagroup", False))
        )

    @property
    def is_channel(self) -> bool:
        return isinstance(self.entity, types.Channel) and not bool(getattr(self.entity, "megagroup", False))


@dataclass
class FakeDraftRecord:
    """In-memory draft entry returned via both get_drafts() and GetAllDraftsRequest."""

    entity: Any
    chat_id: int
    message: str
    date: datetime
    reply_to_msg_id: int | None = None
    top_msg_id: int | None = None

    @property
    def raw_text(self) -> str:
        return self.message

    @property
    def text(self) -> str:
        return self.message

    @property
    def topic_id(self) -> int:
        return int(self.top_msg_id or 0)

    @property
    def is_empty(self) -> bool:
        return not bool(self.message)


class FakeMessageEvent:
    """Mimics telethon.events.NewMessage.Event / MessageEdited.Event."""

    def __init__(self, msg: FakeMessage, *, chat: Any = None, sender: Any = None) -> None:
        self.message = msg
        self.chat_id = msg.chat_id
        self.chat = chat or msg.chat
        self.sender = sender or msg.sender

    async def get_chat(self) -> Any:
        return self.chat

    async def get_sender(self) -> Any:
        return self.sender


class FakeDeleteEvent:
    """Mimics telethon.events.MessageDeleted.Event."""

    def __init__(self, chat_id: int | None, deleted_ids: list[int]) -> None:
        self.chat_id = chat_id
        self.deleted_ids = list(deleted_ids)


# ---------------------------------------------------------------------------
# Realistic Fake Telethon Client
# ---------------------------------------------------------------------------


class RealisticFakeTelegramClient:
    """Realistic async fake matching Telethon TelegramClient without network I/O."""

    def __init__(self, account_cfg: AccountConfig) -> None:
        self.account_cfg = account_cfg
        self._connected = False
        self._authorized = True
        self.disconnected = False
        self.connect_calls = 0
        self.disconnect_calls = 0

        now = datetime.now(UTC)
        self.me = types.User(
            id=9001,
            is_self=True,
            first_name="Иван",
            last_name="Тестов",
            username=account_cfg.expected_username or "ivan_owner",
            phone="79001112233",
            premium=True,
            status=types.UserStatusOnline(expires=now + timedelta(minutes=10)),
        )

        # Entities
        self.alice = types.User(
            id=2001,
            contact=True,
            first_name="Алиса",
            last_name="Волкова",
            username="alice_dev",
            phone="79990001122",
            premium=True,
            status=types.UserStatusRecently(),
        )
        self.work_group = types.Channel(
            id=500100,
            title="Команда Продукта",
            photo=types.ChatPhotoEmpty(),
            date=now - timedelta(days=30),
            megagroup=True,
            access_hash=111222333444,
            username="product_team_hq",
            participants_count=25,
        )
        self.muted_channel = types.Channel(
            id=500200,
            title="Архив Заметок",
            photo=types.ChatPhotoEmpty(),
            date=now - timedelta(days=60),
            broadcast=True,
            access_hash=555666777888,
            username="quiet_notes",
            participants_count=120,
        )
        self.public_channel = types.Channel(
            id=777001,
            title="Python Вакансии",
            photo=types.ChatPhotoEmpty(),
            date=now - timedelta(days=10),
            broadcast=True,
            access_hash=999888777666,
            username="py_jobs_ru",
            participants_count=4200,
        )

        self.alice_id = int(utils.get_peer_id(self.alice))
        self.work_group_id = int(utils.get_peer_id(self.work_group))
        self.muted_channel_id = int(utils.get_peer_id(self.muted_channel))
        self.public_channel_id = int(utils.get_peer_id(self.public_channel))

        self.entities_by_id: dict[int, Any] = {}
        self.entities_by_username: dict[str, Any] = {}
        for ent in (self.me, self.alice, self.work_group, self.muted_channel, self.public_channel):
            self._register_entity(ent)

        # Synthetic PNG images for photo message, profile avatars, and stories
        self.sample_png = make_png_bytes(640, 480, color=(45, 130, 210))
        self.avatar_png = make_png_bytes(320, 320, color=(200, 90, 60))

        self.msg_photo_tl = types.Photo(
            id=88001,
            access_hash=12345,
            file_reference=b"ref-photo-102",
            date=now - timedelta(hours=3),
            sizes=[types.PhotoSize(type="x", w=640, h=480, size=len(self.sample_png))],
            dc_id=2,
        )
        self.alice_avatars = [
            types.Photo(
                id=88101,
                access_hash=22345,
                file_reference=b"ref-avatar-0",
                date=now - timedelta(days=5),
                sizes=[types.PhotoSize(type="b", w=320, h=320, size=len(self.avatar_png))],
                dc_id=2,
            ),
            types.Photo(
                id=88102,
                access_hash=22346,
                file_reference=b"ref-avatar-1",
                date=now - timedelta(days=20),
                sizes=[types.PhotoSize(type="b", w=320, h=320, size=len(self.avatar_png))],
                dc_id=2,
            ),
        ]
        self.alice_story = types.StoryItem(
            id=77,
            date=now - timedelta(hours=2),
            expire_date=now + timedelta(hours=22),
            media=types.MessageMediaPhoto(photo=self.msg_photo_tl),
            pinned=True,
            caption="Релиз gramgrep v1 в продакшн",
            views=types.StoryViews(views_count=42, forwards_count=3),
        )

        # Messages per chat (stored newest-first like Telegram history)
        alice_m101 = FakeMessage(
            id=101,
            chat_id=self.alice_id,
            date=now - timedelta(hours=4),
            message="Привет! Срочно нужен разработчик Python для интеграции Telegram зеркала.",
            sender=self.alice,
            chat=self.alice,
            out=False,
        )
        alice_m102 = FakeMessage(
            id=102,
            chat_id=self.alice_id,
            date=now - timedelta(hours=3),
            message="Скриншот архитектуры сервиса",
            sender=self.alice,
            chat=self.alice,
            out=False,
            media=types.MessageMediaPhoto(photo=self.msg_photo_tl),
        )
        alice_m103 = FakeMessage(
            id=103,
            chat_id=self.alice_id,
            date=now - timedelta(hours=1),
            message="Давай созвонимся завтра в 15:00 по Москве",
            sender=self.me,
            chat=self.alice,
            out=True,
        )

        group_m201 = FakeMessage(
            id=201,
            chat_id=self.work_group_id,
            date=now - timedelta(hours=5),
            message="Выкатили обновление SQLite FTS5 индекса и EventBus.",
            sender=self.alice,
            chat=self.work_group,
            out=False,
            views=18,
        )
        group_m202 = FakeMessage(
            id=202,
            chat_id=self.work_group_id,
            date=now - timedelta(hours=2),
            message="Проверили кириллический поиск по сообщениям.",
            sender=self.me,
            chat=self.work_group,
            out=True,
            views=21,
        )

        # Muted channel: boot sync skips full message backfill on muted chats
        # (only dialog.message = m302 is mirrored at boot; m301 is upserted when tg_messages runs)
        muted_m301 = FakeMessage(
            id=301,
            chat_id=self.muted_channel_id,
            date=now - timedelta(days=2),
            message="Уникальная архивная запись для проверки upsert через tg_messages",
            sender=self.muted_channel,
            chat=self.muted_channel,
            out=False,
            views=95,
        )
        muted_m302 = FakeMessage(
            id=302,
            chat_id=self.muted_channel_id,
            date=now - timedelta(hours=6),
            message="Последняя заметка тихого канала",
            sender=self.muted_channel,
            chat=self.muted_channel,
            out=False,
            views=110,
        )

        self.messages_by_chat: dict[int, list[FakeMessage]] = {
            self.alice_id: [alice_m103, alice_m102, alice_m101],
            self.work_group_id: [group_m202, group_m201],
            self.muted_channel_id: [muted_m302, muted_m301],
        }

        self.dialogs: list[FakeDialog] = [
            FakeDialog(entity=self.alice, message=alice_m103, unread_count=2, is_muted=False),
            FakeDialog(entity=self.work_group, message=group_m202, unread_count=0, is_muted=False),
            FakeDialog(entity=self.muted_channel, message=muted_m302, unread_count=5, is_muted=True),
        ]

        # Global public post search data
        self.public_posts_flood = types.SearchPostsFlood(
            total_daily=10,
            remains=7,
            stars_amount=10,
            query_is_free=False,
            wait_till=None,
        )
        self.public_post_msg_page1 = types.Message(
            id=9001,
            peer_id=types.PeerChannel(channel_id=self.public_channel.id),
            date=now - timedelta(hours=1),
            message="Ищем Senior Python инженера для MCP сервера и Telegram интеграции",
            views=1500,
            forwards=25,
        )
        self.public_post_msg_page2 = types.Message(
            id=9000,
            peer_id=types.PeerChannel(channel_id=self.public_channel.id),
            date=now - timedelta(hours=2),
            message="Вторая страница результатов поиска Python",
            views=820,
            forwards=9,
        )

        # Runtime state & telemetry
        self.handlers: list[tuple[Any, Any]] = []
        self._drafts: dict[tuple[int, int], FakeDraftRecord] = {}
        self.rpc_requests: list[Any] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self._next_msg_id = 5000

    def _register_entity(self, ent: Any) -> None:
        marked_id = int(utils.get_peer_id(ent))
        self.entities_by_id[marked_id] = ent
        raw_id = getattr(ent, "id", None)
        if isinstance(raw_id, int):
            self.entities_by_id[raw_id] = ent
        uname = getattr(ent, "username", None)
        if uname:
            self.entities_by_username[uname.lower()] = ent

    # ---- Connection lifecycle ----

    async def connect(self) -> None:
        self.connect_calls += 1
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self._connected = False
        self.disconnected = True

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def get_me(self) -> types.User:
        return self.me

    # ---- Event handlers ----

    def add_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers = [(cb, b) for cb, b in self.handlers if not (cb is callback and b is builder)]

    async def emit_new_message(
        self,
        *,
        chat_entity: Any,
        sender: Any,
        text: str,
        msg_id: int | None = None,
        out: bool = False,
    ) -> FakeMessage:
        """Fire a live Telethon events.NewMessage callback into the wired MirrorSyncer."""
        cid = int(utils.get_peer_id(chat_entity))
        if msg_id is None:
            self._next_msg_id += 1
            msg_id = self._next_msg_id
        msg = FakeMessage(
            id=msg_id,
            chat_id=cid,
            date=datetime.now(UTC),
            message=text,
            sender=sender,
            chat=chat_entity,
            out=out,
        )
        self.messages_by_chat.setdefault(cid, []).insert(0, msg)
        ev = FakeMessageEvent(msg, chat=chat_entity, sender=sender)
        for cb, builder in list(self.handlers):
            if type(builder) is events.NewMessage:
                await cb(ev)
        return msg

    async def emit_edit_message(
        self,
        *,
        chat_entity: Any,
        sender: Any,
        msg_id: int,
        new_text: str,
        out: bool = False,
    ) -> FakeMessage:
        """Fire a live Telethon events.MessageEdited callback into the wired MirrorSyncer."""
        cid = int(utils.get_peer_id(chat_entity))
        now = datetime.now(UTC)
        msg = FakeMessage(
            id=msg_id,
            chat_id=cid,
            date=now - timedelta(minutes=1),
            edit_date=now,
            message=new_text,
            sender=sender,
            chat=chat_entity,
            out=out,
        )
        ev = FakeMessageEvent(msg, chat=chat_entity, sender=sender)
        for cb, builder in list(self.handlers):
            if type(builder) is events.MessageEdited:
                await cb(ev)
        return msg

    async def emit_delete_messages(
        self,
        *,
        chat_entity: Any,
        deleted_ids: list[int],
    ) -> None:
        """Fire a live Telethon events.MessageDeleted callback into the wired MirrorSyncer."""
        cid = int(utils.get_peer_id(chat_entity))
        ev = FakeDeleteEvent(chat_id=cid, deleted_ids=deleted_ids)
        for cb, builder in list(self.handlers):
            if type(builder) is events.MessageDeleted:
                await cb(ev)

    # ---- Peer resolution ----

    async def get_entity(self, target: int | str) -> Any:
        if isinstance(target, int):
            if target in self.entities_by_id:
                return self.entities_by_id[target]
            raise ValueError(f"Cannot find any entity corresponding to {target}")
        raw = str(target).strip()
        if raw.lower() in {"me", "self"}:
            return self.me
        key = raw.lstrip("@").lower()
        if key in self.entities_by_username:
            return self.entities_by_username[key]
        raise ValueError(f"No user has '{raw}' as username")

    # ---- Dialogs & Messages ----

    async def iter_dialogs(
        self,
        limit: int | None = None,
        *,
        archived: bool | None = None,
        **_: Any,
    ):
        count = 0
        for dlg in self.dialogs:
            if archived is not None and dlg.is_archived != bool(archived):
                continue
            if limit is not None and count >= limit:
                break
            count += 1
            yield dlg

    async def iter_messages(
        self,
        entity: Any,
        limit: int | None = None,
        *,
        min_id: int = 0,
        max_id: int = 0,
        search: str | None = None,
        reply_to: int | None = None,
        reverse: bool = False,
        **_: Any,
    ):
        if entity is None:
            pool: list[FakeMessage] = []
            for msgs in self.messages_by_chat.values():
                pool.extend(msgs)
            pool.sort(key=lambda m: (m.date, m.id), reverse=not reverse)
        else:
            cid = entity if isinstance(entity, int) else int(utils.get_peer_id(entity))
            pool = sorted(
                self.messages_by_chat.get(cid, []),
                key=lambda m: m.id,
                reverse=not reverse,
            )

        yielded = 0
        for msg in pool:
            if min_id and msg.id <= min_id:
                continue
            if max_id and msg.id >= max_id:
                continue
            if reply_to is not None and msg.topic_id != reply_to and msg.id != reply_to:
                continue
            if search and search.lower() not in msg.message.lower():
                continue
            yield msg
            yielded += 1
            if limit is not None and yielded >= limit:
                break

    async def get_messages(self, entity: Any, ids: int | list[int] | None = None, **_: Any) -> Any:
        cid = entity if isinstance(entity, int) else int(utils.get_peer_id(entity))
        by_id = {m.id: m for m in self.messages_by_chat.get(cid, [])}
        if isinstance(ids, list):
            return [by_id.get(int(i)) for i in ids]
        if isinstance(ids, int):
            return by_id.get(ids)
        return list(self.messages_by_chat.get(cid, []))

    # ---- Drafts (syncer helper) ----

    async def get_drafts(self) -> list[FakeDraftRecord]:
        return list(self._drafts.values())

    # ---- Profile photos & Media download ----

    async def get_profile_photos(self, entity: Any, limit: int | None = None) -> TotalList:
        cid = entity if isinstance(entity, int) else int(utils.get_peer_id(entity))
        all_photos = self.alice_avatars if cid == self.alice_id else []
        sliced = all_photos[:limit] if limit is not None else list(all_photos)
        res = TotalList(sliced)
        res.total = len(all_photos)
        return res

    async def download_media(
        self,
        downloadable: Any,
        file: Any = None,
        thumb: int | None = None,
    ) -> bytes | str:
        del thumb
        raw = self.avatar_png if isinstance(downloadable, types.Photo) else self.sample_png
        if file is bytes:
            return raw
        if isinstance(file, (str, Path)):
            dest = Path(file)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            return str(dest)
        return raw

    # ---- Sending messages & files ----

    async def send_message(
        self,
        entity: Any,
        message: str,
        *,
        parse_mode: str | None = None,
        reply_to: int | None = None,
        silent: bool = False,
        schedule: datetime | None = None,
    ) -> FakeMessage:
        cid = entity if isinstance(entity, int) else int(utils.get_peer_id(entity))
        self._next_msg_id += 1
        sent = FakeMessage(
            id=self._next_msg_id,
            chat_id=cid,
            date=datetime.now(UTC),
            message=message,
            sender=self.me,
            chat=entity,
            out=True,
            reply_to_msg_id=reply_to,
        )
        self.messages_by_chat.setdefault(cid, []).insert(0, sent)
        self.sent_messages.append(
            {
                "chat_id": cid,
                "message": message,
                "parse_mode": parse_mode,
                "reply_to": reply_to,
                "silent": silent,
                "schedule": schedule,
                "message_id": sent.id,
            }
        )
        return sent

    async def send_file(
        self,
        entity: Any,
        file: str,
        *,
        caption: str | None = None,
        parse_mode: str | None = None,
        reply_to: int | None = None,
        silent: bool = False,
        schedule: datetime | None = None,
    ) -> FakeMessage:
        cid = entity if isinstance(entity, int) else int(utils.get_peer_id(entity))
        p = Path(getattr(file, "name", file))
        assert p.is_file(), f"Fake send_file expected existing file: {file}"
        self._next_msg_id += 1
        sent = FakeMessage(
            id=self._next_msg_id,
            chat_id=cid,
            date=datetime.now(UTC),
            message=caption or "",
            sender=self.me,
            chat=entity,
            out=True,
            reply_to_msg_id=reply_to,
        )
        self.sent_files.append(
            {
                "chat_id": cid,
                "file": str(p),
                "size": p.stat().st_size,
                "caption": caption,
                "parse_mode": parse_mode,
                "reply_to": reply_to,
                "silent": silent,
                "schedule": schedule,
                "message_id": sent.id,
            }
        )
        return sent

    # ---- Raw TL RPC calls ----

    async def __call__(self, request: Any) -> Any:
        self.rpc_requests.append(request)

        if isinstance(request, functions.users.GetFullUserRequest):
            target = request.id
            uid = getattr(target, "id", target)
            user_obj = self.entities_by_id.get(int(uid), self.alice)
            full_user = types.UserFull(
                id=user_obj.id,
                settings=types.PeerSettings(),
                notify_settings=types.PeerNotifySettings(),
                common_chats_count=3,
                about="Python & Telegram architect",
            )
            return types.users.UserFull(full_user=full_user, chats=[], users=[user_obj])

        if isinstance(request, functions.channels.GetFullChannelRequest):
            ch = request.channel
            cid = getattr(ch, "id", ch)
            ch_obj = self.entities_by_id.get(int(cid), self.work_group)
            full_chat = types.ChannelFull(
                id=ch_obj.id,
                about="Рабочий чат команды gramgrep",
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=0,
                chat_photo=types.PhotoEmpty(id=0),
                notify_settings=types.PeerNotifySettings(),
                bot_info=[],
                pts=1,
                participants_count=getattr(ch_obj, "participants_count", 25),
                online_count=7,
            )
            return types.messages.ChatFull(full_chat=full_chat, chats=[ch_obj], users=[])

        if isinstance(request, functions.stories.GetPeerStoriesRequest):
            peer = request.peer
            pid = int(utils.get_peer_id(peer))
            stories = [self.alice_story] if pid == self.alice_id else []
            return types.stories.PeerStories(
                stories=types.PeerStories(peer=_peer_for_entity(peer), stories=stories, max_read_id=77),
                chats=[],
                users=[self.alice] if stories else [],
            )

        if isinstance(request, functions.stories.GetStoriesByIDRequest):
            peer = request.peer
            pid = int(utils.get_peer_id(peer))
            stories = [self.alice_story] if pid == self.alice_id and 77 in (request.id or []) else []
            return types.stories.Stories(
                count=len(stories),
                stories=stories,
                chats=[],
                users=[self.alice] if stories else [],
            )

        if isinstance(request, functions.stories.GetAllStoriesRequest):
            return types.stories.AllStories(
                count=1,
                state="s1",
                peer_stories=[
                    types.PeerStories(
                        peer=types.PeerUser(user_id=self.alice.id),
                        stories=[self.alice_story],
                        max_read_id=77,
                    )
                ],
                chats=[],
                users=[self.alice],
                stealth_mode=types.StoriesStealthMode(),
            )

        if isinstance(request, functions.channels.CheckSearchPostsFloodRequest):
            return self.public_posts_flood

        if isinstance(request, functions.channels.SearchPostsRequest):
            if request.offset_id:
                return types.messages.MessagesSlice(
                    count=2,
                    messages=[self.public_post_msg_page2],
                    topics=[],
                    chats=[self.public_channel],
                    users=[],
                    next_rate=None,
                    search_flood=self.public_posts_flood,
                )
            return types.messages.MessagesSlice(
                count=2,
                messages=[self.public_post_msg_page1],
                topics=[],
                chats=[self.public_channel],
                users=[],
                next_rate=1734210000,
                search_flood=self.public_posts_flood,
            )

        if isinstance(request, functions.messages.SaveDraftRequest):
            peer = request.peer
            cid = int(utils.get_peer_id(peer))
            reply_obj = request.reply_to
            top_id = int(getattr(reply_obj, "top_msg_id", None) or 0)
            reply_msg_id = getattr(reply_obj, "reply_to_msg_id", None)
            key = (cid, top_id)
            if request.message:
                self._drafts[key] = FakeDraftRecord(
                    entity=self.entities_by_id[cid],
                    chat_id=cid,
                    message=request.message,
                    date=datetime.now(UTC),
                    reply_to_msg_id=int(reply_msg_id) if reply_msg_id is not None else None,
                    top_msg_id=top_id or None,
                )
            else:
                self._drafts.pop(key, None)
            return True

        if isinstance(request, functions.messages.GetAllDraftsRequest):
            updates: list[Any] = []
            users: list[Any] = []
            chats: list[Any] = []
            for rec in self._drafts.values():
                reply_hdr = (
                    types.InputReplyToMessage(
                        reply_to_msg_id=rec.reply_to_msg_id,
                        top_msg_id=rec.top_msg_id,
                    )
                    if rec.reply_to_msg_id is not None
                    else None
                )
                updates.append(
                    types.UpdateDraftMessage(
                        peer=_peer_for_entity(rec.entity),
                        draft=types.DraftMessage(
                            message=rec.message,
                            date=rec.date,
                            reply_to=reply_hdr,
                        ),
                        top_msg_id=rec.top_msg_id,
                    )
                )
                if isinstance(rec.entity, types.User):
                    users.append(rec.entity)
                else:
                    chats.append(rec.entity)
            return types.Updates(
                updates=updates,
                users=users,
                chats=chats,
                date=datetime.now(UTC),
                seq=1,
            )

        if isinstance(request, functions.messages.SendReactionRequest):
            return types.Updates(updates=[], users=[], chats=[], date=datetime.now(UTC), seq=1)

        raise NotImplementedError(f"Unexpected Telethon RPC request in E2E test: {type(request).__name__}")


# ---------------------------------------------------------------------------
# Test stack builders & JSON-RPC helpers
# ---------------------------------------------------------------------------

TEST_TOKEN = "e2e-secret-bearer-token"
BASE_URL = "http://127.0.0.1:8765"
MCP_HEADERS = {
    "Authorization": f"Bearer {TEST_TOKEN}",
    "Accept": "application/json, text/event-stream",
}


def make_e2e_config(
    tmp_path: Path,
    *,
    exposed_spec: str = "all",
    allowed_chat_rules: tuple[str, ...] = (),
) -> tuple[AppConfig, Path, Path]:
    """Build a full AppConfig isolated under tmp_path."""
    data_dir = tmp_path / "data"
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir(parents=True, exist_ok=True)
    audit_path = data_dir / "audit.jsonl"

    exposed_tools, allow_download, allow_file_send = parse_exposed_tools(exposed_spec)

    cfg = AppConfig(
        accounts=(
            AccountConfig(
                label="main",
                api_id=123456,
                api_hash="0123456789abcdef0123456789abcdef",
                session_string="fake-session-string",
                expected_username="ivan_owner",
            ),
        ),
        default_account="main",
        security=SecurityConfig(
            exposed_tools=exposed_tools,
            allow_media_download=allow_download,
            allow_file_send=allow_file_send,
            allowed_chat_rules=allowed_chat_rules,
            allowed_roots=(sandbox_root.resolve(),),
            server_roots_only=True,
            download_subdir="",
            audit_log_path=audit_path,
        ),
        transcribe=TranscribeConfig(),
        mirror=MirrorConfig(
            db_path=data_dir / "mirror.sqlite3",
            retention_days=90,
            boot_chats=20,
            boot_messages_per_chat=10,
            sync_enabled=True,
            periodic_refresh_sec=300,
        ),
        http=HttpConfig(
            transport="http",
            host="127.0.0.1",
            port=8765,
            http_token=TEST_TOKEN,
            allowed_hosts=("127.0.0.1:*", "localhost:*", "[::1]:*"),
            allowed_origins=("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"),
        ),
        tool_timeout_sec=15.0,
        connect_timeout_sec=5.0,
        connection_check_interval_sec=60.0,
        session_dir=tmp_path,
    )
    return cfg, sandbox_root, audit_path


async def wait_for_boot_sync(ctx: Any, *, timeout_sec: float = 3.0) -> None:
    """Wait until MirrorSyncer completes its initial boot pass."""
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while asyncio.get_running_loop().time() < deadline:
        if ctx.syncer.status().get("last_sync_utc") is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"MirrorSyncer did not finish initial boot sync within {timeout_sec}s")


async def call_tool_raw(
    http: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    req_id: int = 1,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Send a JSON-RPC tools/call request over HTTP and return the parsed JSON-RPC body."""
    resp = await http.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
        headers=headers or MCP_HEADERS,
    )
    assert resp.status_code == 200, f"{name} returned HTTP {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == req_id
    assert "error" not in body, f"JSON-RPC protocol error on {name}: {body}"
    assert body["result"].get("isError") is False, f"MCP tool execution error on {name}: {body}"
    return body


async def call_tool_json(
    http: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    req_id: int = 1,
) -> dict[str, Any]:
    """Call a tool over HTTP and parse its primary TextContent JSON envelope."""
    body = await call_tool_raw(http, name, arguments, req_id=req_id)
    content = body["result"]["content"]
    assert content and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


def read_audit_lines(audit_path: Path) -> list[dict[str, Any]]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 1 & 2. Lifespan, /healthz, Auth, Full MCP Handshake, Schemas & Annotations
# ---------------------------------------------------------------------------


class TestLifespanAuthAndHandshake:
    async def test_healthz_auth_and_full_mcp_handshake(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path)
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        app = create_http_app(server, cfg.http)

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                # 1a. /healthz works without authentication -> 200
                r_healthz = await http.get("/healthz")
                assert r_healthz.status_code == 200
                assert r_healthz.json() == {"ok": True}

                # 1b. Unauthenticated /mcp -> 401
                r_unauth = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers={"Accept": "application/json, text/event-stream"},
                )
                assert r_unauth.status_code == 401
                assert r_unauth.headers.get("www-authenticate") == "Bearer"
                assert r_unauth.json()["error"]["code"] == -32001

                # Invalid Bearer token -> 401
                r_bad_tok = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers={
                        "Authorization": "Bearer wrong-token",
                        "Accept": "application/json, text/event-stream",
                    },
                )
                assert r_bad_tok.status_code == 401

                # 2a. Full MCP handshake: initialize
                r_init = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "e2e-test-client", "version": "1.0.0"},
                        },
                    },
                    headers=MCP_HEADERS,
                )
                assert r_init.status_code == 200
                init_result = r_init.json()["result"]
                assert init_result["serverInfo"]["name"] == "telegram"
                instructions = init_result.get("instructions", "")
                assert "SQLite" in instructions
                assert "Accounts: main (default)." in instructions
                assert 'account="all"' in instructions
                assert "pragma_table_info('table')" in instructions

                # 2b. notifications/initialized
                r_notif = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=MCP_HEADERS,
                )
                assert r_notif.status_code == 202

                # 2c. tools/list -> all 10 tools with compact schemas & clean annotations
                r_list = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
                    headers=MCP_HEADERS,
                )
                assert r_list.status_code == 200
                tools = r_list.json()["result"]["tools"]
                by_name = {t["name"]: t for t in tools}

                assert set(by_name.keys()) == set(ALL_TOOLS)
                assert len(tools) == len(ALL_TOOLS)

                # Compact schema check: bounded total wire size & concise descriptions
                serialized_tools = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
                assert len(serialized_tools.encode("utf-8")) < 20_000, (
                    f"Tool schemas unexpectedly bloated: {len(serialized_tools)} bytes"
                )
                for name, t in by_name.items():
                    assert isinstance(t.get("description"), str) and 20 <= len(t["description"]) <= 450, (
                        f"Unexpected description size for {name}: {len(t.get('description', ''))}"
                    )
                    schema = t.get("inputSchema")
                    assert isinstance(schema, dict) and schema.get("type") == "object"

                # Clean ToolAnnotations check on all 10 tools
                expected_annotations: dict[str, dict[str, bool]] = {
                    "sql": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": False,
                    },
                    "chats": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "messages": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "search": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "people": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "media": {
                        # allow_media_download=True -> readOnlyHint is False
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "wait": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "batch": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "health": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "draft": {
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": True,
                    },
                    "send": {
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "idempotentHint": False,
                        "openWorldHint": True,
                    },
                    "message_action": {
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "idempotentHint": False,
                        "openWorldHint": True,
                    },
                    "triage": {
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "idempotentHint": False,
                        "openWorldHint": True,
                    },
                    "watch": {
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "idempotentHint": False,
                        "openWorldHint": True,
                    },
                }
                for name, expected in expected_annotations.items():
                    actual = by_name[name].get("annotations") or {}
                    for k, v in expected.items():
                        assert actual.get(k) is v, f"{name}.annotations.{k} expected {v}, got {actual.get(k)}"

        # Verify clean shutdown
        assert clients["main"].disconnected is True
        assert clients["main"].handlers == []
        assert ctx.syncer.status()["running"] is False


# ---------------------------------------------------------------------------
# 3. Direct Stateless POST /mcp tools/call (stateless script style)
# ---------------------------------------------------------------------------


class TestStatelessDirectCalls:
    async def test_stateless_tools_call_without_initialize_or_session_id(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path)
        server, ctx = build_server(cfg, client_factory=RealisticFakeTelegramClient)
        app = create_http_app(server, cfg.http)

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)

            # Fresh client: never calls initialize, never passes Mcp-Session-Id
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                assert "Mcp-Session-Id" not in MCP_HEADERS

                r1 = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 101,
                        "method": "tools/call",
                        "params": {"name": "health", "arguments": {}},
                    },
                    headers=MCP_HEADERS,
                )
                assert r1.status_code == 200
                assert "mcp-session-id" not in {k.lower() for k in r1.headers}
                payload1 = json.loads(r1.json()["result"]["content"][0]["text"])
                assert payload1["ok"] is True
                assert payload1["data"]["accounts"][0]["ready"] is True

                # Second independent stateless call on a separate client
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=BASE_URL,
                ) as http2:
                    r2 = await http2.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 102,
                            "method": "tools/call",
                            "params": {
                                "name": "chats",
                                "arguments": {"limit": 10},
                            },
                        },
                        headers=MCP_HEADERS,
                    )
                    assert r2.status_code == 200
                    payload2 = json.loads(r2.json()["result"]["content"][0]["text"])
                    assert payload2["ok"] is True
                    assert len(payload2["data"]["chats"]) == 3


# ---------------------------------------------------------------------------
# 4. Full Workflow Across All 10 Tools Over HTTP
# ---------------------------------------------------------------------------


class TestFullTenToolWorkflowOverHttp:
    async def test_all_ten_tools_end_to_end(self, tmp_path: Path) -> None:
        cfg, sandbox_root, audit_path = make_e2e_config(tmp_path)
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        app = create_http_app(server, cfg.http)

        # Prepare files for tg_send allowlist test
        allowed_file = sandbox_root / "weekly_report.txt"
        allowed_file.write_text("Quarterly summary metrics\n", encoding="utf-8")

        outside_dir = tmp_path / "outside"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_file = outside_dir / "private_key.pem"
        outside_file.write_text("TOP-SECRET-DATA", encoding="utf-8")

        req_seq = 0

        def next_id() -> int:
            nonlocal req_seq
            req_seq += 1
            return req_seq

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)
            fake_client = clients["main"]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                # -----------------------------------------------------------
                # 1. tg_health: connected accounts, mirror stats, syncer, FloodGate
                # -----------------------------------------------------------
                health = await call_tool_json(http, "health", {}, req_id=next_id())
                assert health["ok"] is True
                hdata = health["data"]

                assert hdata["default_account"] == "main"
                assert len(hdata["accounts"]) == 1
                acc_status = hdata["accounts"][0]
                assert acc_status["account"] == "main"
                assert acc_status["connected"] is True
                assert acc_status["authorized"] is True
                assert acc_status["ready"] is True
                assert acc_status["username"] == "ivan_owner"
                assert acc_status["is_premium"] is True

                assert hdata["mirror"]["accounts"] >= 1
                assert hdata["mirror"]["chats"] == 3
                assert hdata["mirror"]["messages"] >= 5
                assert hdata["mirror"]["db_size_bytes"] > 0
                assert "main" in hdata["mirror"]["per_account"]
                assert hdata["mirror_config"]["boot_chats"] == cfg.mirror.boot_chats
                assert hdata["mirror_config"]["boot_messages_per_chat"] == cfg.mirror.boot_messages_per_chat
                assert hdata["mirror_config"]["retention_days"] == cfg.mirror.retention_days
                assert hdata["mirror_config"]["periodic_refresh_sec"] == cfg.mirror.periodic_refresh_sec
                assert hdata["event_bus"]["boot_id"] == ctx.bus.boot_id
                assert isinstance(hdata["event_bus"]["last_seq"], int)
                assert isinstance(hdata["event_bus"]["buffered"], int)

                assert hdata["syncer"]["enabled"] is True
                assert hdata["syncer"]["running"] is True
                assert hdata["syncer"]["last_sync_utc"] is not None
                assert hdata["syncer"]["last_error"] is None

                assert "main" in hdata["floodgate"]
                for cat in (
                    "dialogs",
                    "history",
                    "search",
                    "public_search",
                    "resolve",
                    "media",
                    "draft",
                    "write",
                ):
                    budget = hdata["floodgate"]["main"][cat]
                    assert budget["max_calls"] > 0
                    assert 0 <= budget["remaining"] <= budget["max_calls"]
                # Boot scans have their own budget, leaving all interactive dialog slots free.
                assert (
                    hdata["floodgate"]["main"]["dialogs"]["remaining"]
                    == hdata["floodgate"]["main"]["dialogs"]["max_calls"]
                )
                assert (
                    hdata["floodgate"]["main"]["sync_dialogs"]["remaining"]
                    < hdata["floodgate"]["main"]["sync_dialogs"]["max_calls"]
                )

                # -----------------------------------------------------------
                # 2. tg_chats: dialog list syncs into SQLite + single-chat inspect
                # -----------------------------------------------------------
                chats_list = await call_tool_json(
                    http,
                    "chats",
                    {"include_last_message": True, "limit": 20, "sync_to_db": True},
                    req_id=next_id(),
                )
                assert chats_list["ok"] is True
                returned_ids = {c["id"] for c in chats_list["data"]["chats"]}
                assert returned_ids == {
                    fake_client.alice_id,
                    fake_client.work_group_id,
                    fake_client.muted_channel_id,
                }
                assert chats_list["meta"]["account"] == "main"
                assert chats_list["meta"]["rate_limit"]["category"] == "dialogs"

                # Single-chat inspect with include=["full"]
                chat_inspect = await call_tool_json(
                    http,
                    "chats",
                    {"chat": fake_client.work_group_id, "include": ["full"]},
                    req_id=next_id(),
                )
                assert chat_inspect["ok"] is True
                cdata = chat_inspect["data"]
                assert cdata["id"] == fake_client.work_group_id
                assert cdata["type"] == "supergroup"
                assert cdata["title"] == "Команда Продукта"
                assert cdata["about"] == "Рабочий чат команды gramgrep"
                assert cdata["participants_count"] == 25
                assert cdata["online_count"] == 7

                # -----------------------------------------------------------
                # 3. tg_messages: fetch messages (including muted channel msg 301) & verify SQLite upsert
                # -----------------------------------------------------------
                # Confirm muted channel's older msg 301 is NOT yet in mirror (boot sync skipped muted backfill)
                pre_check = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": "SELECT msg_id FROM messages WHERE chat_id = ? AND msg_id = ?",
                        "params": [fake_client.muted_channel_id, 301],
                    },
                    req_id=next_id(),
                )
                assert pre_check["ok"] is True
                assert pre_check["data"]["rows"] == []

                muted_msgs = await call_tool_json(
                    http,
                    "messages",
                    {"chat": fake_client.muted_channel_id, "limit": 10, "sync_to_db": True},
                    req_id=next_id(),
                )
                assert muted_msgs["ok"] is True
                assert muted_msgs["meta"]["order"] == "desc"
                fetched_ids = [m["id"] for m in muted_msgs["data"]["messages"]]
                assert 301 in fetched_ids and 302 in fetched_ids
                muted_meta = ctx.mirror.get_chat_sync_meta("main", fake_client.muted_channel_id)
                assert muted_meta is not None and muted_meta["synced_messages_count"] >= 2

                # Also fetch Alice DM messages
                alice_msgs = await call_tool_json(
                    http,
                    "messages",
                    {"chat": fake_client.alice_id, "limit": 10, "sync_to_db": True},
                    req_id=next_id(),
                )
                assert alice_msgs["ok"] is True
                assert {m["id"] for m in alice_msgs["data"]["messages"]} == {101, 102, 103}

                # -----------------------------------------------------------
                # 4. tg_sql: real SQL JOIN (chats + messages) & Cyrillic FTS5 MATCH
                # -----------------------------------------------------------
                join_res = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": (
                            "SELECT c.title, c.chat_type, m.msg_id, m.text "
                            "FROM messages m "
                            "JOIN chats c ON c.account = m.account AND c.chat_id = m.chat_id "
                            "WHERE m.msg_id IN (101, 201, 301) "
                            "ORDER BY m.msg_id ASC"
                        ),
                    },
                    req_id=next_id(),
                )
                assert join_res["ok"] is True
                assert join_res["data"]["columns"] == ["title", "chat_type", "msg_id", "text"]
                join_rows = join_res["data"]["rows"]
                assert len(join_rows) == 3
                assert join_rows[0][0] == "Алиса Волкова"
                assert join_rows[0][2] == 101
                assert join_rows[1][0] == "Команда Продукта"
                assert join_rows[1][2] == 201
                assert join_rows[2][0] == "Архив Заметок"
                assert join_rows[2][2] == 301

                # Cyrillic FTS5 MATCH query against synced + upserted messages
                fts_res = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": (
                            "SELECT c.title, m.msg_id, m.text "
                            "FROM messages_fts f "
                            "JOIN messages m ON m.rowid = f.rowid "
                            "JOIN chats c ON c.account = m.account AND c.chat_id = m.chat_id "
                            "WHERE messages_fts MATCH ? "
                            "ORDER BY m.msg_id ASC"
                        ),
                        "params": ["разработчик OR архивная"],
                    },
                    req_id=next_id(),
                )
                assert fts_res["ok"] is True
                fts_ids = [row[1] for row in fts_res["data"]["rows"]]
                assert fts_ids == [101, 301]

                # Read-only SQL guard blocks writes
                sql_write = await call_tool_json(
                    http,
                    "sql",
                    {"sql": "DELETE FROM messages WHERE msg_id = 101"},
                    req_id=next_id(),
                )
                assert sql_write["ok"] is False
                assert sql_write["error"]["code"] == "SQL_FORBIDDEN"

                # -----------------------------------------------------------
                # 5. Live events -> tg_wait(settle_sec=0.05) + immediate tg_sql visibility
                # -----------------------------------------------------------
                wait_task = asyncio.create_task(
                    call_tool_json(
                        http,
                        "wait",
                        {
                            "account": "main",
                            "after_seq": -1,
                            "settle_sec": 0.05,
                            "timeout": 5.0,
                            "include_text": True,
                        },
                        req_id=next_id(),
                    )
                )
                # Let tg_wait enter EventBus.wait()
                await asyncio.sleep(0.05)

                live_text_1 = "Срочный сигнал: проверить живую доставку события в зеркало!"
                live_text_2 = "Второе сообщение в быстрой серии для settle_sec."
                emitted_1 = await fake_client.emit_new_message(
                    chat_entity=fake_client.alice,
                    sender=fake_client.alice,
                    text=live_text_1,
                )
                await asyncio.sleep(0.01)
                emitted_2 = await fake_client.emit_new_message(
                    chat_entity=fake_client.alice,
                    sender=fake_client.alice,
                    text=live_text_2,
                )

                wait_res = await wait_task
                assert wait_res["ok"] is True
                wdata = wait_res["data"]
                assert wdata["settled"] is True
                assert wdata["boot_id"]
                assert wdata["last_seq"] >= 2
                assert len(wdata["events"]) == 2

                ev1, ev2 = wdata["events"]
                assert ev1["kind"] == "new"
                assert ev1["chat_id"] == fake_client.alice_id
                assert ev1["msg_id"] == emitted_1.id
                assert ev1["text"] == live_text_1
                assert ev1["sender_name"] == "Алиса Волкова"
                assert ev1["addressed"] is True
                assert ev2["msg_id"] == emitted_2.id
                assert ev2["text"] == live_text_2

                # Immediately query SQLite mirror via tg_sql + Cyrillic FTS5
                live_sql = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": (
                            "SELECT m.msg_id, m.text, c.last_msg_id "
                            "FROM messages_fts f "
                            "JOIN messages m ON m.rowid = f.rowid "
                            "JOIN chats c ON c.account = m.account AND c.chat_id = m.chat_id "
                            "WHERE messages_fts MATCH ?"
                        ),
                        "params": ["доставку"],
                    },
                    req_id=next_id(),
                )
                assert live_sql["ok"] is True
                assert len(live_sql["data"]["rows"]) == 1
                assert live_sql["data"]["rows"][0][0] == emitted_1.id
                assert live_sql["data"]["rows"][0][1] == live_text_1
                assert live_sql["data"]["rows"][0][2] == emitted_2.id

                # Live edit + delete resume cleanly via after_seq + boot_id and update FTS5 / is_deleted
                last_seq = wdata["last_seq"]
                boot_id = wdata["boot_id"]
                edited_text = "Отредактированный сигнал: обновлённый маркер переиндексации."
                await fake_client.emit_edit_message(
                    chat_entity=fake_client.alice,
                    sender=fake_client.alice,
                    msg_id=emitted_1.id,
                    new_text=edited_text,
                )
                await fake_client.emit_delete_messages(
                    chat_entity=fake_client.alice,
                    deleted_ids=[emitted_2.id],
                )
                resume_wait = await call_tool_json(
                    http,
                    "wait",
                    {
                        "account": "main",
                        "kinds": ["edit", "delete"],
                        "after_seq": last_seq,
                        "boot_id": boot_id,
                        "settle_sec": 0.0,
                        "timeout": 2.0,
                        "include_text": True,
                    },
                    req_id=next_id(),
                )
                assert resume_wait["ok"] is True
                assert resume_wait["data"]["reset"] is False
                assert [e["kind"] for e in resume_wait["data"]["events"]] == ["edit", "delete"]
                assert resume_wait["data"]["events"][0]["text"] == edited_text
                assert resume_wait["data"]["events"][1]["msg_id"] == emitted_2.id

                # Confirm FTS5 updated for edited message and is_deleted=1 set for deleted message
                fts_edited = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": (
                            "SELECT m.msg_id, m.text "
                            "FROM messages_fts f JOIN messages m ON m.rowid = f.rowid "
                            "WHERE messages_fts MATCH ?"
                        ),
                        "params": ["переиндексации"],
                    },
                    req_id=next_id(),
                )
                assert fts_edited["data"]["rows"] == [[emitted_1.id, edited_text]]

                del_check = await call_tool_json(
                    http,
                    "sql",
                    {
                        "sql": "SELECT is_deleted FROM messages WHERE chat_id = ? AND msg_id = ?",
                        "params": [fake_client.alice_id, emitted_2.id],
                    },
                    req_id=next_id(),
                )
                assert del_check["data"]["rows"] == [[1]]

                # -----------------------------------------------------------
                # 6. tg_people: resolve, profile, photos, stories
                # -----------------------------------------------------------
                p_resolve = await call_tool_json(
                    http,
                    "people",
                    {"action": "resolve", "query": "@alice_dev"},
                    req_id=next_id(),
                )
                assert p_resolve["ok"] is True
                assert p_resolve["data"]["id"] == fake_client.alice_id
                assert p_resolve["data"]["username"] == "alice_dev"
                assert p_resolve["data"]["name"] == "Алиса Волкова"
                assert p_resolve["data"]["status"] == "recently"
                assert p_resolve["data"]["premium"] is True

                p_profile = await call_tool_json(
                    http,
                    "people",
                    {"action": "profile", "query": "@alice_dev"},
                    req_id=next_id(),
                )
                assert p_profile["ok"] is True
                assert p_profile["data"]["about"] == "Python & Telegram architect"
                assert p_profile["data"]["common_chats_count"] == 3
                assert p_profile["data"]["photos_count"] == 2

                p_photos = await call_tool_json(
                    http,
                    "people",
                    {"action": "photos", "query": "@alice_dev"},
                    req_id=next_id(),
                )
                assert p_photos["ok"] is True
                assert p_photos["data"]["peer_id"] == fake_client.alice_id
                assert len(p_photos["data"]["photos"]) == 2
                assert p_photos["data"]["photos"][0]["id"] == 88101
                assert p_photos["data"]["photos"][1]["index"] == 1

                p_stories = await call_tool_json(
                    http,
                    "people",
                    {"action": "stories", "query": "@alice_dev", "story_scope": "active"},
                    req_id=next_id(),
                )
                assert p_stories["ok"] is True
                assert p_stories["data"]["story_scope"] == "active"
                assert len(p_stories["data"]["stories"]) == 1
                st = p_stories["data"]["stories"][0]
                assert st["story_id"] == 77
                assert st["caption"] == "Релиз gramgrep v1 в продакшн"
                assert st["media_type"] == "photo"
                assert st["views"] == 42
                assert st["forwards"] == 3

                p_feed = await call_tool_json(
                    http,
                    "people",
                    {"action": "stories", "story_scope": "feed"},
                    req_id=next_id(),
                )
                assert p_feed["ok"] is True
                assert len(p_feed["data"]["stories"]) == 1
                assert p_feed["data"]["stories"][0]["story_id"] == 77

                # -----------------------------------------------------------
                # 7. tg_media: view (text JSON + base64 JPEG), sheet, & download into sandbox
                # -----------------------------------------------------------
                view_raw = await call_tool_raw(
                    http,
                    "media",
                    {"chat": fake_client.alice_id, "msg_id": 102, "action": "view"},
                    req_id=next_id(),
                )
                view_content = view_raw["result"]["content"]
                assert len(view_content) == 2

                text_part, image_part = view_content[0], view_content[1]
                assert text_part["type"] == "text"
                view_meta = json.loads(text_part["text"])
                assert view_meta["ok"] is True
                assert view_meta["data"]["target_type"] == "message"
                assert view_meta["data"]["target"] == "msg_102"
                assert view_meta["data"]["width"] == 640
                assert view_meta["data"]["height"] == 480
                assert view_meta["data"]["caption"] == "Скриншот архитектуры сервиса"

                assert image_part["type"] == "image"
                assert image_part["mimeType"] == "image/jpeg"
                jpeg_bytes = base64.b64decode(image_part["data"])
                assert jpeg_bytes.startswith(b"\xff\xd8\xff"), "Inline image must be valid JPEG"
                with PILImage.open(io.BytesIO(jpeg_bytes)) as decoded_img:
                    assert decoded_img.format == "JPEG"
                    assert decoded_img.size == (640, 480)

                # Contact sheet over HTTP also returns text JSON + inline JPEG
                sheet_raw = await call_tool_raw(
                    http,
                    "media",
                    {"chat": fake_client.alice_id, "story_ids": [77], "action": "sheet"},
                    req_id=next_id(),
                )
                sheet_content = sheet_raw["result"]["content"]
                assert len(sheet_content) == 2
                assert sheet_content[0]["type"] == "text"
                assert json.loads(sheet_content[0]["text"])["data"]["labels"] == ["story#77"]
                assert sheet_content[1]["type"] == "image"
                assert sheet_content[1]["mimeType"] == "image/jpeg"
                assert base64.b64decode(sheet_content[1]["data"]).startswith(b"\xff\xd8\xff")

                # Download media into sandboxed subdir
                dl_res = await call_tool_json(
                    http,
                    "media",
                    {
                        "chat": fake_client.alice_id,
                        "msg_id": 102,
                        "action": "download",
                        "subdir": "exports",
                    },
                    req_id=next_id(),
                )
                assert dl_res["ok"] is True
                dl_path = Path(dl_res["data"]["path"])
                assert dl_path.exists()
                assert dl_path.is_relative_to(sandbox_root / "exports")
                assert dl_path.read_bytes() == fake_client.sample_png
                assert dl_res["data"]["size"] == len(fake_client.sample_png)

                # Download traversal rejected cleanly
                dl_escape = await call_tool_json(
                    http,
                    "media",
                    {
                        "chat": fake_client.alice_id,
                        "msg_id": 102,
                        "action": "download",
                        "subdir": "../outside",
                    },
                    req_id=next_id(),
                )
                assert dl_escape["ok"] is False
                assert dl_escape["error"]["code"] == "INVALID_SUBDIR"

                # -----------------------------------------------------------
                # 8. tg_search: public_posts check_only=True + actual search + pagination + Stars guard
                # -----------------------------------------------------------
                search_reqs_before = sum(
                    1
                    for r in fake_client.rpc_requests
                    if isinstance(r, functions.channels.SearchPostsRequest)
                )
                check_res = await call_tool_json(
                    http,
                    "search",
                    {"query": "Python", "scope": "public_posts", "check_only": True},
                    req_id=next_id(),
                )
                assert check_res["ok"] is True
                assert check_res["data"]["scope"] == "public_posts"
                assert check_res["data"]["results"] == []
                assert check_res["data"]["quota"]["total_daily"] == 10
                assert check_res["data"]["quota"]["remains"] == 7
                assert check_res["data"]["quota"]["stars_amount"] == 10
                assert check_res["data"]["quota"]["query_is_free"] is False
                # check_only=True MUST NOT invoke SearchPostsRequest
                search_reqs_after_check = sum(
                    1
                    for r in fake_client.rpc_requests
                    if isinstance(r, functions.channels.SearchPostsRequest)
                )
                assert search_reqs_after_check == search_reqs_before

                # Actual search spends a free slot and returns public posts + pagination cursor
                pub_res = await call_tool_json(
                    http,
                    "search",
                    {"query": "Python", "scope": "public_posts", "check_only": False, "limit": 5},
                    req_id=next_id(),
                )
                assert pub_res["ok"] is True
                assert pub_res["data"]["scope"] == "public_posts"
                assert pub_res["data"]["quota"]["remains"] == 7
                assert len(pub_res["data"]["results"]) == 1
                post = pub_res["data"]["results"][0]
                assert post["id"] == 9001
                assert post["chat_title"] == "Python Вакансии"
                assert post["link"] == "https://t.me/py_jobs_ru/9001"
                assert post["views"] == 1500
                assert pub_res["meta"]["truncated"] is True
                cursor = pub_res["meta"]["next_cursor"]
                assert cursor

                # Paginate using next_cursor
                pub_page2 = await call_tool_json(
                    http,
                    "search",
                    {
                        "query": "Python",
                        "scope": "public_posts",
                        "check_only": False,
                        "cursor": cursor,
                        "limit": 5,
                    },
                    req_id=next_id(),
                )
                assert pub_page2["ok"] is True
                assert len(pub_page2["data"]["results"]) == 1
                assert pub_page2["data"]["results"][0]["id"] == 9000
                assert pub_page2["meta"]["truncated"] is False

                # Stars guardrail: when remains=0 and query_is_free=False, MUST NOT call SearchPostsRequest
                fake_client.public_posts_flood = types.SearchPostsFlood(
                    total_daily=10,
                    remains=0,
                    stars_amount=10,
                    query_is_free=False,
                    wait_till=None,
                )
                reqs_before_guard = sum(
                    1
                    for r in fake_client.rpc_requests
                    if isinstance(r, functions.channels.SearchPostsRequest)
                )
                stars_guard = await call_tool_json(
                    http,
                    "search",
                    {"query": "Python", "scope": "public_posts", "check_only": False},
                    req_id=next_id(),
                )
                assert stars_guard["ok"] is True
                assert stars_guard["data"]["scope"] == "public_posts"
                assert stars_guard["data"]["results"] == []
                assert stars_guard["data"]["reason"] == "no_free_search_slots"
                reqs_after_guard = sum(
                    1
                    for r in fake_client.rpc_requests
                    if isinstance(r, functions.channels.SearchPostsRequest)
                )
                assert reqs_after_guard == reqs_before_guard

                # -----------------------------------------------------------
                # 9. tg_draft: save -> list -> clear + mirror + audit.jsonl
                # -----------------------------------------------------------
                draft_secret_text = "Черновик ответа: секретный_маркер_черновика_777"
                d_save = await call_tool_json(
                    http,
                    "draft",
                    {
                        "action": "save",
                        "chat": fake_client.alice_id,
                        "text": draft_secret_text,
                        "reply_to": 101,
                    },
                    req_id=next_id(),
                )
                assert d_save["ok"] is True
                assert d_save["data"]["saved"] is True
                assert d_save["data"]["chat_id"] == fake_client.alice_id
                assert d_save["data"]["reply_to"] == 101

                d_list1 = await call_tool_json(
                    http,
                    "draft",
                    {"action": "list"},
                    req_id=next_id(),
                )
                assert d_list1["ok"] is True
                assert len(d_list1["data"]["drafts"]) == 1
                assert d_list1["data"]["drafts"][0]["chat_id"] == fake_client.alice_id
                assert d_list1["data"]["drafts"][0]["text"] == draft_secret_text
                assert d_list1["data"]["drafts"][0]["reply_to"] == 101

                # Draft also mirrored into SQLite drafts table
                draft_sql = await call_tool_json(
                    http,
                    "sql",
                    {"sql": "SELECT chat_id, text, reply_to_id FROM drafts"},
                    req_id=next_id(),
                )
                assert draft_sql["ok"] is True
                assert draft_sql["data"]["rows"] == [[fake_client.alice_id, draft_secret_text, 101]]

                d_clear = await call_tool_json(
                    http,
                    "draft",
                    {"action": "clear", "chat": fake_client.alice_id},
                    req_id=next_id(),
                )
                assert d_clear["ok"] is True
                assert d_clear["data"]["cleared"] is True

                # Draft immediately removed from SQLite mirror before list is called
                draft_sql_after = await call_tool_json(
                    http,
                    "sql",
                    {"sql": "SELECT chat_id FROM drafts"},
                    req_id=next_id(),
                )
                assert draft_sql_after["ok"] is True
                assert draft_sql_after["data"]["rows"] == []

                d_list2 = await call_tool_json(
                    http,
                    "draft",
                    {"action": "list"},
                    req_id=next_id(),
                )
                assert d_list2["ok"] is True
                assert d_list2["data"]["drafts"] == []

                # -----------------------------------------------------------
                # 10. tg_send: text + allowed file + outside-root rejection + audit.jsonl
                # -----------------------------------------------------------
                msg_secret_text = "Отчёт готов: приватный_текст_сообщения_999"
                s_text = await call_tool_json(
                    http,
                    "send",
                    {
                        "chat": fake_client.alice_id,
                        "text": msg_secret_text,
                        "parse_mode": "md",
                        "silent": True,
                    },
                    req_id=next_id(),
                )
                assert s_text["ok"] is True
                assert s_text["data"]["sent"] is True
                assert s_text["data"]["chat_id"] == fake_client.alice_id
                assert s_text["data"]["message_id"] == fake_client.sent_messages[-1]["message_id"]
                assert fake_client.sent_messages[-1]["parse_mode"] == "md"
                assert fake_client.sent_messages[-1]["silent"] is True

                s_file = await call_tool_json(
                    http,
                    "send",
                    {
                        "chat": fake_client.alice_id,
                        "file_path": str(allowed_file),
                        "text": "Отчёт во вложении",
                    },
                    req_id=next_id(),
                )
                assert s_file["ok"] is True
                assert s_file["data"]["sent"] is True
                assert len(fake_client.sent_files) == 1
                assert Path(fake_client.sent_files[0]["file"]) == allowed_file.resolve()
                assert fake_client.sent_files[0]["caption"] == "Отчёт во вложении"

                # Outside-root file path MUST be rejected cleanly before sending
                s_bad_file = await call_tool_json(
                    http,
                    "send",
                    {
                        "chat": fake_client.alice_id,
                        "file_path": str(outside_file),
                        "text": "Should fail",
                    },
                    req_id=next_id(),
                )
                assert s_bad_file["ok"] is False
                assert s_bad_file["error"]["code"] == "PATH_OUTSIDE_ROOTS"
                assert len(fake_client.sent_files) == 1  # Not sent!

                # Reactions over HTTP: set big reaction and clear it
                s_react = await call_tool_json(
                    http,
                    "send",
                    {
                        "chat": fake_client.alice_id,
                        "msg_id": s_text["data"]["message_id"],
                        "reaction": "😆",
                        "big": True,
                    },
                    req_id=next_id(),
                )
                assert s_react["ok"] is True
                assert s_react["data"]["reacted"] is True
                assert s_react["data"]["removed"] is False
                assert s_react["data"]["reactions"] == ["😆"]
                assert s_react["data"]["big"] is True

                s_unreact = await call_tool_json(
                    http,
                    "send",
                    {
                        "chat": fake_client.alice_id,
                        "msg_id": s_text["data"]["message_id"],
                        "remove_reaction": True,
                    },
                    req_id=next_id(),
                )
                assert s_unreact["ok"] is True
                assert s_unreact["data"]["reacted"] is False
                assert s_unreact["data"]["removed"] is True
                assert s_unreact["data"]["reactions"] == []

                # Verify audit.jsonl records all write actions & never logs raw message bodies
                audit_raw = audit_path.read_text(encoding="utf-8")
                assert draft_secret_text not in audit_raw
                assert msg_secret_text not in audit_raw

                entries = read_audit_lines(audit_path)
                assert sum(e["ok"] is None for e in entries) == 8
                entries = [e for e in entries if e["ok"] is not None]
                assert [(e["tool"], e["action"], e["ok"]) for e in entries[:2]] == [
                    ("media", "download", True),
                    ("media", "download", False),
                ]
                entries = entries[2:]
                assert [(e["tool"], e["action"], e["ok"]) for e in entries] == [
                    ("draft", "save", True),
                    ("draft", "clear", True),
                    ("send", "send_message", True),
                    ("send", "send_file", True),
                    ("send", "send_file", False),
                    ("send", "send_reaction", True),
                    ("send", "remove_reaction", True),
                ]
                assert entries[0]["detail"]["chars"] == len(draft_secret_text)
                assert entries[2]["detail"]["message_id"] == s_text["data"]["message_id"]
                assert entries[3]["detail"]["files"] == 1
                assert "weekly_report.txt" not in audit_raw
                assert entries[4]["detail"]["error"] == "PATH_OUTSIDE_ROOTS"
                assert entries[5]["detail"]["reaction_count"] == 1
                assert entries[5]["detail"]["big"] is True
                assert entries[6]["detail"]["removed"] is True


# ---------------------------------------------------------------------------
# 4b. Security Policies Over Real HTTP Stack (read-only & chat allowlist)
# ---------------------------------------------------------------------------


class TestSecurityPoliciesOverHttp:
    async def test_read_only_mode_hides_write_tools_and_blocks_download(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path, exposed_spec="read-only")
        server, ctx = build_server(cfg, client_factory=RealisticFakeTelegramClient)
        app = create_http_app(server, cfg.http)

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                r_list = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers=MCP_HEADERS,
                )
                assert r_list.status_code == 200
                tools = {t["name"]: t for t in r_list.json()["result"]["tools"]}
                assert set(tools.keys()) == set(READ_TOOLS)
                assert "draft" not in tools
                assert "send" not in tools
                # In read-only mode, allow_media_download=False so tg_media is readOnlyHint=True
                assert tools["media"]["annotations"]["readOnlyHint"] is True

                dl_blocked = await call_tool_json(
                    http,
                    "media",
                    {"chat": 2001, "msg_id": 102, "action": "download"},
                    req_id=2,
                )
                assert dl_blocked["ok"] is False
                assert dl_blocked["error"]["code"] == "DOWNLOAD_DISABLED"

    async def test_chat_allowlist_enforced_across_sql_reads_writes_and_live_events(
        self, tmp_path: Path
    ) -> None:
        cfg, _, audit_path = make_e2e_config(tmp_path, allowed_chat_rules=("2001",))
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        app = create_http_app(server, cfg.http)

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)
            fake_client = clients["main"]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                # tg_sql is omitted from tools/list whenever a chat allowlist is active
                listed = await http.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers=MCP_HEADERS,
                )
                assert listed.status_code == 200
                listed_names = {t["name"] for t in listed.json()["result"]["tools"]}
                assert "sql" not in listed_names
                sql_call = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 101,
                        "method": "tools/call",
                        "params": {"name": "sql", "arguments": {"sql": "SELECT 1"}},
                    },
                    headers=MCP_HEADERS,
                )
                assert sql_call.status_code == 200
                assert sql_call.json()["result"]["isError"] is True

                # tg_chats only exposes Alice (2001)
                chats_res = await call_tool_json(http, "chats", {"limit": 20}, req_id=2)
                assert chats_res["ok"] is True
                assert [c["id"] for c in chats_res["data"]["chats"]] == [fake_client.alice_id]

                # tg_messages on disallowed chat is rejected
                msg_denied = await call_tool_json(
                    http,
                    "messages",
                    {"chat": fake_client.work_group_id},
                    req_id=3,
                )
                assert msg_denied["ok"] is False
                assert msg_denied["error"]["code"] == "CHAT_ACCESS_DENIED"

                # tg_send on disallowed chat is rejected & audited
                send_denied = await call_tool_json(
                    http,
                    "send",
                    {"chat": fake_client.work_group_id, "text": "blocked"},
                    req_id=4,
                )
                assert send_denied["ok"] is False
                assert send_denied["error"]["code"] == "CHAT_ACCESS_DENIED"
                assert fake_client.sent_messages == []

                audit_entries = read_audit_lines(audit_path)
                assert len(audit_entries) == 1
                assert audit_entries[0]["ok"] is False
                assert audit_entries[0]["detail"]["error"] == "CHAT_ACCESS_DENIED"

                # Live event on disallowed chat is dropped; live event on allowed chat is delivered
                seq_before = ctx.bus.last_seq
                await fake_client.emit_new_message(
                    chat_entity=fake_client.work_group,
                    sender=fake_client.alice,
                    text="disallowed group message",
                )
                assert ctx.bus.last_seq == seq_before

                await fake_client.emit_new_message(
                    chat_entity=fake_client.alice,
                    sender=fake_client.alice,
                    text="allowed dm message",
                )
                wait_res = await call_tool_json(
                    http,
                    "wait",
                    {"after_seq": seq_before, "timeout": 1.0, "include_text": True},
                    req_id=5,
                )
                assert wait_res["ok"] is True
                assert len(wait_res["data"]["events"]) == 1
                assert wait_res["data"]["events"][0]["chat_id"] == fake_client.alice_id
                assert wait_res["data"]["events"][0]["text"] == "allowed dm message"


# ---------------------------------------------------------------------------
# 5. Clean Lifespan Shutdown Verification (no leaked tasks / warnings)
# ---------------------------------------------------------------------------


class TestCleanLifespanShutdown:
    async def test_lifespan_shutdown_leaves_no_pending_tasks_or_warnings(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path)
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        app = create_http_app(server, cfg.http)

        current = asyncio.current_task()
        tasks_before = {t for t in asyncio.all_tasks() if t is not current and not t.done()}

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)

            async with app.router.lifespan_context(app):
                await wait_for_boot_sync(ctx)

                # Confirm background tasks are actually running while lifespan is open
                active_names = {t.get_name() for t in asyncio.all_tasks() if not t.done()}
                assert "gramgrep-connection-monitor" in active_names
                assert "gramgrep-mirror-sync" in active_names

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=BASE_URL,
                ) as http:
                    res = await call_tool_json(http, "health", {})
                    assert res["ok"] is True

            # Give the event loop a tick to finalize any cancelled callbacks
            await asyncio.sleep(0)

        tasks_after = {t for t in asyncio.all_tasks() if t is not current and not t.done()}
        leaked = tasks_after - tasks_before
        assert not leaked, (
            f"Leaked background tasks after lifespan shutdown: {[t.get_name() for t in leaked]}"
        )

        assert ctx.syncer.status()["running"] is False
        assert clients["main"].disconnected is True
        assert clients["main"].handlers == []
        assert ctx.mirror._closed is True

        pending_warnings = [
            str(w.message)
            for w in caught
            if "pending" in str(w.message).lower() or "never awaited" in str(w.message).lower()
        ]
        assert not pending_warnings, f"Unexpected asyncio RuntimeWarnings on shutdown: {pending_warnings}"


# ---------------------------------------------------------------------------
# 6. MCP 2026-07-28 Protocol, Cache Hints, Resources & Subscription Bus
# ---------------------------------------------------------------------------


_META_2026_07_28 = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


class TestMcpV2ProtocolResourcesAndSubscriptions:
    async def test_2026_07_28_tools_list_discover_resources_and_cors(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path)
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        app = create_http_app(server, cfg.http)

        headers_2026 = {
            "Authorization": f"Bearer {TEST_TOKEN}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        }

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                # OPTIONS /mcp exposes 2026-07-28 routing headers
                r_opt = await http.options(
                    "/mcp",
                    headers={
                        "Origin": "http://localhost:3000",
                        "Access-Control-Request-Method": "POST",
                    },
                )
                assert r_opt.status_code == 204
                allow_hdrs = r_opt.headers.get("access-control-allow-headers", "")
                assert "Mcp-Method" in allow_hdrs
                assert "Mcp-Name" in allow_hdrs

                # 1. tools/list with 2026-07-28 returns SEP-2549 cache hints + camelCase ToolAnnotations
                r_tools = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/list",
                        "params": {"_meta": _META_2026_07_28},
                    },
                    headers={**headers_2026, "Mcp-Method": "tools/list"},
                )
                assert r_tools.status_code == 200
                tools_res = r_tools.json()["result"]
                assert tools_res["ttlMs"] == 300_000
                assert tools_res["cacheScope"] == "private"
                by_name = {t["name"]: t for t in tools_res["tools"]}
                assert by_name["sql"]["annotations"] == {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                }

                # 2. server/discover works with 2026-07-28 + cache hints + subscriptions capability
                r_disc = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "server/discover",
                        "params": {"_meta": _META_2026_07_28},
                    },
                    headers={**headers_2026, "Mcp-Method": "server/discover"},
                )
                assert r_disc.status_code == 200
                disc_res = r_disc.json()["result"]
                assert "2026-07-28" in disc_res["supportedVersions"]
                assert disc_res["ttlMs"] == 300_000
                assert disc_res["cacheScope"] == "private"
                assert disc_res["capabilities"]["resources"]["subscribe"] is True

                # 3. resources/list exposes all 3 resources + cache hints
                r_res_list = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "resources/list",
                        "params": {"_meta": _META_2026_07_28},
                    },
                    headers={**headers_2026, "Mcp-Method": "resources/list"},
                )
                assert r_res_list.status_code == 200
                res_list = r_res_list.json()["result"]
                assert res_list["ttlMs"] == 300_000
                assert res_list["cacheScope"] == "private"
                uris = {r["uri"] for r in res_list["resources"]}
                assert uris == {
                    "telegram://health",
                    "telegram://changelog",
                    "telegram://schema",
                    "telegram://inbox",
                }

                # 4. resources/read telegram://health
                r_health = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "resources/read",
                        "params": {"uri": "telegram://health", "_meta": _META_2026_07_28},
                    },
                    headers={
                        **headers_2026,
                        "Mcp-Method": "resources/read",
                        "Mcp-Name": "telegram://health",
                    },
                )
                assert r_health.status_code == 200
                health_content = r_health.json()["result"]["contents"][0]
                assert health_content["mimeType"] == "application/json"
                health_payload = json.loads(health_content["text"])
                assert health_payload["ok"] is True
                assert health_payload["data"]["default_account"] == "main"
                assert health_payload["data"]["updates"]["current"] == __version__
                assert health_payload["data"]["updates"]["status"] == "not_checked"

                notes = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": "changelog",
                        "method": "resources/read",
                        "params": {"uri": "telegram://changelog", "_meta": _META_2026_07_28},
                    },
                    headers={
                        **headers_2026,
                        "Mcp-Method": "resources/read",
                        "Mcp-Name": "telegram://changelog",
                    },
                )
                assert notes.status_code == 200
                entry = notes.json()["result"]["contents"][0]
                assert entry["mimeType"] == "text/markdown"
                assert f"## {__version__} (" in entry["text"]

                # 5. resources/read telegram://schema
                r_schema = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "resources/read",
                        "params": {"uri": "telegram://schema", "_meta": _META_2026_07_28},
                    },
                    headers={
                        **headers_2026,
                        "Mcp-Method": "resources/read",
                        "Mcp-Name": "telegram://schema",
                    },
                )
                assert r_schema.status_code == 200
                schema_payload = json.loads(r_schema.json()["result"]["contents"][0]["text"])
                table_names = {t["name"] for t in schema_payload["tables"]}
                assert {"accounts", "chats", "messages", "messages_fts", "drafts"}.issubset(table_names)
                assert "fts_hint" in schema_payload and "MATCH" in schema_payload["fts_hint"]
                assert {"filename", "reply_quote", "poll_json", "todo_json", "reactions_json"}.issubset(
                    schema_payload["fts_columns"]
                )
                assert {"in_dialogs", "history_complete", "synced_messages_count"}.issubset(
                    schema_payload["coverage"]
                )
                ddl = {t["name"]: t["sql"] for t in schema_payload["tables"]}
                assert all(
                    field in ddl["messages"] and field in ddl["messages_fts"]
                    for field in schema_payload["fts_columns"]
                )
                assert "backfill_before_id" in ddl["chats"] and "action_json" in ddl["messages"]

                # 6. resources/read telegram://inbox (unread_count > 0 OR unread_mark = 1, non-archived)
                # Mark work_group with unread_mark=1 so both branches of the filter are exercised.
                fake_client = clients["main"]
                ctx.mirror.set_chat_unread_mark("main", fake_client.work_group_id, True)
                r_inbox = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "resources/read",
                        "params": {"uri": "telegram://inbox", "_meta": _META_2026_07_28},
                    },
                    headers={
                        **headers_2026,
                        "Mcp-Method": "resources/read",
                        "Mcp-Name": "telegram://inbox",
                    },
                )
                assert r_inbox.status_code == 200
                inbox_payload = json.loads(r_inbox.json()["result"]["contents"][0]["text"])
                inbox_by_id = {c["chat_id"]: c for c in inbox_payload["chats"]}
                assert fake_client.alice_id in inbox_by_id
                assert inbox_by_id[fake_client.alice_id]["unread_count"] == 2
                assert fake_client.work_group_id in inbox_by_id
                assert inbox_by_id[fake_client.work_group_id]["unread_mark"] is True
                assert inbox_payload["count"] == len(inbox_payload["chats"])

    async def test_allowlist_omits_schema_and_inbox_resources(self, tmp_path: Path) -> None:
        cfg, _, _ = make_e2e_config(tmp_path, allowed_chat_rules=("2001",))
        server, ctx = build_server(cfg, client_factory=RealisticFakeTelegramClient)
        app = create_http_app(server, cfg.http)

        headers_2026 = {
            "Authorization": f"Bearer {TEST_TOKEN}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        }

        async with app.router.lifespan_context(app):
            await wait_for_boot_sync(ctx)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http:
                r_res_list = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "resources/list",
                        "params": {"_meta": _META_2026_07_28},
                    },
                    headers={**headers_2026, "Mcp-Method": "resources/list"},
                )
                assert r_res_list.status_code == 200
                uris = {r["uri"] for r in r_res_list.json()["result"]["resources"]}
                assert uris == {"telegram://health", "telegram://changelog"}
                assert "telegram://schema" not in uris
                assert "telegram://inbox" not in uris

    async def test_subscription_bus_receives_inbox_updates_from_syncer(self, tmp_path: Path) -> None:
        from mcp.server.subscriptions import ResourceUpdated

        cfg, _, _ = make_e2e_config(tmp_path)
        clients: dict[str, RealisticFakeTelegramClient] = {}

        def factory(acc: AccountConfig) -> RealisticFakeTelegramClient:
            c = RealisticFakeTelegramClient(acc)
            clients[acc.label] = c
            return c

        server, ctx = build_server(cfg, client_factory=factory)
        received: list[Any] = []
        unsubscribe = ctx.subscriptions.subscribe(received.append)
        app = create_http_app(server, cfg.http)

        try:
            async with app.router.lifespan_context(app):
                await wait_for_boot_sync(ctx)
                # Boot sync pass emits ResourceUpdated("telegram://inbox")
                assert any(
                    isinstance(ev, ResourceUpdated) and ev.uri == "telegram://inbox" for ev in received
                )

                # Live NewMessage emits ResourceUpdated("telegram://inbox")
                received.clear()
                fake_client = clients["main"]
                await fake_client.emit_new_message(
                    chat_entity=fake_client.alice,
                    sender=fake_client.alice,
                    text="ping subscription bus",
                )
                assert received == [ResourceUpdated("telegram://inbox")]

                # Live raw updates emit ResourceUpdated("telegram://inbox")
                rt = next(iter(ctx.pool.iter_ready_runtimes()))
                for upd in (
                    types.UpdateReadHistoryInbox(
                        peer=types.PeerUser(user_id=fake_client.alice.id),
                        max_id=103,
                        still_unread_count=0,
                        pts=1,
                        pts_count=1,
                    ),
                    types.UpdateReadChannelInbox(
                        channel_id=fake_client.work_group.id,
                        max_id=202,
                        still_unread_count=0,
                        pts=1,
                    ),
                    types.UpdateReadChannelDiscussionInbox(
                        channel_id=fake_client.work_group.id,
                        top_msg_id=10,
                        read_max_id=20,
                    ),
                    types.UpdateDialogUnreadMark(
                        peer=types.DialogPeer(peer=types.PeerUser(user_id=fake_client.alice.id)),
                        unread=True,
                    ),
                    types.UpdateDraftMessage(
                        peer=types.PeerUser(user_id=fake_client.alice.id),
                        draft=types.DraftMessage(
                            message="draft sub test",
                            date=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
                        ),
                    ),
                ):
                    received.clear()
                    await ctx.syncer._handle_raw_event(rt, upd)
                    assert received == [ResourceUpdated("telegram://inbox")], (
                        f"Failed for {type(upd).__name__}"
                    )
        finally:
            unsubscribe()
