import asyncio
import base64
import io
import json
import logging
import multiprocessing
import os
import threading
import time
from typing import Any

import pytest
from conftest import (
    ALICE,
    DEV,
    DEV_ID,
    GEO,
    JPEG,
    PDF,
    PNG,
    ROUND,
    SESSION,
    STICKER,
    VOICE,
    FakeChat,
    FakeTelegramClient,
    Harness,
    document,
    make_harness,
    make_message,
    make_pdf,
    photo_media,
)
from mcp.server.mcpserver.exceptions import ToolError
from pypdf import PdfReader, PdfWriter
from telethon import errors, utils
from telethon.tl import functions, types

from tg_mcp import media
from tg_mcp.media import (
    PdfError,
    PdfText,
    PdfTimeout,
    extract_pdf_text,
    fix_surrogates,
    is_text_document,
    pick_photo_size,
    read_pdf,
    smallest_photo_bytes,
)
from tg_mcp.telegram import SessionInvalid


def media_harness(
    media: Any,
    *,
    files: dict[int, bytes] | None = None,
    transcripts: dict[int, list[tuple[str, bool]]] | None = None,
    **env: Any,
) -> Harness:
    chat = FakeChat(
        DEV, [make_message(DEV, 1, "", sender=ALICE, media=media)], files=files or {}, transcripts=transcripts or {}
    )
    return make_harness(FakeTelegramClient([chat]), **env)


async def test_photo_is_largest_size_within_image_cap() -> None:
    h = media_harness(photo_media(), files={1: JPEG})
    content = await h.content("get_media", chat_id=DEV_ID, message_id=1)
    meta = json.loads(content[0].text)
    assert (meta["type"], meta["width"], meta["height"], meta["bytes"]) == ("photo", 800, 600, len(JPEG))
    assert (meta["chat"]["id"], meta["message_id"]) == (DEV_ID, 1)
    assert (content[1].type, content[1].mime_type) == ("image", "image/jpeg")
    assert base64.b64decode(content[1].data) == JPEG
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "x"}) in h.client.calls
    assert h.client.forbidden_calls() == []


async def test_image_cap_is_configurable() -> None:
    h = media_harness(photo_media(), files={1: JPEG}, MEDIA_IMAGE_MAX_BYTES=200_000)
    await h.content("get_media", chat_id=DEV_ID, message_id=1)
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "y"}) in h.client.calls


def test_pick_photo_size() -> None:
    small = [types.PhotoSize("m", 320, 240, 10_000), types.PhotoSize("x", 800, 600, 60_000)]
    assert pick_photo_size(small, 100_000).type == "x"
    progressive = types.PhotoSizeProgressive("y", 1280, 960, [20_000, 80_000, 150_000])
    sizes = [*small, progressive, types.PhotoSize("w", 2560, 1920, 600_000)]
    assert pick_photo_size(sizes, 200_000) is progressive
    assert pick_photo_size(sizes, 149_999).type == "x"
    assert pick_photo_size(sizes, 5_000) is None
    assert smallest_photo_bytes(sizes) == 10_000
    assert pick_photo_size([types.PhotoStrippedSize("i", b"x")], 100_000) is None


def test_photo_sizes_without_bytes_are_skipped() -> None:
    empty = types.PhotoSizeProgressive("y", 1280, 960, [])
    sizes = [types.PhotoSize("m", 320, 240, 10_000), empty, types.PhotoSizeEmpty("s")]
    assert pick_photo_size(sizes, 100_000).type == "m"
    assert smallest_photo_bytes([empty, types.PhotoStrippedSize("i", b"x")]) is None


async def test_photo_with_no_size_within_image_cap_is_refused_without_download() -> None:
    h = media_harness(photo_media(), files={1: JPEG}, MEDIA_IMAGE_MAX_BYTES=5000)
    with pytest.raises(ToolError, match="10000 байт больше MEDIA_IMAGE_MAX_BYTES=5000"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "download_media" not in h.client.call_names()


async def test_photo_without_downloadable_sizes_is_a_clear_error() -> None:
    h = media_harness(photo_media(types.PhotoStrippedSize("i", b"x")), files={1: JPEG})
    with pytest.raises(ToolError, match="нет размеров"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    with pytest.raises(ToolError, match="нет размеров"):
        await media_harness(types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))).call(
            "get_media", chat_id=DEV_ID, message_id=1
        )
    assert "download_media" not in h.client.call_names()


async def test_image_cap_never_exceeds_media_max_bytes() -> None:
    h = media_harness(photo_media(), files={1: JPEG}, MEDIA_IMAGE_MAX_BYTES=200_000, MEDIA_MAX_BYTES=70_000)
    await h.content("get_media", chat_id=DEV_ID, message_id=1)
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "x"}) in h.client.calls


async def test_download_returning_nothing_is_a_clear_error() -> None:
    h = media_harness(photo_media())
    with pytest.raises(ToolError, match="не отдал файл"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "x"}) in h.client.calls


async def test_file_over_limit_is_refused_without_download() -> None:
    h = media_harness(photo_media(), files={1: JPEG}, MEDIA_MAX_BYTES=1000)
    with pytest.raises(ToolError, match="MEDIA_MAX_BYTES"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "download_media" not in h.client.call_names()


@pytest.mark.parametrize(("media", "pattern"), [(STICKER, "sticker"), (GEO, "geo"), (None, "нет медиа")])
async def test_unsupported_media_is_a_clear_error(media: Any, pattern: str) -> None:
    with pytest.raises(ToolError, match=pattern):
        await media_harness(media).call("get_media", chat_id=DEV_ID, message_id=1)


@pytest.mark.parametrize(
    ("media", "env"),
    [
        (STICKER, {}),
        (document(types.DocumentAttributeVideo(duration=5, w=10, h=10), mime="video/mp4"), {}),
        (document(types.DocumentAttributeFilename(file_name="a.zip"), mime="application/zip"), {}),
        (PDF, {"MEDIA_MAX_BYTES": 1000}),
        (photo_media(), {"MEDIA_MAX_BYTES": 1000}),
        (document(mime="image/jpeg", size=3_000_000), {}),
    ],
)
async def test_refused_file_is_offered_as_a_link(media: Any, env: dict[str, Any]) -> None:
    h = media_harness(media, **env)
    with pytest.raises(ToolError, match="get_file_link"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert (await h.call("get_file_link", chat_id=DEV_ID, message_id=1))["url"]


@pytest.mark.parametrize("media", [GEO, None, types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))])
async def test_media_without_a_file_is_not_offered_as_a_link(media: Any) -> None:
    with pytest.raises(ToolError) as excinfo:
        await media_harness(media).call("get_media", chat_id=DEV_ID, message_id=1)
    assert "get_file_link" not in str(excinfo.value)


async def test_missing_message_is_a_clear_error() -> None:
    with pytest.raises(ToolError, match="не найдено"):
        await media_harness(PDF).call("get_media", chat_id=DEV_ID, message_id=99)


@pytest.mark.parametrize("message_id", [0, -1, 2**31])
async def test_bad_message_id_is_refused_without_touching_telegram(message_id: int) -> None:
    h = media_harness(photo_media(), files={1: JPEG})
    with pytest.raises(ToolError, match="message_id"):
        await h.call("get_media", chat_id=DEV_ID, message_id=message_id)
    assert h.client.calls == []


async def test_small_image_document_returns_original() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="s.png"), mime="image/png", size=50_000)
    doc.document.thumbs = [types.PhotoSize("m", 320, 200, 9_000)]
    h = media_harness(doc, files={1: PNG})
    content = await h.content("get_media", chat_id=DEV_ID, message_id=1)
    assert (content[1].type, content[1].mime_type) == ("image", "image/png")
    assert base64.b64decode(content[1].data) == PNG
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": None}) in h.client.calls


async def test_large_image_document_returns_its_preview() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="s.png"), mime="image/png", size=3_000_000)
    doc.document.thumbs = [types.PhotoSize("m", 320, 200, 9_000)]
    h = media_harness(doc, files={1: JPEG})
    content = await h.content("get_media", chat_id=DEV_ID, message_id=1)
    meta = json.loads(content[0].text)
    assert (meta["width"], meta["height"], meta["preview"]) == (320, 200, True)
    assert (content[1].type, content[1].mime_type) == ("image", "image/jpeg")
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "m"}) in h.client.calls


async def test_large_image_document_without_fitting_preview_is_refused() -> None:
    doc = document(mime="image/jpeg", size=3_000_000)
    doc.document.thumbs = [
        types.PhotoStrippedSize("i", b"x"),
        types.PhotoSizeProgressive("y", 1280, 960, [20_000, 50_000]),
        types.PhotoSize("m", 320, 200, 9_000),
    ]
    h = media_harness(doc, files={1: JPEG}, MEDIA_IMAGE_MAX_BYTES=5000)
    with pytest.raises(ToolError, match="Картинка 3000000 байт больше MEDIA_IMAGE_MAX_BYTES=5000"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "download_media" not in h.client.call_names()


async def test_progressive_document_preview_is_not_used() -> None:
    doc = document(mime="image/jpeg", size=3_000_000)
    doc.document.thumbs = [
        types.PhotoSize("m", 320, 200, 9_000),
        types.PhotoSizeProgressive("y", 1280, 960, [20_000, 50_000]),
    ]
    h = media_harness(doc, files={1: JPEG})
    await h.content("get_media", chat_id=DEV_ID, message_id=1)
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": "m"}) in h.client.calls


async def test_other_image_document_is_unsupported() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="s.bmp"), mime="image/bmp", size=500)
    with pytest.raises(ToolError, match="Тип медиа document не поддерживается"):
        await media_harness(doc, files={1: b"BM"}).call("get_media", chat_id=DEV_ID, message_id=1)


async def test_media_log_has_kind_and_size_but_no_bytes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    h = media_harness(photo_media(), files={1: JPEG})
    content = await h.content("get_media", chat_id=DEV_ID, message_id=1)
    assert f"tool=get_media chat_id={DEV_ID} message_id=1 kind=photo bytes={len(JPEG)}" in caplog.text
    assert content[1].data not in caplog.text
    assert "fake-jpeg" not in caplog.text


REAL_PDF_WORKER = media._pdf_worker


def slow_pdf_worker(*args: Any) -> None:
    time.sleep(0.5)
    REAL_PDF_WORKER(*args)


def env_reporting_pdf_worker(*args: Any) -> None:
    def report(data: bytes, max_chars: int, max_pages: int) -> PdfText:
        return PdfText(json.dumps(sorted(os.environ)), 1, False)

    media.extract_pdf_text = report
    REAL_PDF_WORKER(*args)


def track_read_pdf(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    stats = {"calls": 0, "running": 0, "peak": 0}
    lock = threading.Lock()

    def tracked(*args: Any) -> PdfText:
        with lock:
            stats["calls"] += 1
            stats["running"] += 1
            stats["peak"] = max(stats["peak"], stats["running"])
        try:
            return read_pdf(*args)
        finally:
            with lock:
                stats["running"] -= 1

    monkeypatch.setattr("tg_mcp.tools_media.read_pdf", tracked)
    return stats


def merged_pdf(*texts: str) -> bytes:
    writer = PdfWriter()
    for text in texts:
        writer.append(PdfReader(io.BytesIO(make_pdf(text))))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def encrypted_pdf(user_password: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf("Locked text"))))
    writer.encrypt(user_password=user_password, owner_password="owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


async def test_text_file_is_decoded_with_broken_bytes_replaced() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="notes.log"), size=13)
    data = await media_harness(doc, files={1: "привет ".encode() + b"\xff"}).call(
        "get_media", chat_id=DEV_ID, message_id=1
    )
    assert (data["type"], data["text"], data["truncated"]) == ("text", "привет \ufffd", False)


async def test_text_mime_without_known_extension_is_text() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="Makefile"), mime="text/x-makefile")
    assert (await media_harness(doc, files={1: b"all:"}).call("get_media", chat_id=DEV_ID, message_id=1))[
        "text"
    ] == "all:"


async def test_long_text_is_cut_to_response_budget() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="big.txt"), mime="text/plain")
    h = media_harness(doc, files={1: b"x" * 20_000}, MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1000)
    raw = await h.raw("get_media", chat_id=DEV_ID, message_id=1)
    data = json.loads(raw)
    assert len(raw) <= 5000
    assert (data["truncated"], data["text_length"]) == (True, 20_000)


async def test_pdf_text_and_page_count() -> None:
    data = await media_harness(PDF, files={1: make_pdf("Hello PDF")}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["type"] == "pdf"
    assert "Hello PDF" in data["text"]
    assert (data["pages"], data["truncated"]) == (1, False)


async def test_pdf_without_text_layer_says_so() -> None:
    data = await media_harness(PDF, files={1: make_pdf("")}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["text"] == ""
    assert "текстового слоя" in data["note"]


async def test_broken_pdf_is_a_clear_error() -> None:
    with pytest.raises(ToolError, match="PDF"):
        await media_harness(PDF, files={1: b"%PDF-1.4 garbage"}).call("get_media", chat_id=DEV_ID, message_id=1)


async def test_text_file_answer_fields() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="Notes.TXT"))
    h = media_harness(doc, files={1: b"hi"})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["chat"]["id"] == DEV_ID
    assert {k: v for k, v in data.items() if k != "chat"} == {
        "message_id": 1,
        "type": "text",
        "file_name": "Notes.TXT",
        "text": "hi",
        "truncated": False,
    }
    assert ("download_media", {"peer": DEV_ID, "msg_id": 1, "thumb": None}) in h.client.calls
    assert h.client.forbidden_calls() == []


async def test_pdf_is_recognised_by_extension() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="SCAN.PDF"))
    data = await media_harness(doc, files={1: make_pdf("Hello PDF")}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["type"], data["file_name"], data["text"]) == ("pdf", "SCAN.PDF", "Hello PDF")
    assert "note" not in data


@pytest.mark.parametrize(
    "media",
    [PDF, document(types.DocumentAttributeFilename(file_name="notes.txt"), mime="text/plain", size=2048)],
)
async def test_document_over_limit_is_refused_without_download(media: Any) -> None:
    h = media_harness(media, files={1: b"x"}, MEDIA_MAX_BYTES=1000)
    with pytest.raises(ToolError, match="Файл 2048 байт больше MEDIA_MAX_BYTES=1000"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "download_media" not in h.client.call_names()


async def test_text_budget_counts_json_escapes() -> None:
    doc = document(types.DocumentAttributeFilename(file_name="quotes.csv"))
    h = media_harness(doc, files={1: b'"\n' * 10_000}, MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1000)
    raw = await h.raw("get_media", chat_id=DEV_ID, message_id=1)
    data = json.loads(raw)
    assert 3000 < len(raw) <= 5000
    assert (data["truncated"], data["text_length"]) == (True, 20_000)
    assert data["text"].startswith('"\n"')


async def test_long_pdf_is_cut_to_response_budget() -> None:
    h = media_harness(PDF, files={1: make_pdf("x" * 20_000)}, MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1000)
    raw = await h.raw("get_media", chat_id=DEV_ID, message_id=1)
    data = json.loads(raw)
    assert 3000 < len(raw) <= 5000
    assert (data["truncated"], data["pages"]) == (True, 1)
    assert "text_length" not in data


async def test_password_protected_pdf_is_a_clear_error() -> None:
    with pytest.raises(ToolError, match="защищён паролем"):
        await media_harness(PDF, files={1: encrypted_pdf("secret")}).call("get_media", chat_id=DEV_ID, message_id=1)


async def test_file_log_has_kind_bytes_and_pages_but_no_text_or_name(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    pdf = make_pdf("Hello PDF")
    await media_harness(PDF, files={1: pdf}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert f"tool=get_media chat_id={DEV_ID} message_id=1 kind=pdf bytes={len(pdf)} pages=1 " in caplog.text
    assert "Hello PDF" not in caplog.text
    assert "report.pdf" not in caplog.text


@pytest.mark.parametrize(
    ("mime", "name", "expected"),
    [
        ("text/plain", None, True),
        ("TEXT/CSV", "data.bin", True),
        (None, "README.MD", True),
        ("application/octet-stream", "data.json", True),
        ("application/octet-stream", "server.log", True),
        ("application/octet-stream", "table.csv", True),
        ("application/json", "data.bin", False),
        ("application/pdf", "report.pdf", False),
        (None, None, False),
    ],
)
def test_is_text_document(mime: str | None, name: str | None, expected: bool) -> None:
    assert is_text_document(mime, name) is expected


def test_pdf_pages_are_joined_and_empty_pages_skipped() -> None:
    assert extract_pdf_text(merged_pdf("one", "", "three"), 100) == PdfText("one\n\nthree", 3, False)


def test_pdf_extraction_stops_at_max_chars() -> None:
    assert extract_pdf_text(make_pdf("Hello PDF"), 9) == PdfText("Hello PDF", 1, False)
    assert extract_pdf_text(make_pdf("Hello PDF"), 5) == PdfText("Hello", 1, True)
    assert extract_pdf_text(merged_pdf("one", "two", "three"), 3) == PdfText("one", 3, True)


def test_pdf_with_user_password_is_pdf_error() -> None:
    with pytest.raises(PdfError):
        extract_pdf_text(encrypted_pdf("secret"), 100)


def test_pdf_with_only_owner_password_is_read() -> None:
    assert extract_pdf_text(encrypted_pdf(""), 100) == PdfText("Locked text", 1, False)


def test_any_pdf_parser_failure_is_pdf_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_reader(*args: Any, **kwargs: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("pypdf.PdfReader", broken_reader)
    with pytest.raises(PdfError):
        extract_pdf_text(make_pdf("Hello PDF"), 100)


def test_memory_error_is_not_reported_as_broken_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    def exhausted_reader(*args: Any, **kwargs: Any) -> Any:
        raise MemoryError

    monkeypatch.setattr("pypdf.PdfReader", exhausted_reader)
    with pytest.raises(MemoryError):
        extract_pdf_text(make_pdf("Hello PDF"), 100)


def test_pdf_extraction_stops_at_page_cap() -> None:
    assert extract_pdf_text(merged_pdf("one", "two", "three"), 100, max_pages=2) == PdfText("one\n\ntwo", 3, True)
    assert extract_pdf_text(merged_pdf("one", "two"), 100, max_pages=2) == PdfText("one\n\ntwo", 2, False)


async def test_pdf_is_parsed_in_a_child_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def in_server_process(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("PDF parsed in the server process")

    monkeypatch.setattr("pypdf.PdfReader", in_server_process)
    data = await media_harness(PDF, files={1: make_pdf("Hello PDF")}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["text"], data["pages"], data["truncated"]) == ("Hello PDF", 1, False)
    assert multiprocessing.active_children() == []


async def test_hanging_pdf_parse_is_killed_with_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.media.PDF_TIMEOUT", 0.01)
    h = media_harness(PDF, files={1: make_pdf("Hello PDF")})
    with pytest.raises(ToolError, match="PDF не удалось разобрать за 0.01 с"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert multiprocessing.active_children() == []


async def test_pdf_parse_out_of_memory_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.media.PDF_MEMORY_BYTES", 1 << 20)
    h = media_harness(PDF, files={1: make_pdf("x" * 8_000_000)})
    with pytest.raises(ToolError, match="PDF не удалось разобрать: превышен предел памяти"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert multiprocessing.active_children() == []


async def test_pdf_child_that_cannot_start_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_more_processes(self: Any) -> None:
        raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(multiprocessing.context.SpawnProcess, "start", no_more_processes)
    h = media_harness(PDF, files={1: make_pdf("Hello PDF")})
    with pytest.raises(ToolError, match="PDF не удалось разобрать: превышен предел"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)


async def test_pdf_child_does_not_see_server_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_SESSION", SESSION)
    monkeypatch.setattr("tg_mcp.media._pdf_worker", env_reporting_pdf_worker)
    data = await media_harness(PDF, files={1: make_pdf("Hello PDF")}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert json.loads(data["text"]) == []


def test_pdf_timeout_never_exceeds_time_left() -> None:
    with pytest.raises(PdfTimeout) as caught:
        read_pdf(make_pdf("Hello PDF"), 100, time_left=0.01)
    assert caught.value.seconds == 0.01
    assert multiprocessing.active_children() == []


async def test_pdf_parse_gets_time_left_before_soft_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float | None] = []

    def fake_read_pdf(data: bytes, max_chars: int, time_left: float | None) -> PdfText:
        seen.append(time_left)
        return PdfText("Hello PDF", 1, False)

    monkeypatch.setattr("tg_mcp.tools_media.read_pdf", fake_read_pdf)
    h = media_harness(PDF, files={1: make_pdf("Hello PDF")}, tool_timeout=50.0)
    assert (await h.call("get_media", chat_id=DEV_ID, message_id=1))["text"] == "Hello PDF"
    assert seen[0] is not None and 40.0 < seen[0] <= 45.0


async def test_pdf_pages_over_cap_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.media.PDF_MAX_PAGES", 2)
    h = media_harness(PDF, files={1: merged_pdf("one", "two", "three")})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["text"], data["pages"], data["truncated"]) == ("one\n\ntwo", 3, True)


async def test_second_pdf_waits_for_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.tools_media.PDF_SLOTS", asyncio.Semaphore(1))
    stats = track_read_pdf(monkeypatch)
    h = media_harness(PDF, files={1: make_pdf("Hello PDF")})
    first, second = await asyncio.gather(
        h.call("get_media", chat_id=DEV_ID, message_id=1), h.call("get_media", chat_id=DEV_ID, message_id=1)
    )
    assert first["text"] == second["text"] == "Hello PDF"
    assert (stats["calls"], stats["peak"]) == (2, 1)
    assert multiprocessing.active_children() == []


async def test_busy_pdf_slot_past_deadline_is_a_clear_error_without_a_child(monkeypatch: pytest.MonkeyPatch) -> None:
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr("tg_mcp.tools_media.PDF_SLOTS", slots)
    monkeypatch.setattr("tg_mcp.media._pdf_worker", slow_pdf_worker)
    stats = track_read_pdf(monkeypatch)
    pdf = make_pdf("Hello PDF")
    first = asyncio.create_task(media_harness(PDF, files={1: pdf}).call("get_media", chat_id=DEV_ID, message_id=1))
    async with asyncio.timeout(5):
        while not slots.locked():
            await asyncio.sleep(0.01)
    with pytest.raises(ToolError, match="Другой PDF ещё разбирается, повторите позже"):
        await media_harness(PDF, files={1: pdf}, tool_timeout=0.5).call("get_media", chat_id=DEV_ID, message_id=1)
    assert (await first)["text"] == "Hello PDF"
    assert (stats["calls"], stats["peak"]) == (1, 1)
    assert multiprocessing.active_children() == []


async def test_cancelled_pdf_call_keeps_the_slot_until_its_child_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr("tg_mcp.tools_media.PDF_SLOTS", slots)
    monkeypatch.setattr("tg_mcp.media._pdf_worker", slow_pdf_worker)
    stats = track_read_pdf(monkeypatch)
    h = media_harness(PDF, files={1: make_pdf("Hello PDF")})
    first = asyncio.create_task(h.call("get_media", chat_id=DEV_ID, message_id=1))
    async with asyncio.timeout(5):
        while stats["running"] == 0:
            await asyncio.sleep(0.01)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert slots.locked()
    monkeypatch.setattr("tg_mcp.media._pdf_worker", REAL_PDF_WORKER)
    assert (await h.call("get_media", chat_id=DEV_ID, message_id=1))["text"] == "Hello PDF"
    assert (stats["calls"], stats["peak"]) == (2, 1)
    assert multiprocessing.active_children() == []


def test_fix_surrogates() -> None:
    assert fix_surrogates("a\ud83d\ude00b\ud800c") == "a\U0001f600b\ufffdc"


async def test_voice_transcription_ready_at_once() -> None:
    h = media_harness(VOICE, transcripts={1: [("привет мир", False)]})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["type"], data["status"], data["text"], data["duration"]) == ("voice", "done", "привет мир", 7)
    assert "download_media" not in h.client.call_names()
    assert h.client.forbidden_calls() == []


async def test_transcription_answer_fields() -> None:
    h = media_harness(ROUND, transcripts={1: [("готово", False)]})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["chat"]["id"] == DEV_ID
    assert {k: v for k, v in data.items() if k != "chat"} == {
        "message_id": 1,
        "type": "video_note",
        "duration": 5,
        "status": "done",
        "text": "готово",
    }
    request = h.client.requests[-1]
    assert isinstance(request, functions.messages.TranscribeAudioRequest)
    assert (utils.get_peer_id(request.peer), request.msg_id) == (DEV_ID, 1)
    assert h.sleep.calls == []


async def test_pending_transcription_is_polled() -> None:
    h = media_harness(ROUND, transcripts={1: [("", True), ("готово", False)]})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["type"], data["status"], data["text"]) == ("video_note", "done", "готово")
    assert h.sleep.calls == [2.0]
    assert h.client.call_names().count("TranscribeAudioRequest") == 2


async def test_transcription_still_pending_is_not_an_error() -> None:
    h = media_harness(VOICE, transcripts={1: [("част", True)]})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["status"] == "pending"
    assert "повторите" in data["hint"]
    assert sum(h.sleep.calls) == 20.0
    assert h.client.call_names().count("TranscribeAudioRequest") == 11


async def test_transcription_ready_after_ten_seconds_is_awaited_in_the_same_call() -> None:
    h = media_harness(VOICE, transcripts={1: [("", True)] * 6 + [("готово", False)]})
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert (data["status"], data["text"]) == ("done", "готово")
    assert sum(h.sleep.calls) == 12.0


async def test_transcription_polling_stops_at_the_call_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.telegram.TRANSCRIBE_POLL_INTERVAL", 0.25)
    h = media_harness(VOICE, transcripts={1: [("", True)]}, tool_timeout=3.0)

    async def sleep(seconds: float) -> None:
        h.sleep.calls.append(seconds)
        await asyncio.sleep(seconds)

    h.gateway._sleep = sleep
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["status"] == "pending"
    assert 0 < len(h.sleep.calls) < 20


@pytest.mark.parametrize(("tool_timeout", "status", "sleeps"), [(2.0, "pending", []), (3.0, "done", [2.0])])
async def test_transcription_is_not_polled_past_the_call_deadline(
    tool_timeout: float, status: str, sleeps: list[float]
) -> None:
    h = media_harness(VOICE, transcripts={1: [("", True), ("готово", False)]}, tool_timeout=tool_timeout)
    data = await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert data["status"] == status
    assert h.sleep.calls == sleeps


async def test_transcription_without_premium_is_a_clear_error() -> None:
    h = media_harness(VOICE)
    h.client.op_errors["TranscribeAudioRequest"] = errors.PremiumAccountRequiredError(request=None)
    with pytest.raises(ToolError, match="PremiumAccountRequiredError.*Premium"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (errors.BadRequestError(None, "TRANSCRIPTION_FAILED"), "TRANSCRIPTION_FAILED"),
        (errors.BadRequestError(None, "MSG_VOICE_TOO_LONG"), "MSG_VOICE_TOO_LONG"),
        (errors.MsgIdInvalidError(request=None), "MsgIdInvalidError"),
    ],
)
async def test_failed_transcription_is_a_neutral_error_with_the_code(error: Exception, code: str) -> None:
    h = media_harness(VOICE)
    h.client.op_errors["TranscribeAudioRequest"] = error
    with pytest.raises(ToolError, match=f": Telegram не смог расшифровать сообщение: {code}$") as info:
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "Premium" not in str(info.value)


SESSION_ERRORS = [
    errors.AuthKeyUnregisteredError(request=None),
    errors.SessionRevokedError(request=None),
    errors.AuthKeyDuplicatedError(request=None),
    errors.UserDeactivatedBanError(request=None),
]


@pytest.mark.parametrize("error", SESSION_ERRORS, ids=lambda e: type(e).__name__)
async def test_session_errors_in_transcription_mark_the_session_invalid(error: Exception) -> None:
    h = media_harness(VOICE)
    h.client.op_errors["TranscribeAudioRequest"] = error
    with pytest.raises(SessionInvalid):
        await h.gateway.transcribe(DEV, 1)
    assert h.gateway.session_error == type(error).__name__


async def test_revoked_session_during_transcription_is_not_a_transcription_error() -> None:
    h = media_harness(VOICE)
    h.client.op_errors["TranscribeAudioRequest"] = errors.AuthKeyUnregisteredError(request=None)
    with pytest.raises(ToolError, match="login.py") as info:
        await h.call("get_media", chat_id=DEV_ID, message_id=1)
    assert "Premium" not in str(info.value)
    assert "расшифр" not in str(info.value).lower()


async def test_transcription_flood_wait_is_reported() -> None:
    h = media_harness(VOICE)
    h.client.flood["TranscribeAudioRequest"] = [10_000]
    with pytest.raises(ToolError, match="FloodWait"):
        await h.call("get_media", chat_id=DEV_ID, message_id=1)


async def test_voice_size_is_not_checked() -> None:
    h = media_harness(VOICE, transcripts={1: [("привет", False)]}, MEDIA_MAX_BYTES=1000)
    assert (await h.call("get_media", chat_id=DEV_ID, message_id=1))["text"] == "привет"


async def test_long_transcription_is_cut_to_response_budget() -> None:
    h = media_harness(VOICE, transcripts={1: [("x" * 20_000, False)]}, MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1000)
    raw = await h.raw("get_media", chat_id=DEV_ID, message_id=1)
    data = json.loads(raw)
    assert 3000 < len(raw) <= 5000
    assert (data["status"], data["truncated"]) == ("done", True)


async def test_transcription_log_has_status_and_length_but_no_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await media_harness(VOICE, transcripts={1: [("привет мир", False)]}).call("get_media", chat_id=DEV_ID, message_id=1)
    assert f"tool=get_media chat_id={DEV_ID} message_id=1 kind=voice status=done text_len=10 " in caplog.text
    assert "привет" not in caplog.text
