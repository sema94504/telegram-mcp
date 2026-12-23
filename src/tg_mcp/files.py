from __future__ import annotations

import mimetypes
import os
import re
import secrets
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from telethon.tl import types

from tg_mcp.media import photo_size_bytes, pick_photo_size
from tg_mcp.serializers import media_info

FILES_PREFIX = "/files/"
LINK_TTL = 600
LINK_MAX_AGE = 2 * 60 * 60
MAX_LINKS = 100
MAX_NAME_BYTES = 200
MAX_EXTENSION_BYTES = 16
DEFAULT_MIME_TYPE = "application/octet-stream"
MIME_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,99}/[A-Za-z0-9][A-Za-z0-9.+_-]{0,99}")
BYTE_RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})", re.IGNORECASE)
TELEGRAM_EXTENSIONS = {"audio/ogg": ".ogg", "image/webp": ".webp", "application/x-tgsticker": ".tgs"}
UNSAFE_NAME_CHARS = frozenset("\"'`$\\/*?[]{}()<>|&;:!~#%^=")


@dataclass(frozen=True)
class MediaFile:
    kind: str
    file_id: int
    size: int
    name: str
    mime_type: str
    location: types.InputDocumentFileLocation | types.InputPhotoFileLocation
    dc_id: int

    def same_as(self, other: MediaFile) -> bool:
        return (self.file_id, self.size) == (other.file_id, other.size)


@dataclass
class FileLink:
    chat_id: int
    message_id: int
    file: MediaFile
    issued_at: float
    expires_at: float
    downloads: int = 0


class FileLinks:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._links: dict[str, FileLink] = {}

    def _extended(self, link: FileLink) -> float:
        return min(self._clock() + LINK_TTL, link.issued_at + LINK_MAX_AGE)

    def _is_live(self, link: FileLink) -> bool:
        return self._clock() < (self._extended(link) if link.downloads else link.expires_at)

    def issue(self, chat_id: int, message_id: int, file: MediaFile) -> str:
        self._links = {token: link for token, link in self._links.items() if self._is_live(link)}
        while len(self._links) >= MAX_LINKS:
            idle = (token for token, link in self._links.items() if not link.downloads)
            del self._links[next(idle, next(iter(self._links)))]
        now = self._clock()
        token = secrets.token_urlsafe(32)
        self._links[token] = FileLink(chat_id, message_id, file, issued_at=now, expires_at=now + LINK_TTL)
        return token

    def find(self, token: str) -> FileLink | None:
        link = self._links.get(token)
        if link is None or self._is_live(link):
            return link
        del self._links[token]
        return None

    @contextmanager
    def downloading(self, link: FileLink) -> Iterator[None]:
        link.downloads += 1
        try:
            yield
        finally:
            link.downloads -= 1
            link.expires_at = self._extended(link)


def media_file(message: Any) -> MediaFile | None:
    media = message.media
    info = media_info(media)
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        photo = media.photo
        size = pick_photo_size(list(photo.sizes or []), sys.maxsize)
        if size is None:
            return None
        return MediaFile(
            kind=info["type"],
            file_id=photo.id,
            size=photo_size_bytes(size),
            name=f"photo_{message.id}.jpg",
            mime_type="image/jpeg",
            location=types.InputPhotoFileLocation(photo.id, photo.access_hash, photo.file_reference, size.type),
            dc_id=photo.dc_id,
        )
    if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        document = media.document
        if not document.size:
            return None
        return MediaFile(
            kind=info["type"],
            file_id=document.id,
            size=document.size,
            name=safe_file_name(info.get("file_name"), document.mime_type, message.id),
            mime_type=safe_mime_type(document.mime_type),
            location=types.InputDocumentFileLocation(document.id, document.access_hash, document.file_reference, ""),
            dc_id=document.dc_id,
        )
    return None


def safe_mime_type(value: str | None) -> str:
    return value if value and MIME_TYPE.fullmatch(value) else DEFAULT_MIME_TYPE


def _mime_extension(mime_type: str | None) -> str:
    known = safe_mime_type(mime_type).lower()
    if known == DEFAULT_MIME_TYPE:
        return ""
    return TELEGRAM_EXTENSIONS.get(known) or mimetypes.guess_extension(known) or ""


def _is_safe(char: str) -> bool:
    return char not in UNSAFE_NAME_CHARS and not unicodedata.category(char).startswith("C")


def _clean(text: str) -> str:
    spaced = " ".join(text.split())
    return " ".join("".join(char for char in spaced if _is_safe(char)).split())


def _cut(text: str, max_bytes: int) -> str:
    return text.encode()[:max_bytes].decode(errors="ignore")


def safe_file_name(raw: str | None, mime_type: str | None, message_id: int) -> str:
    base = re.split(r"[/\\]", raw or "")[-1].strip()
    stem, extension = os.path.splitext(base)
    if len(extension.encode(errors="ignore")) > MAX_EXTENSION_BYTES or len(extension.split()) > 1:
        stem, extension = base, ""
    extension = _clean(extension.lstrip("."))
    stem = _clean(stem).lstrip(" .-")
    if not stem:
        stem = f"file_{message_id}"
        extension = extension or _mime_extension(mime_type).lstrip(".")
    suffix = f".{extension}" if extension else ""
    return _cut(stem, MAX_NAME_BYTES - len(suffix.encode())).rstrip(" .") + suffix


def content_disposition(name: str) -> str:
    fallback = name.encode("ascii", "replace").decode().replace("?", "_")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def requested_range(header: str, size: int) -> range | None:
    match = BYTE_RANGE.fullmatch(header.strip())
    if match is None:
        return None
    first, last = match.groups()
    if not first:
        return range(max(0, size - int(last)), size) if last else None
    if last and int(last) < int(first):
        return None
    stop = min(int(last) + 1, size) if last else size
    return range(int(first), max(int(first), stop))
