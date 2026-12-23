from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from telethon import helpers, utils
from telethon.extensions import markdown
from telethon.tl import types

from tg_mcp.limits import to_json

if TYPE_CHECKING:
    from tg_mcp.telegram import ThreadRef

_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")
_URL = r"(?:[^()\s]|\((?:[^()\s]|\([^()\s]*\))*\))*"
_LINK_RE = re.compile(rf"\[([^\]]*)\]\(({_URL}|[^)]*)\)")
_CUT_LINK_RE = re.compile(rf"\[[^\]]*\]\((?:{_URL}|[^)\s]+)\)")

MARKDOWN_ENTITIES = (
    types.MessageEntityBold,
    types.MessageEntityItalic,
    types.MessageEntityStrike,
    types.MessageEntityCode,
    types.MessageEntityPre,
    types.MessageEntityTextUrl,
    types.MessageEntityMentionName,
)
KEPT_ENTITIES = (
    *MARKDOWN_ENTITIES,
    types.MessageEntityUrl,
    types.MessageEntityMention,
    types.MessageEntityHashtag,
    types.MessageEntityCashtag,
    types.MessageEntityBotCommand,
    types.MessageEntityEmail,
    types.MessageEntityPhone,
    types.MessageEntityBankCard,
)
LOST_ENTITY_NAMES: dict[type, str] = {
    types.MessageEntitySpoiler: "спойлер",
    types.MessageEntityBlockquote: "цитата",
    types.MessageEntityUnderline: "подчёркивание",
    types.MessageEntityCustomEmoji: "кастомные эмодзи",
    types.MessageEntityFormattedDate: "дата",
}
CODE_LANGUAGE = "язык блока кода"


def _snake(name: str) -> str:
    return _CAMEL_RE.sub("_", name).lower() or "unknown"


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "…", True


def render_text(message: Any) -> str:
    return markdown.unparse(message.message or "", message.entities or [])


def parse_text(text: str) -> tuple[str, list[Any]]:
    return markdown.parse(text, url_re=_LINK_RE)


def _formatting(text: str, entities: list[Any]) -> tuple[str, dict[Any, set[int]]]:
    spans = [copy.copy(e) for e in entities if isinstance(e, MARKDOWN_ENTITIES)]
    body = helpers.strip_text(helpers.add_surrogate(text), spans)
    marks: dict[Any, set[int]] = {}
    for span in spans:
        if isinstance(span, types.MessageEntityMentionName):
            mark: Any = f"tg://user?id={span.user_id}"
        else:
            mark = getattr(span, "url", type(span))
        marks.setdefault(mark, set()).update(range(span.offset, span.offset + span.length))
    return body, marks


def has_markdown(message: Any) -> bool:
    return any(isinstance(e, MARKDOWN_ENTITIES) for e in message.entities or [])


def survives_markdown(message: Any) -> bool:
    original = _formatting(message.message or "", message.entities or [])
    return _formatting(*parse_text(render_text(message))) == original


def lost_formatting(message: Any) -> list[str]:
    names: list[str] = []
    for entity in message.entities or []:
        if isinstance(entity, types.MessageEntityPre) and entity.language:
            name = CODE_LANGUAGE
        elif isinstance(entity, KEPT_ENTITIES):
            continue
        else:
            name = LOST_ENTITY_NAMES.get(type(entity), type(entity).__name__.removeprefix("MessageEntity"))
        if name not in names:
            names.append(name)
    return names


def cut_markdown(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    for match in _CUT_LINK_RE.finditer(text):
        if match.start() < max_chars < match.end():
            return text[: match.start()]
    return text[:max_chars]


def chat_type(entity: Any) -> str:
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, (types.Chat, types.ChatForbidden)):
        return "group"
    if isinstance(entity, (types.Channel, types.ChannelForbidden)):
        if getattr(entity, "broadcast", False):
            return "channel"
        return "forum" if getattr(entity, "forum", False) else "supergroup"
    if isinstance(entity, (types.Community, types.CommunityForbidden)):
        return "community"
    return "unknown"


def display_name(entity: Any) -> str:
    if entity is None:
        return ""
    try:
        name = utils.get_display_name(entity)
    except Exception:
        name = ""
    return name or getattr(entity, "title", "") or ""


def chat_ref(entity: Any, chat_id: int | None = None) -> dict[str, Any]:
    if entity is None:
        return {"id": chat_id, "title": None, "type": "unknown"}
    ref: dict[str, Any] = {
        "id": utils.get_peer_id(entity),
        "title": display_name(entity),
        "type": chat_type(entity),
    }
    username = getattr(entity, "username", None)
    if username:
        ref["username"] = username
    return ref


def person_ref(entity: Any, entity_id: int | None) -> dict[str, Any] | None:
    if entity is None:
        return None if entity_id is None else {"id": entity_id}
    ref: dict[str, Any] = {"id": utils.get_peer_id(entity), "name": display_name(entity)}
    username = getattr(entity, "username", None)
    if username:
        ref["username"] = username
    if getattr(entity, "bot", False):
        ref["bot"] = True
    return ref


def _document_kind(document: types.Document) -> str:
    attrs = document.attributes or []
    if any(isinstance(a, types.DocumentAttributeSticker) for a in attrs):
        return "sticker"
    if any(isinstance(a, types.DocumentAttributeAnimated) for a in attrs):
        return "gif"
    for attr in attrs:
        if isinstance(attr, types.DocumentAttributeAudio):
            return "voice" if attr.voice else "audio"
        if isinstance(attr, types.DocumentAttributeVideo):
            return "video_note" if attr.round_message else "video"
    return "document"


def media_info(media: Any) -> dict[str, Any] | None:
    if media is None:
        return None
    if isinstance(media, types.MessageMediaPhoto):
        return {"type": "photo"}
    if isinstance(media, types.MessageMediaDocument):
        document = media.document
        if not isinstance(document, types.Document):
            return {"type": "document"}
        info: dict[str, Any] = {"type": _document_kind(document), "mime_type": document.mime_type}
        if document.size:
            info["size"] = document.size
        for attr in document.attributes or []:
            if isinstance(attr, types.DocumentAttributeFilename):
                info["file_name"] = attr.file_name
            elif isinstance(attr, (types.DocumentAttributeAudio, types.DocumentAttributeVideo)) and attr.duration:
                info["duration"] = int(attr.duration)
        return info
    if isinstance(media, types.MessageMediaWebPage):
        page = media.webpage
        info = {"type": "webpage"}
        url = getattr(page, "url", None)
        if url:
            info["url"] = url
        return info
    return {"type": _snake(type(media).__name__.removeprefix("MessageMedia"))}


def topic_id(message: Any, chat: Any) -> int | None:
    reply = getattr(message, "reply_to", None)
    if isinstance(reply, types.MessageReplyHeader) and reply.forum_topic:
        return reply.reply_to_top_id or reply.reply_to_msg_id
    if isinstance(getattr(message, "action", None), types.MessageActionTopicCreate):
        return message.id
    if getattr(chat, "forum", False):
        return 1
    return None


def in_thread(message: Any, thread: ThreadRef) -> bool:
    if message.id == thread.top_id:
        return True
    if thread.channel is None and getattr(thread.entity, "forum", False):
        return topic_id(message, thread.entity) == thread.top_id
    reply = getattr(message, "reply_to", None)
    if not isinstance(reply, types.MessageReplyHeader):
        return False
    return (reply.reply_to_top_id or reply.reply_to_msg_id) == thread.top_id


def _reply_to(message: Any) -> int | None:
    reply = getattr(message, "reply_to", None)
    if isinstance(reply, types.MessageReplyHeader) and reply.forum_topic and reply.reply_to_top_id is None:
        return None
    return getattr(reply, "reply_to_msg_id", None)


def chat_link(chat: Any) -> str | None:
    if not isinstance(chat, types.Channel):
        return None
    username = chat.username or next((u.username for u in chat.usernames or [] if u.active), None)
    return f"https://t.me/{username}" if username else f"https://t.me/c/{chat.id}"


def message_link(message: Any, chat: Any, thread: ThreadRef | None = None) -> str | None:
    if thread is not None and thread.channel is not None:
        post = f"{chat_link(thread.channel)}/{thread.post_id}"
        return post if message.id == thread.top_id else f"{post}?comment={message.id}"
    link = chat_link(chat)
    if link is None:
        return None
    topic = topic_id(message, chat)
    if topic is not None and topic != 1:
        link += f"/{topic}"
    return f"{link}/{message.id}"


def write_result(message: Any, chat: Any, thread: ThreadRef | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"id": message.id, "date": iso(message.date)}
    link = message_link(message, chat, thread)
    if link is not None:
        result["link"] = link
    return result


def _forwarded_from(message: Any) -> dict[str, Any] | None:
    header = getattr(message, "fwd_from", None)
    if header is None:
        return None
    info: dict[str, Any] = {}
    if header.from_id is not None:
        info["id"] = utils.get_peer_id(header.from_id)
    name = header.from_name
    forward = getattr(message, "forward", None)
    if not name and forward is not None:
        name = display_name(forward.chat) or display_name(forward.sender)
    if name:
        info["name"] = name
    info["date"] = iso(header.date)
    return info


def _reactions(message: Any) -> list[dict[str, Any]]:
    reactions = getattr(message, "reactions", None)
    result = []
    for entry in getattr(reactions, "results", None) or []:
        reaction = entry.reaction
        if isinstance(reaction, types.ReactionEmoji):
            emoji = reaction.emoticon
        elif isinstance(reaction, types.ReactionCustomEmoji):
            emoji = "custom"
        else:
            emoji = _snake(type(reaction).__name__.removeprefix("Reaction"))
        result.append({"emoji": emoji, "count": entry.count})
    return result


def _details(message: Any, chat: Any, thread: ThreadRef | None) -> dict[str, Any]:
    replies = getattr(message, "replies", None)
    edit_date = None if getattr(message, "edit_hide", False) else getattr(message, "edit_date", None)
    details = {
        "link": message_link(message, chat, thread),
        "forwarded_from": _forwarded_from(message),
        "reactions": _reactions(message),
        "views": getattr(message, "views", None),
        "edit_date": iso(edit_date),
        "pinned": getattr(message, "pinned", None),
        "post_author": getattr(message, "post_author", None),
        "comments_count": replies.replies if replies is not None and replies.comments else None,
        "topic_id": topic_id(message, chat),
    }
    return {key: value for key, value in details.items() if value}


def message_to_dict(
    message: Any, max_text_chars: int, *, with_chat: bool = False, chat: Any = None, thread: ThreadRef | None = None
) -> dict[str, Any]:
    if chat is None:
        chat = getattr(message, "chat", None)
    full = render_text(message)
    cut = len(full) > max_text_chars
    text = cut_markdown(full, max_text_chars) + "…" if cut else full
    item: dict[str, Any] = {
        "id": message.id,
        "date": iso(message.date),
        "sender": person_ref(getattr(message, "sender", None), getattr(message, "sender_id", None)),
        "text": text,
        "reply_to": _reply_to(message),
    }
    if with_chat:
        item["chat"] = chat_ref(chat, getattr(message, "chat_id", None))
    if cut:
        item["text_truncated"] = True
        item["text_length"] = len(full)
    media = media_info(getattr(message, "media", None))
    if media is not None:
        item["media"] = media
    action = getattr(message, "action", None)
    if action is not None:
        item["service"] = _snake(type(action).__name__.removeprefix("MessageAction"))
    if getattr(message, "out", False):
        item["out"] = True
    item.update(_details(message, chat, thread))
    return item


def shrink_message(item: dict[str, Any], max_chars: int) -> dict[str, Any]:
    text = item.get("text") or ""
    if item.get("text_truncated"):
        text = text.removesuffix("…")
    length = item.get("text_length", len(text))
    best = {"id": item["id"], "date": item.get("date"), "text": "", "text_truncated": True, "text_length": length}
    if item.get("around"):
        best["around"] = True
    low, high = 0, len(text)
    while low <= high:
        middle = (low + high) // 2
        candidate = {**item, "text": cut_markdown(text, middle) + "…", "text_truncated": True, "text_length": length}
        if len(to_json(candidate)) + 1 <= max_chars:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def dialog_to_dict(dialog: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"id": dialog.id, "title": dialog.name, "type": chat_type(dialog.entity)}
    username = getattr(dialog.entity, "username", None)
    if username:
        item["username"] = username
    item.update(unread_count=dialog.unread_count, last_message_date=iso(dialog.date))
    return item
