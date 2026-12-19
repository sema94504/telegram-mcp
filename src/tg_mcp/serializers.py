from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from telethon import utils
from telethon.extensions import markdown
from telethon.tl import types

from tg_mcp.limits import to_json

_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")
_LINK_RE = re.compile(r"\[[^\]\n]*\]\([^)\s]+\)")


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


def cut_markdown(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    for match in _LINK_RE.finditer(text):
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


def message_to_dict(message: Any, max_text_chars: int, *, with_chat: bool = False) -> dict[str, Any]:
    full = render_text(message)
    cut = len(full) > max_text_chars
    text = cut_markdown(full, max_text_chars) + "…" if cut else full
    reply = getattr(message, "reply_to", None)
    item: dict[str, Any] = {
        "id": message.id,
        "date": iso(message.date),
        "sender": person_ref(getattr(message, "sender", None), getattr(message, "sender_id", None)),
        "text": text,
        "reply_to": getattr(reply, "reply_to_msg_id", None),
    }
    if with_chat:
        item["chat"] = chat_ref(getattr(message, "chat", None), getattr(message, "chat_id", None))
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
    if getattr(message, "fwd_from", None) is not None:
        item["forwarded"] = True
    return item


def shrink_message(item: dict[str, Any], max_chars: int) -> dict[str, Any]:
    text = item.get("text") or ""
    if item.get("text_truncated"):
        text = text.removesuffix("…")
    length = item.get("text_length", len(text))
    best = {"id": item["id"], "date": item.get("date"), "text": "", "text_truncated": True, "text_length": length}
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
    return {
        "id": dialog.id,
        "title": dialog.name,
        "type": chat_type(dialog.entity),
        "unread_count": dialog.unread_count,
        "last_message_date": iso(dialog.date),
    }
