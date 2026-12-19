import io
from dataclasses import dataclass
from typing import Any

import pypdf
from telethon.tl import types

from tg_mcp.limits import to_json

PHOTO_SIZES = (types.PhotoSize, types.PhotoSizeProgressive)
TEXT_EXTENSIONS = (".txt", ".md", ".csv", ".json", ".log")


class PdfError(Exception):
    pass


@dataclass
class PdfText:
    text: str
    pages: int
    truncated: bool


def photo_size_bytes(size: Any) -> int:
    if isinstance(size, types.PhotoSizeProgressive):
        return max(size.sizes, default=0)
    return size.size


def _downloadable(sizes: list[Any]) -> list[Any]:
    return [s for s in sizes if isinstance(s, PHOTO_SIZES) and photo_size_bytes(s) > 0]


def pick_photo_size(sizes: list[Any], max_bytes: int) -> Any | None:
    fitting = [s for s in _downloadable(sizes) if photo_size_bytes(s) <= max_bytes]
    return max(fitting, key=lambda s: s.w * s.h, default=None)


def smallest_photo_bytes(sizes: list[Any]) -> int | None:
    return min((photo_size_bytes(s) for s in _downloadable(sizes)), default=None)


def is_pdf_document(mime_type: str | None, file_name: str | None) -> bool:
    return (mime_type or "").lower() == "application/pdf" or (file_name or "").lower().endswith(".pdf")


def is_text_document(mime_type: str | None, file_name: str | None) -> bool:
    return (mime_type or "").lower().startswith("text/") or (file_name or "").lower().endswith(TEXT_EXTENSIONS)


def decode_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def fix_surrogates(text: str) -> str:
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def cut_to_json_chars(text: str, limit: int) -> str:
    head = text[: max(limit, 0)]
    low, high = 0, len(head)
    while low < high:
        middle = (low + high + 1) // 2
        if len(to_json(head[:middle])) - 2 <= limit:
            low = middle
        else:
            high = middle - 1
    return head[:low]


def extract_pdf_text(data: bytes, max_chars: int) -> PdfText:
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and reader.decrypt("") == pypdf.PasswordType.NOT_DECRYPTED:
            raise PdfError("encrypted")
        pages = len(reader.pages)
        text = ""
        for number, page in enumerate(reader.pages, start=1):
            chunk = page.extract_text() or ""
            if chunk.strip():
                text = f"{text}\n\n{chunk}" if text else chunk
            if len(text) >= max_chars:
                return PdfText(fix_surrogates(text[:max_chars]), pages, len(text) > max_chars or number < pages)
        return PdfText(fix_surrogates(text), pages, False)
    except PdfError:
        raise
    except Exception as exc:
        raise PdfError(type(exc).__name__) from exc
