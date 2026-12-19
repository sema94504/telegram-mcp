import base64
import json
import logging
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
    STICKER,
    FakeChat,
    FakeTelegramClient,
    Harness,
    document,
    make_harness,
    make_message,
    photo_media,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon.tl import types

from tg_mcp.media import pick_photo_size, smallest_photo_bytes


def media_harness(media: Any, *, files: dict[int, bytes] | None = None, **env: Any) -> Harness:
    chat = FakeChat(DEV, [make_message(DEV, 1, "", sender=ALICE, media=media)], files=files or {})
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
