from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from telethon import errors, utils
from telethon.helpers import TotalList
from telethon.tl import functions, types
from telethon.tl.custom import Dialog

from tg_mcp.app import Application, build_app, build_mcp
from tg_mcp.config import Settings, load_settings
from tg_mcp.files import FileLinks
from tg_mcp.telegram import TelegramGateway

SECRET = "s3cret-path-0123456789-abcdefghijklmnop"
SESSION = "1FakeStringSessionValue-ShouldNeverBeLogged-0123456789"
API_HASH = "0123456789abcdef0123456789abcdef"
BOT_TOKEN = "123456:" + "A" * 35
HOST = "tg.example.com"
BASE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

LOGIN_METHODS = frozenset({"start", "sign_in", "sign_up", "send_code_request", "log_out"})
READ_MARK_CALLS = frozenset(
    {
        "send_read_acknowledge",
        "mark_read",
        "ReadHistoryRequest",
        "ReadMessageContentsRequest",
        "ReadDiscussionRequest",
        "ReadMentionsRequest",
        "ReadReactionsRequest",
    }
)
WRITE_CALLS = frozenset(
    {
        "send_message",
        "send_file",
        "edit_message",
        "delete_messages",
        "forward_messages",
        "pin_message",
        "SaveDraftRequest",
        "SendMessageRequest",
        "EditMessageRequest",
        "DeleteMessagesRequest",
        "ForwardMessagesRequest",
        "SendReactionRequest",
    }
)
ALLOWED_WRITES: dict[str, set[str]] = {
    "send_message": {"send_message"},
    "save_draft": {"SaveDraftRequest"},
    "edit_message": {"edit_message"},
    "delete_messages": {"delete_messages"},
}

ME = types.User(id=1, first_name="Me", is_self=True, access_hash=100)
ALICE = types.User(id=10, first_name="Alice", last_name="Smith", username="alice", access_hash=101)
BOT = types.User(id=11, first_name="Helper", bot=True, username="helper_bot", access_hash=102)
FAMILY = types.Chat(id=20, title="Family", photo=types.ChatPhotoEmpty(), participants_count=3, date=BASE, version=1)
DEV = types.Channel(id=30, title="Dev", photo=types.ChatPhotoEmpty(), date=BASE, megagroup=True, access_hash=103)
NEWS = types.Channel(id=40, title="News", photo=types.ChatPhotoEmpty(), date=BASE, broadcast=True, access_hash=104)
FORUM = types.Channel(
    id=50, title="Forum", photo=types.ChatPhotoEmpty(), date=BASE, megagroup=True, forum=True, access_hash=105
)
PUBLIC = types.Channel(
    id=60,
    title="Public",
    photo=types.ChatPhotoEmpty(),
    date=BASE,
    broadcast=True,
    username="publicchan",
    access_hash=106,
)
BLOG = types.Channel(id=80, title="Blog", photo=types.ChatPhotoEmpty(), date=BASE, broadcast=True, access_hash=108)
GROUP = types.Channel(
    id=70, title="Blog chat", photo=types.ChatPhotoEmpty(), date=BASE, megagroup=True, access_hash=109
)
OWNED = types.Channel(
    id=90, title="My channel", photo=types.ChatPhotoEmpty(), date=BASE, broadcast=True, creator=True, access_hash=105
)

ALICE_ID = utils.get_peer_id(ALICE)
BOT_ID = utils.get_peer_id(BOT)
FAMILY_ID = utils.get_peer_id(FAMILY)
DEV_ID = utils.get_peer_id(DEV)
NEWS_ID = utils.get_peer_id(NEWS)
FORUM_ID = utils.get_peer_id(FORUM)
PUBLIC_ID = utils.get_peer_id(PUBLIC)
BLOG_ID = utils.get_peer_id(BLOG)
GROUP_ID = utils.get_peer_id(GROUP)
OWNED_ID = utils.get_peer_id(OWNED)


def topic_header(top_id: int, reply_to: int | None = None) -> types.MessageReplyHeader:
    if reply_to is None:
        return types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=top_id)
    return types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=reply_to, reply_to_top_id=top_id)


def make_message(
    chat: Any,
    msg_id: int,
    text: str = "",
    *,
    sender: Any = None,
    minutes: int = 0,
    seconds: int = 0,
    media: Any = None,
    reply_to: int | types.MessageReplyHeader | None = None,
    out: bool = False,
    action: Any = None,
    **fields: Any,
) -> Any:
    peer = utils.get_peer(chat)
    date = BASE + timedelta(minutes=minutes, seconds=seconds)
    if isinstance(reply_to, int):
        reply_to = types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None
    if action is not None:
        msg = types.MessageService(id=msg_id, peer_id=peer, date=date, action=action)
    else:
        msg = types.Message(
            id=msg_id,
            peer_id=peer,
            date=date,
            message=text,
            out=out,
            from_id=utils.get_peer(sender) if sender is not None else None,
            media=media,
            reply_to=reply_to,
            **fields,
        )
    msg._sender = sender if sender is not None else (chat if isinstance(chat, types.User) and not out else None)
    msg._chat = chat
    return msg


def document(*attributes: Any, mime: str = "application/octet-stream", size: int = 1024) -> Any:
    doc = types.Document(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=BASE,
        mime_type=mime,
        size=size,
        dc_id=2,
        attributes=list(attributes),
    )
    return types.MessageMediaDocument(document=doc)


def photo_media(*sizes: Any) -> types.MessageMediaPhoto:
    if not sizes:
        sizes = (
            types.PhotoSize("m", 320, 240, 10_000),
            types.PhotoSize("x", 800, 600, 60_000),
            types.PhotoSizeProgressive("y", 1280, 960, [20_000, 80_000, 150_000]),
            types.PhotoSizeProgressive("w", 2560, 1920, [100_000, 300_000, 600_000]),
        )
    photo = types.Photo(id=2, access_hash=2, file_reference=b"", date=BASE, sizes=list(sizes), dc_id=2)
    return types.MessageMediaPhoto(photo=photo)


JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
PNG = b"\x89PNG\r\n\x1a\nfake-png"
PHOTO = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))
VOICE = document(types.DocumentAttributeAudio(duration=7, voice=True), mime="audio/ogg")
ROUND = document(types.DocumentAttributeVideo(duration=5, w=240, h=240, round_message=True), mime="video/mp4")
PDF = document(types.DocumentAttributeFilename(file_name="report.pdf"), mime="application/pdf", size=2048)
STICKER = document(types.DocumentAttributeSticker(alt="x", stickerset=types.InputStickerSetEmpty()), mime="image/webp")
GEO = types.MessageMediaGeo(geo=types.GeoPoint(long=1.0, lat=2.0, access_hash=0))
NOT_PLAIN_DOCUMENT = (types.DocumentAttributeAudio, types.DocumentAttributeVideo, types.DocumentAttributeSticker)


def make_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        pdf += b"%010d 00000 n \n" % offset
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(pdf)


def matches_filter(message: Any, media_filter: Any) -> bool:
    kind = media_filter if isinstance(media_filter, type) else type(media_filter)
    media = getattr(message, "media", None)
    attributes = getattr(getattr(media, "document", None), "attributes", None)
    if kind is types.InputMessagesFilterPhotos:
        return isinstance(media, types.MessageMediaPhoto)
    if kind is types.InputMessagesFilterVoice:
        return any(isinstance(a, types.DocumentAttributeAudio) and a.voice for a in attributes or [])
    if kind is types.InputMessagesFilterDocument:
        return attributes is not None and not any(isinstance(a, NOT_PLAIN_DOCUMENT) for a in attributes)
    raise AssertionError(f"unsupported filter {kind.__name__}")


def wire_date(value: datetime) -> datetime:
    return value.replace(microsecond=0)


def past_max_date(date: datetime, bound: datetime, *, inclusive: bool) -> bool:
    edge = wire_date(bound)
    return date > edge if inclusive else date >= edge


def live_min_date(found: list[Any], bound: datetime) -> list[Any]:
    newer = [m for m in found if m.date > bound]
    if not newer:
        return [m for m in found if m.date >= bound]
    cut = min(newer, key=lambda m: (m.date, m.id)).id
    return [m for m in found if m.id > cut]


def first_url(text: str, entities: list[Any]) -> str | None:
    for entity in entities:
        if isinstance(entity, types.MessageEntityTextUrl):
            return entity.url
    found = re.search(r"https?://\S+", text)
    return found.group(0) if found else None


def web_page(message: Any) -> bool:
    return isinstance(getattr(message, "media", None), types.MessageMediaWebPage)


def in_thread(message: Any, top_id: int) -> bool:
    reply = getattr(message, "reply_to", None)
    return reply is not None and (reply.reply_to_top_id or reply.reply_to_msg_id) == top_id


@dataclass
class FakeChat:
    entity: Any
    messages: list[Any]
    unread_count: int = 0
    read_inbox_max_id: int = 0
    about: str | None = None
    participants: list[Any] | None = None
    participants_error: Exception | None = None
    topics: list[Any] = field(default_factory=list)
    discussion: dict[int, tuple[int, list[int]]] = field(default_factory=dict)
    files: dict[int, bytes] = field(default_factory=dict)
    transcripts: dict[int, list[tuple[str, bool]]] = field(default_factory=dict)

    @property
    def peer_id(self) -> int:
        return utils.get_peer_id(self.entity)


def default_chats() -> list[FakeChat]:
    return [
        FakeChat(
            ALICE,
            [
                make_message(ALICE, 1, "привет", sender=ALICE, minutes=1),
                make_message(ALICE, 2, "как дела?", sender=ME, minutes=2, out=True),
                make_message(ALICE, 3, "норм", sender=ALICE, minutes=3),
                make_message(ALICE, 4, "", sender=ALICE, minutes=4, media=PHOTO),
                make_message(ALICE, 5, "смотри фото", sender=ALICE, minutes=5, reply_to=4),
            ],
            unread_count=2,
            read_inbox_max_id=3,
            about="Alice bio",
        ),
        FakeChat(
            DEV,
            [
                make_message(DEV, 101, "deploy done", sender=ALICE, minutes=10),
                make_message(DEV, 102, "", sender=BOT, minutes=11, media=VOICE),
                make_message(DEV, 103, "report attached", sender=ALICE, minutes=12, media=PDF),
                make_message(DEV, 104, "", sender=ALICE, minutes=13, media=STICKER),
                make_message(DEV, 105, "", minutes=14, action=types.MessageActionChatAddUser(users=[11])),
            ],
            unread_count=1,
            read_inbox_max_id=104,
            about="Dev chat",
            participants=[ALICE, BOT, ME],
        ),
        FakeChat(
            FAMILY,
            [
                make_message(FAMILY, 201, "ужин в 7", sender=ALICE, minutes=6),
                make_message(FAMILY, 202, "", sender=ALICE, minutes=7, media=GEO),
            ],
            about="Family chat",
            participants=[ALICE, ME],
        ),
        FakeChat(
            NEWS,
            [
                make_message(NEWS, 301, "news one", sender=NEWS, minutes=20),
                make_message(NEWS, 302, "news two deploy", sender=NEWS, minutes=21),
                make_message(NEWS, 303, "news three", sender=NEWS, minutes=22),
            ],
            unread_count=3,
            read_inbox_max_id=300,
            about="News channel",
            participants_error=errors.ChatAdminRequiredError(request=None),
        ),
        FakeChat(BOT, [make_message(BOT, 401, "/start", sender=ME, minutes=0, out=True)]),
    ]


def forum_topic(
    topic_id: int, title: str, top_message: int, *, unread_count: int = 0, closed: bool = False
) -> types.ForumTopic:
    return types.ForumTopic(
        id=topic_id,
        date=BASE,
        peer=utils.get_peer(FORUM),
        title=title,
        icon_color=0,
        top_message=top_message,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=unread_count,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        from_id=utils.get_peer(ME),
        notify_settings=types.PeerNotifySettings(),
        closed=closed or None,
    )


def forum_chat() -> FakeChat:
    def created(title: str) -> types.MessageActionTopicCreate:
        return types.MessageActionTopicCreate(title=title, icon_color=0)

    return FakeChat(
        FORUM,
        [
            make_message(FORUM, 501, minutes=1, action=created("Релизы")),
            make_message(FORUM, 502, "релиз 1.0", sender=ALICE, minutes=2, reply_to=topic_header(501)),
            make_message(FORUM, 503, "релиз 1.1", sender=BOT, minutes=3, reply_to=topic_header(501)),
            make_message(FORUM, 510, minutes=4, action=created("Флуд")),
            make_message(FORUM, 511, "оффтоп", sender=ALICE, minutes=5, reply_to=topic_header(510)),
        ],
        topics=[forum_topic(501, "Релизы", 503, unread_count=2), forum_topic(510, "Флуд", 511, closed=True)],
    )


def discussion_chats(channel: Any = BLOG) -> list[FakeChat]:
    comments = types.MessageReplies(replies=2, replies_pts=0, comments=True, channel_id=GROUP.id)
    return [
        FakeChat(
            channel,
            [
                make_message(channel, 801, "пост с обсуждением", sender=channel, minutes=30, replies=comments),
                make_message(channel, 802, "пост без обсуждения", sender=channel, minutes=31),
            ],
            discussion={801: (GROUP_ID, [905, 901])},
        ),
        FakeChat(
            GROUP,
            [
                make_message(GROUP, 901, "пост с обсуждением", sender=channel, minutes=30),
                make_message(GROUP, 902, "первый коммент", sender=ALICE, minutes=32, reply_to=901),
                make_message(GROUP, 903, "второй коммент", sender=BOT, minutes=33, reply_to=901),
                make_message(GROUP, 905, "", sender=channel, minutes=30, media=PHOTO),
            ],
        ),
    ]


@dataclass
class FakeDownload:
    client: FakeTelegramClient
    location: Any
    offset: int
    request_size: int
    finished: bool = False
    closed: bool = False

    async def __anext__(self) -> bytes:
        assert not self.closed
        if self.finished:
            raise StopAsyncIteration
        part = await self.client.file_part(self.location, self.offset, self.request_size)
        self.offset += self.request_size
        self.finished = len(part) < self.request_size
        return part

    async def close(self) -> None:
        assert not self.closed
        self.closed = True


class FakeTelegramClient:
    def __init__(self, chats: list[FakeChat] | None = None, *, authorized: bool = True) -> None:
        self.chats = {c.peer_id: c for c in (chats if chats is not None else default_chats())}
        self.authorized = authorized
        self.connected = False
        self.connect_error: BaseException | None = None
        self.connect_hangs = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.flood: dict[str, list[int | None]] = {}
        self.hang: set[str] = set()
        self.hang_peers: set[int] = set()
        self.pending: set[asyncio.Future[None]] = set()
        self.peer_errors: dict[int, BaseException] = {}
        self.op_errors: dict[str, BaseException] = {}
        self.cached: set[int] = set(self.chats)
        self.filter_from_fails = True
        self.filter_from_error: BaseException = errors.InputFilterInvalidError(request=None)
        self._sender = None
        self.search_page_cap: int | None = None
        self.requests: list[Any] = []
        self.drafts: dict[int, tuple[str, list[Any], int | None]] = {}
        self.undeletable: set[int] = set()
        self.file_data: dict[int, bytes] = {}
        self.file_references: dict[int, bytes] = {}
        self.part_errors: dict[int, list[BaseException]] = {}
        self.downloads: list[FakeDownload] = []

    def _record(self, name: str, **kwargs: Any) -> None:
        self.calls.append((name, kwargs))

    def call_names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def forbidden_calls(self) -> list[str]:
        return [
            n for n in self.call_names() if n in LOGIN_METHODS or n in READ_MARK_CALLS or n.startswith("unexpected:")
        ]

    def write_calls(self) -> list[str]:
        return [n for n in self.call_names() if n in WRITE_CALLS]

    async def _enter(self, name: str, peer: int | None = None) -> None:
        if name in self.hang or (peer is not None and peer in self.hang_peers):
            request = asyncio.get_running_loop().create_future()
            self.pending.add(request)
            try:
                await request
            finally:
                self.pending.discard(request)
        if peer is not None and peer in self.peer_errors:
            raise self.peer_errors[peer]
        if name in self.op_errors:
            raise self.op_errors[name]
        plan = self.flood.get(name)
        if plan:
            seconds = plan.pop(0)
            if seconds is not None:
                raise errors.FloodWaitError(request=None, capture=seconds)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        self.calls.append((f"unexpected:{name}", {}))
        raise AttributeError(name)

    async def connect(self) -> None:
        self._record("connect")
        if self.connect_hangs:
            await asyncio.Event().wait()
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self._record("disconnect")
        self.connected = False
        for request in self.pending:
            request.cancel()

    def _dialogs(self) -> list[Any]:
        result = []
        for chat in self.chats.values():
            top = max(chat.messages, key=lambda m: m.id) if chat.messages else None
            raw = types.Dialog(
                peer=utils.get_peer(chat.entity),
                top_message=top.id if top else 0,
                read_inbox_max_id=chat.read_inbox_max_id,
                read_outbox_max_id=0,
                unread_count=chat.unread_count,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
            result.append(Dialog(None, raw, {chat.peer_id: chat.entity}, top))
        return sorted(result, key=lambda d: d.date or BASE, reverse=True)

    async def get_dialogs(self, limit: int | None = None) -> list[Any]:
        self._record("get_dialogs", limit=limit)
        await self._enter("get_dialogs")
        self.cached = set(self.chats)
        return self._dialogs()[:limit]

    async def iter_dialogs(self, limit: int | None = None) -> AsyncIterator[Any]:
        self._record("iter_dialogs", limit=limit)
        await self._enter("iter_dialogs")
        for dialog in self._dialogs()[:limit]:
            yield dialog

    async def iter_messages(
        self,
        entity: Any,
        limit: int | None = None,
        *,
        offset_id: int = 0,
        min_id: int = 0,
        search: str | None = None,
        reverse: bool = False,
        filter: Any = None,
        from_user: int | str | None = None,
        offset_date: datetime | None = None,
        reply_to: int | None = None,
        wait_time: float | None = None,
    ) -> AsyncIterator[Any]:
        peer = None if entity is None else utils.get_peer_id(entity)
        extra: dict[str, Any] = {"reverse": True} if reverse else {}
        optional = {
            "filter": filter,
            "from_user": from_user,
            "offset_date": offset_date,
            "reply_to": reply_to,
            "wait_time": wait_time,
        }
        extra.update({key: value for key, value in optional.items() if value is not None})
        self._record(
            "iter_messages", peer=peer, limit=limit, offset_id=offset_id, min_id=min_id, search=search, **extra
        )
        await self._enter("iter_messages", peer)
        if from_user is not None and entity is None:
            raise AssertionError("from_user in global search")
        if from_user is not None and isinstance(entity, types.User):
            raise AssertionError("from_user in private chat")
        if isinstance(from_user, int) and from_user not in self.cached | {ME.id}:
            raise ValueError(f"Could not find the input entity for PeerUser(user_id={from_user})")
        if from_user is not None and filter is not None and self.filter_from_fails:
            raise self.filter_from_error
        sender = ME.id if from_user == "me" else from_user
        inclusive = peer is not None and not search
        chats = self.chats.values() if peer is None else [self.chats[peer]]
        pool = [m for c in chats for m in c.messages]
        if reverse:
            pool.sort(key=lambda m: m.id)
        else:
            pool.sort(key=lambda m: (m.date, m.id), reverse=True)
        produced = 0
        for msg in pool:
            if offset_id and (msg.id <= offset_id if reverse else msg.id >= offset_id):
                continue
            if min_id and msg.id <= min_id:
                continue
            if search is not None and search.lower() not in (getattr(msg, "message", None) or "").lower():
                continue
            if filter is not None and not matches_filter(msg, filter):
                continue
            if sender is not None and msg.sender_id != sender:
                continue
            if offset_date is not None and past_max_date(msg.date, offset_date, inclusive=inclusive):
                continue
            if reply_to is not None and not in_thread(msg, reply_to):
                continue
            if limit is not None and produced >= limit:
                return
            produced += 1
            yield msg

    async def get_input_entity(self, peer: int | str) -> Any:
        self._record("get_input_entity", peer=peer)
        await self._enter("get_input_entity")
        if peer == "me":
            return types.InputPeerSelf()
        for chat in self.chats.values():
            for entity in (chat.entity, *(chat.participants or [])):
                if utils.get_peer_id(entity) == peer:
                    return utils.get_input_peer(entity)
        raise ValueError(f"Could not find the input entity for {peer}")

    async def get_entity(self, peer: int) -> Any:
        self._record("get_entity", peer=peer)
        await self._enter("get_entity", peer)
        if peer not in self.chats and -(10**12) < peer < 0:
            raise KeyError(-peer)
        if peer not in self.chats or peer not in self.cached:
            raise ValueError(f"Could not find the input entity for {peer}")
        return self.chats[peer].entity

    async def get_messages(self, entity: Any, *, ids: int | list[int]) -> Any:
        peer = utils.get_peer_id(entity)
        self._record("get_messages", peer=peer, ids=ids)
        await self._enter("get_messages", peer)
        by_id = {m.id: m for m in self.chats[peer].messages}
        if isinstance(ids, list):
            return [by_id.get(i) for i in ids]
        return by_id.get(ids)

    async def download_media(self, message: Any, file: Any = None, *, thumb: Any = None) -> bytes | None:
        assert file is bytes
        assert thumb is None or isinstance(thumb, str)
        peer = utils.get_peer_id(message.peer_id)
        self._record("download_media", peer=peer, msg_id=message.id, thumb=thumb)
        await self._enter("download_media", peer)
        return self.chats[peer].files.get(message.id)

    def iter_download(self, file: Any, *, offset: int, request_size: int, dc_id: int) -> FakeDownload:
        assert request_size == 512 * 1024
        assert offset % request_size == 0
        self._record("iter_download", file_id=file.id, offset=offset, dc_id=dc_id)
        self.downloads.append(FakeDownload(self, file, offset, request_size))
        return self.downloads[-1]

    async def file_part(self, location: Any, offset: int, limit: int) -> bytes:
        self._record("GetFileRequest", offset=offset)
        await self._enter("GetFileRequest")
        if self.part_errors.get(offset):
            raise self.part_errors[offset].pop(0)
        if location.file_reference != self.file_references.get(location.id, b""):
            raise errors.FileReferenceExpiredError(request=None)
        return self.file_data[location.id][offset : offset + limit]

    def part_offsets(self) -> list[int]:
        return [kwargs["offset"] for name, kwargs in self.calls if name == "GetFileRequest"]

    async def get_participants(self, entity: Any, limit: int | None = None) -> Any:
        peer = utils.get_peer_id(entity)
        self._record("get_participants", peer=peer, limit=limit)
        await self._enter("get_participants", peer)
        chat = self.chats[peer]
        if chat.participants_error is not None:
            raise chat.participants_error
        result = TotalList(chat.participants[:limit])
        result.total = len(chat.participants)
        return result

    async def __call__(self, request: Any) -> Any:
        name = type(request).__name__
        self._record(name)
        self.requests.append(request)
        await self._enter(name)
        if isinstance(request, functions.updates.GetStateRequest):
            if not self.authorized:
                raise errors.AuthKeyUnregisteredError(request=None)
            return types.updates.State(pts=1, qts=0, date=BASE, seq=0, unread_count=0)
        if isinstance(request, functions.users.GetUsersRequest):
            assert request.id == [types.InputUserSelf()]
            return [ME]
        if isinstance(request, functions.users.GetFullUserRequest):
            chat = self.chats[utils.get_peer_id(request.id)]
            return SimpleNamespace(full_user=SimpleNamespace(about=chat.about))
        if isinstance(request, functions.channels.GetFullChannelRequest):
            chat = self.chats[utils.get_peer_id(request.channel)]
            count = len(chat.participants or []) or 1000
            return SimpleNamespace(full_chat=SimpleNamespace(about=chat.about, participants_count=count))
        if isinstance(request, functions.messages.GetFullChatRequest):
            chat = self.chats[-request.chat_id]
            members = SimpleNamespace(participants=list(chat.participants or []))
            return SimpleNamespace(full_chat=SimpleNamespace(about=chat.about, participants=members))
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            return self._forum_topics(request)
        if isinstance(request, functions.messages.SearchRequest):
            return self._search(request)
        if isinstance(request, functions.messages.GetDiscussionMessageRequest):
            return self._discussion(request)
        if isinstance(request, functions.messages.TranscribeAudioRequest):
            return self._transcribe(request)
        if isinstance(request, functions.messages.SaveDraftRequest):
            return self._save_draft(request)
        raise AssertionError(f"unexpected request {name}")

    def _save_draft(self, request: functions.messages.SaveDraftRequest) -> bool:
        peer = utils.get_peer_id(request.peer)
        if not request.message:
            self.drafts.pop(peer, None)
            return True
        reply_to = request.reply_to.reply_to_msg_id if request.reply_to is not None else None
        self.drafts[peer] = (request.message, list(request.entities or []), reply_to)
        return True

    def _transcribe(self, request: functions.messages.TranscribeAudioRequest) -> Any:
        answers = self.chats[utils.get_peer_id(request.peer)].transcripts[request.msg_id]
        text, pending = answers.pop(0) if len(answers) > 1 else answers[0]
        return SimpleNamespace(transcription_id=1, text=text, pending=pending)

    def _discussion(self, request: functions.messages.GetDiscussionMessageRequest) -> Any:
        chat = self.chats[utils.get_peer_id(request.peer)]
        if request.msg_id not in chat.discussion:
            raise errors.MsgIdInvalidError(request=None)
        group_id, ids = chat.discussion[request.msg_id]
        group = self.chats[group_id]
        by_id = {m.id: m for m in group.messages}
        return SimpleNamespace(messages=[by_id[i] for i in ids], chats=[group.entity])

    def _forum_topics(self, request: functions.messages.GetForumTopicsRequest) -> Any:
        chat = self.chats[utils.get_peer_id(request.peer)]
        if not getattr(chat.entity, "forum", False):
            raise errors.ChannelForumMissingError(request=None)
        needle = (request.q or "").casefold()
        matching = [t for t in chat.topics if needle in (getattr(t, "title", None) or "").casefold()]
        topics = matching[: request.limit]
        tops = {t.top_message for t in topics if isinstance(t, types.ForumTopic)}
        return SimpleNamespace(topics=topics, messages=[m for m in chat.messages if m.id in tops], count=len(matching))

    def _search(self, request: functions.messages.SearchRequest) -> Any:
        chat = self.chats[utils.get_peer_id(request.peer)]
        if isinstance(request.from_id, types.InputPeerSelf):
            sender = ME.id
        elif isinstance(request.from_id, types.InputPeerUser):
            sender = request.from_id.user_id
        elif request.from_id is not None:
            raise AssertionError(f"from_id is not an InputPeer: {type(request.from_id).__name__}")
        else:
            sender = None
        media = None if isinstance(request.filter, types.InputMessagesFilterEmpty) else request.filter
        if sender is not None and media is not None and self.filter_from_fails:
            raise self.filter_from_error
        found = []
        count = 0
        for msg in sorted(chat.messages, key=lambda m: (m.date, m.id), reverse=True):
            if request.top_msg_id is not None and not in_thread(msg, request.top_msg_id):
                continue
            if request.q and request.q.lower() not in (getattr(msg, "message", None) or "").lower():
                continue
            if media is not None and not matches_filter(msg, media):
                continue
            if sender is not None and msg.sender_id != sender:
                continue
            count += 1
            if request.offset_id and msg.id >= request.offset_id:
                continue
            if request.max_date is not None and past_max_date(msg.date, request.max_date, inclusive=not request.q):
                continue
            found.append(msg)
        if request.min_date is not None:
            found = live_min_date(found, wire_date(request.min_date))
        found = found[: min(request.limit, self.search_page_cap or request.limit)]
        users = {m._sender.id: m._sender for m in found if isinstance(m._sender, types.User)}
        copies = []
        for msg in found:
            clone = copy.copy(msg)
            clone._sender = None
            clone._chat = None
            copies.append(clone)
        return SimpleNamespace(messages=copies, users=list(users.values()), chats=[chat.entity], count=count)

    async def start(self, *args: Any, **kwargs: Any) -> None:
        self._record("start")

    async def sign_in(self, *args: Any, **kwargs: Any) -> None:
        self._record("sign_in")

    async def send_code_request(self, *args: Any, **kwargs: Any) -> None:
        self._record("send_code_request")

    async def send_read_acknowledge(self, *args: Any, **kwargs: Any) -> None:
        self._record("send_read_acknowledge")

    async def send_message(
        self,
        entity: Any,
        message: str = "",
        *,
        reply_to: int | None = None,
        formatting_entities: list[Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        assert formatting_entities is not None
        peer = utils.get_peer_id(entity)
        self._record("send_message", peer=peer, reply_to=reply_to, text=message)
        await self._enter("send_message", peer)
        chat = self.chats[peer]
        sent = make_message(
            chat.entity,
            max((m.id for m in chat.messages), default=0) + 1,
            message,
            sender=ME,
            minutes=60,
            out=True,
            reply_to=self._reply_header(chat, reply_to),
            entities=formatting_entities,
        )
        chat.messages.append(sent)
        return sent

    async def edit_message(
        self,
        entity: Any,
        message: int,
        text: str,
        *,
        formatting_entities: list[Any] | None = None,
        link_preview: bool = True,
        **kwargs: Any,
    ) -> Any:
        assert formatting_entities is not None
        peer = utils.get_peer_id(entity)
        self._record("edit_message", peer=peer, msg_id=message, text=text)
        await self._enter("edit_message", peer)
        target = next((m for m in self.chats[peer].messages if m.id == message), None)
        if target is None:
            raise errors.MessageIdInvalidError(request=None)
        target.message = text
        target.entities = formatting_entities
        target.edit_date = BASE + timedelta(minutes=90)
        url = first_url(text, formatting_entities)
        if not link_preview and isinstance(target.media, types.MessageMediaWebPage):
            target.media = None
        elif link_preview and url is not None and (target.media is None or web_page(target)):
            target.media = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=3, url=url))
        return target

    async def delete_messages(self, entity: Any, message_ids: list[int], *, revoke: bool = True) -> Any:
        peer = utils.get_peer_id(entity)
        ids = list(message_ids)
        self._record("delete_messages", peer=peer, ids=ids, revoke=revoke)
        await self._enter("delete_messages", peer)
        if isinstance(entity, types.Channel):
            targets = [self.chats[peer]]
        else:
            targets = [c for c in self.chats.values() if isinstance(c.entity, (types.User, types.Chat))]
        removable = set(ids) - self.undeletable
        deleted: set[int] = set()
        for chat in targets:
            deleted.update(m.id for m in chat.messages if m.id in removable)
            chat.messages[:] = [m for m in chat.messages if m.id not in removable]
        return [SimpleNamespace(pts=1, pts_count=len(deleted))]

    @staticmethod
    def _reply_header(chat: FakeChat, reply_to: int | None) -> types.MessageReplyHeader | None:
        if reply_to is None:
            return None
        target = next((m for m in chat.messages if m.id == reply_to), None)
        if isinstance(getattr(target, "action", None), types.MessageActionTopicCreate):
            return topic_header(reply_to)
        header = getattr(target, "reply_to", None)
        if header is not None and header.forum_topic:
            return topic_header(header.reply_to_top_id or header.reply_to_msg_id, reply_to)
        return types.MessageReplyHeader(reply_to_msg_id=reply_to)


def make_env(**overrides: Any) -> dict[str, str]:
    env = {
        "TG_API_ID": "12345",
        "TG_API_HASH": API_HASH,
        "TG_SESSION": SESSION,
        "MCP_SECRET_PATH": SECRET,
        "DOMAIN": HOST,
        "LOG_LEVEL": "INFO",
    }
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def make_settings(**overrides: Any) -> Settings:
    return load_settings(make_env(**overrides))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class SleepRecorder:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@dataclass
class Harness:
    settings: Settings
    client: FakeTelegramClient
    gateway: TelegramGateway
    sleep: SleepRecorder
    links: FileLinks
    mcp: Any = field(default=None)

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self.mcp.call_tool(tool, arguments)
        assert not result.is_error
        return json.loads(result.content[0].text)

    async def content(self, tool: str, **arguments: Any) -> list[Any]:
        result = await self.mcp.call_tool(tool, arguments)
        assert not result.is_error
        return result.content

    async def raw(self, tool: str, **arguments: Any) -> str:
        result = await self.mcp.call_tool(tool, arguments)
        return result.content[0].text


def make_harness(
    client: FakeTelegramClient | None = None,
    *,
    tool_timeout: float | None = None,
    request_timeout: float = 30.0,
    on_session_invalid: Callable[[str], Awaitable[None]] | None = None,
    links: FileLinks | None = None,
    **env: Any,
) -> Harness:
    settings = make_settings(**env)
    if tool_timeout is not None:
        settings = dataclasses.replace(settings, tool_timeout=tool_timeout)
    client = client or FakeTelegramClient()
    client.connected = True
    sleep = SleepRecorder()
    gateway = TelegramGateway(
        client,
        allowed_chats=settings.allowed_chats,
        flood_wait_max=settings.flood_wait_max,
        sleep=sleep,
        startup_timeout=0.5,
        request_timeout=request_timeout,
        on_session_invalid=on_session_invalid,
    )
    harness = Harness(settings, client, gateway, sleep, links or FileLinks())
    harness.mcp = build_mcp(settings, gateway, harness.links)
    return harness


@pytest.fixture
def harness() -> Harness:
    return make_harness()


@asynccontextmanager
async def run_lifespan(app: Application) -> AsyncIterator[None]:
    to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    task = asyncio.create_task(
        app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, to_app.get, from_app.put)
    )
    await to_app.put({"type": "lifespan.startup"})
    message = await from_app.get()
    if message["type"] != "lifespan.startup.complete":
        await task
        raise RuntimeError(message.get("message", message["type"]))
    try:
        yield
    finally:
        await to_app.put({"type": "lifespan.shutdown"})
        await from_app.get()
        await task


@asynccontextmanager
async def http_client(
    client: FakeTelegramClient | None = None,
    *,
    base_url: str = f"http://{HOST}",
    on_session_invalid: Callable[[str], Awaitable[None]] | None = None,
    **env: Any,
) -> AsyncIterator[tuple[httpx2.AsyncClient, FakeTelegramClient]]:
    settings = make_settings(**env)
    client = client or FakeTelegramClient()
    gateway = TelegramGateway(
        client,
        allowed_chats=settings.allowed_chats,
        flood_wait_max=settings.flood_wait_max,
        startup_timeout=0.5,
        on_session_invalid=on_session_invalid,
    )
    app = build_app(settings, gateway)
    async with run_lifespan(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=base_url) as http:
            yield http, client


MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
}


def rpc(method: str, params: dict[str, Any] | None = None, request_id: int | None = 1) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params is not None:
        body["params"] = params
    return body


INITIALIZE = rpc(
    "initialize",
    {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"}},
)
