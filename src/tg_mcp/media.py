import contextlib
import io
import itertools
import json
import logging
import math
import multiprocessing
import os
import resource
import threading
import time
import warnings
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any

import pypdf
from telethon.tl import types

from tg_mcp.limits import to_json

PHOTO_SIZES = (types.PhotoSize, types.PhotoSizeProgressive)
TEXT_EXTENSIONS = (".txt", ".md", ".csv", ".json", ".log")
PDF_TIMEOUT = 30.0
PDF_MEMORY_BYTES = 512 * 1024 * 1024
PDF_MAX_PAGES = 200


class PdfError(Exception):
    pass


class PdfTimeout(PdfError):
    def __init__(self, seconds: float) -> None:
        super().__init__(seconds)
        self.seconds = seconds


class PdfLimitError(PdfError):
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


def extract_pdf_text(data: bytes, max_chars: int, max_pages: int = PDF_MAX_PAGES) -> PdfText:
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and reader.decrypt("") == pypdf.PasswordType.NOT_DECRYPTED:
            raise PdfError("encrypted")
        pages = len(reader.pages)
        text = ""
        for number, page in enumerate(itertools.islice(reader.pages, max_pages), start=1):
            chunk = (page.extract_text() or "")[: max_chars + 1]
            if chunk.strip():
                text = f"{text}\n\n{chunk}" if text else chunk
            if len(text) >= max_chars:
                return PdfText(fix_surrogates(text[:max_chars]), pages, len(text) > max_chars or number < pages)
        return PdfText(fix_surrogates(text), pages, pages > max_pages)
    except (PdfError, MemoryError):
        raise
    except Exception as exc:
        raise PdfError(type(exc).__name__) from exc


def _set_limit(kind: int, value: int) -> None:
    hard = resource.getrlimit(kind)[1]
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def _pdf_worker(
    data_reader: Connection,
    reply_writer: Connection,
    max_chars: int,
    max_pages: int,
    memory_bytes: int,
    cpu_seconds: int,
) -> None:
    os.environ.clear()
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    _set_limit(resource.RLIMIT_CORE, 0)
    _set_limit(resource.RLIMIT_CPU, cpu_seconds)
    _set_limit(resource.RLIMIT_AS, memory_bytes)
    try:
        pdf = extract_pdf_text(data_reader.recv_bytes(), max_chars, max_pages)
        reply: dict[str, Any] = {"text": pdf.text, "pages": pdf.pages, "truncated": pdf.truncated}
    except MemoryError:
        reply = {"error": "memory"}
    except PdfError:
        reply = {"error": "pdf"}
    reply_writer.send_bytes(json.dumps(reply).encode())


def _receive(reply_reader: Connection, deadline: float, timeout: float, max_chars: int) -> dict[str, Any]:
    if reply_reader.poll(max(0.0, deadline - time.monotonic())):
        try:
            return json.loads(reply_reader.recv_bytes(12 * max_chars + 1024))
        except (EOFError, OSError, ValueError):
            if time.monotonic() < deadline:
                raise PdfLimitError("worker") from None
    raise PdfTimeout(timeout)


def read_pdf(data: bytes, max_chars: int, time_left: float | None = None) -> PdfText:
    timeout = PDF_TIMEOUT if time_left is None else max(0.0, min(PDF_TIMEOUT, time_left))
    context = multiprocessing.get_context("spawn")
    data_reader, data_writer = context.Pipe(duplex=False)
    reply_reader, reply_writer = context.Pipe(duplex=False)
    limits = (PDF_MAX_PAGES, PDF_MEMORY_BYTES, math.ceil(timeout) + 1)
    worker = context.Process(target=_pdf_worker, args=(data_reader, reply_writer, max_chars, *limits), daemon=True)
    watchdog = threading.Timer(timeout, worker.kill)
    watchdog.daemon = True
    try:
        try:
            worker.start()
        except OSError:
            raise PdfLimitError("start") from None
        deadline = time.monotonic() + timeout
        watchdog.start()
        data_reader.close()
        reply_writer.close()
        with contextlib.suppress(OSError):
            data_writer.send_bytes(data)
        data_writer.close()
        reply = _receive(reply_reader, deadline, timeout, max_chars)
    finally:
        watchdog.cancel()
        if watchdog.is_alive():
            watchdog.join()
        for connection in (data_reader, data_writer, reply_reader, reply_writer):
            connection.close()
        if worker.pid is not None:
            worker.kill()
            worker.join()
            worker.close()
    if reply.get("error") == "memory":
        raise PdfLimitError("memory")
    if "error" in reply:
        raise PdfError(reply["error"])
    return PdfText(reply["text"], reply["pages"], reply["truncated"])
