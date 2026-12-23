from typing import Any
from urllib.parse import unquote

import pytest
from conftest import (
    ALICE,
    DEV,
    DEV_ID,
    GEO,
    HOST,
    PDF,
    PHOTO,
    ROUND,
    STICKER,
    VOICE,
    Clock,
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

from tg_mcp.files import (
    LINK_MAX_AGE,
    LINK_TTL,
    MAX_LINKS,
    MAX_NAME_BYTES,
    FileLinks,
    MediaFile,
    content_disposition,
    media_file,
    requested_range,
    safe_file_name,
    safe_mime_type,
)


def some_file(file_id: int = 1) -> MediaFile:
    message = make_message(DEV, 1, "", sender=ALICE, media=document(size=10))
    message.media.document.id = file_id
    file = media_file(message)
    assert file is not None
    return file


def named(file_name: str) -> types.DocumentAttributeFilename:
    return types.DocumentAttributeFilename(file_name=file_name)


def link_harness(media: Any, **env: Any) -> Harness:
    chat = FakeChat(DEV, [make_message(DEV, 7, "", sender=ALICE, media=media)])
    return make_harness(FakeTelegramClient([chat]), **env)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("Отчёт за май.docx", "Отчёт за май.docx"),
        ("archive.tar.gz", "archive.tar.gz"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\a.txt", "a.txt"),
        ("dir/", "file_7.pdf"),
        ("..", "file_7.pdf"),
        ("", "file_7.pdf"),
        (None, "file_7.pdf"),
        ("???.docx", "file_7.docx"),
        (".bashrc", "bashrc"),
        ("...hidden.txt", "hidden.txt"),
        ("--output=x.txt", "outputx.txt"),
        (" - .-a.txt", "a.txt"),
        ("a\r\nSet-Cookie: x=1.txt", "a Set-Cookie x1.txt"),
        ('a"; rm -rf ~; ".txt', "a rm -rf.txt"),
        ("a'$(id)`id`.txt", "aidid.txt"),
        ("a*?[b]{c}<d>|e&f!#%^.txt", "abcdef.txt"),
        ("a\u202egpj.exe", "agpj.exe"),
        ("a\x00\x1b[31m\x7f\u200b.txt", "a31m.txt"),
        ("a\ud800b.txt", "ab.txt"),
        ("a\u00a0\u2028 b.txt", "a b.txt"),
        ("name.$$$", "name"),
        ("name. ", "name"),
        ("Mr. Smith notes", "Mr. Smith notes"),
        (" report.pdf ", "report.pdf"),
    ],
)
def test_file_name_is_made_safe(raw: str | None, expected: str) -> None:
    assert safe_file_name(raw, "application/pdf", 7) == expected


@pytest.mark.parametrize("raw", ["я" * 300 + ".pdf", "\U0001f600" * 300 + ".pdf", "a. " * 200 + ".pdf"])
def test_long_file_name_keeps_its_extension(raw: str) -> None:
    name = safe_file_name(raw, None, 7)
    assert MAX_NAME_BYTES - 10 <= len(name.encode()) <= MAX_NAME_BYTES
    assert name.endswith(".pdf")


def test_long_extension_is_not_an_extension() -> None:
    name = safe_file_name("a." + "b" * 300, None, 7)
    assert name == ("a." + "b" * 300)[:MAX_NAME_BYTES]


@pytest.mark.parametrize(
    ("mime", "extension"),
    [
        ("audio/ogg", ".ogg"),
        ("video/mp4", ".mp4"),
        ("application/x-tgsticker", ".tgs"),
        ("image/webp", ".webp"),
        ("application/octet-stream", ""),
        ("application/x-unheard-of", ""),
        ("bad mime", ""),
        (None, ""),
    ],
)
def test_nameless_file_gets_an_extension_by_mime(mime: str | None, extension: str) -> None:
    assert safe_file_name(None, mime, 7) == f"file_7{extension}"


@pytest.mark.parametrize("mime", ["video/mp4", "image/svg+xml", "application/vnd.ms-excel", "Text/HTML"])
def test_plain_mime_is_kept(mime: str) -> None:
    assert safe_mime_type(mime) == mime


@pytest.mark.parametrize(
    "mime",
    [None, "", "video", "a/b/c", "text/html; charset=x", "a/b\r\nX: y", "a/b\n", "текст/html", "a/" + "b" * 200],
)
def test_strange_mime_becomes_octet_stream(mime: str | None) -> None:
    assert safe_mime_type(mime) == "application/octet-stream"


def test_content_disposition_has_ascii_and_utf8_names() -> None:
    value = content_disposition("Отчёт 1.pdf")
    assert value == ("attachment; filename=\"_____ 1.pdf\"; filename*=UTF-8''%D0%9E%D1%82%D1%87%D1%91%D1%82%201.pdf")
    assert unquote(value.rpartition("''")[2]) == "Отчёт 1.pdf"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=0-0", range(0, 1)),
        ("bytes=2-5", range(2, 6)),
        ("bytes=5-", range(5, 10)),
        ("bytes=5-99", range(5, 10)),
        ("bytes=-3", range(7, 10)),
        ("bytes=-99", range(0, 10)),
        ("Bytes=0-", range(0, 10)),
        ("bytes=0-1,3-4", None),
        ("bytes=5-2", None),
        ("bytes=-", None),
        ("bytes=a-b", None),
        ("bytes=٣-", None),
        ("bytes=" + "9" * 5000 + "-", None),
        ("items=0-1", None),
        ("", None),
    ],
)
def test_requested_range(header: str, expected: range | None) -> None:
    assert requested_range(header, 10) == expected


@pytest.mark.parametrize("header", ["bytes=10-", "bytes=10-20", "bytes=99-", "bytes=-0"])
def test_range_outside_the_file_is_empty(header: str) -> None:
    requested = requested_range(header, 10)
    assert requested is not None
    assert len(requested) == 0


def test_link_lives_for_ttl() -> None:
    clock = Clock()
    links = FileLinks(clock)
    token = links.issue(DEV_ID, 7, some_file())
    clock.now += LINK_TTL - 1
    link = links.find(token)
    assert link is not None
    assert (link.chat_id, link.message_id, link.file.file_id) == (DEV_ID, 7, 1)
    clock.now += 1
    assert links.find(token) is None
    clock.now -= 1
    assert links.find(token) is None


def test_tokens_are_long_and_different() -> None:
    links = FileLinks(Clock())
    tokens = {links.issue(DEV_ID, 7, some_file()) for _ in range(20)}
    assert len(tokens) == 20
    assert all(len(t) >= 43 for t in tokens)
    assert links.find("") is None
    assert links.find("x" * 43) is None


def test_finished_download_extends_the_link_but_not_beyond_max_age() -> None:
    clock = Clock()
    links = FileLinks(clock)
    token = links.issue(DEV_ID, 7, some_file())
    issued = clock.now
    while clock.now < issued + LINK_MAX_AGE:
        link = links.find(token)
        assert link is not None
        with links.downloading(link):
            clock.now += LINK_TTL / 2
        clock.now += LINK_TTL / 2 - 1
    assert clock.now < issued + LINK_MAX_AGE + LINK_TTL
    assert links.find(token) is None


def test_link_can_be_resumed_while_its_download_is_still_running() -> None:
    clock = Clock()
    links = FileLinks(clock)
    token = links.issue(DEV_ID, 7, some_file())
    link = links.find(token)
    assert link is not None
    with links.downloading(link):
        clock.now += LINK_TTL * 3
        assert links.find(token) is link
        links.issue(DEV_ID, 8, some_file())
        assert links.find(token) is link
        clock.now += LINK_MAX_AGE
        assert links.find(token) is None
    assert links.find(token) is None


def test_the_oldest_link_gives_way_to_a_new_one() -> None:
    clock = Clock()
    links = FileLinks(clock)
    tokens = [links.issue(DEV_ID, i, some_file()) for i in range(MAX_LINKS + 1)]
    assert links.find(tokens[0]) is None
    assert all(links.find(t) is not None for t in tokens[1:])


def test_a_link_in_use_outlives_older_idle_ones() -> None:
    links = FileLinks(Clock())
    first = links.issue(DEV_ID, 0, some_file())
    link = links.find(first)
    assert link is not None
    with links.downloading(link):
        others = [links.issue(DEV_ID, i, some_file()) for i in range(1, MAX_LINKS + 1)]
        assert links.find(first) is link
        assert links.find(others[0]) is None
        assert all(links.find(t) is not None for t in others[1:])


async def test_curl_hint_downloads_into_a_new_directory() -> None:
    tools = {t.name: t for t in await link_harness(None).mcp.list_tools()}
    hint = tools["get_file_link"].description or ""
    assert "d=$(mktemp -d)" in hint
    assert '-o "$d/<file_name>"' in hint
    assert "-o '" not in hint


def test_expired_links_are_dropped_before_live_ones() -> None:
    clock = Clock()
    links = FileLinks(clock)
    first = links.issue(DEV_ID, 0, some_file())
    others = [links.issue(DEV_ID, i, some_file()) for i in range(1, MAX_LINKS)]
    link = links.find(first)
    assert link is not None
    clock.now += LINK_TTL - 1
    with links.downloading(link):
        pass
    clock.now += 1
    links.issue(DEV_ID, 1000, some_file())
    assert links.find(first) is link
    assert all(links.find(t) is None for t in others)


@pytest.mark.parametrize(
    ("media", "kind", "name", "mime", "size"),
    [
        (PDF, "document", "report.pdf", "application/pdf", 2048),
        (VOICE, "voice", "file_7.ogg", "audio/ogg", 1024),
        (ROUND, "video_note", "file_7.mp4", "video/mp4", 1024),
        (STICKER, "sticker", "file_7.webp", "image/webp", 1024),
        (photo_media(), "photo", "photo_7.jpg", "image/jpeg", 600_000),
        (
            document(named("../a'$x.mp4"), types.DocumentAttributeVideo(5, 10, 10), mime="video/mp4", size=3 * 2**30),
            "video",
            "ax.mp4",
            "video/mp4",
            3 * 2**30,
        ),
        (document(named("a.zip"), mime="x\r\ny", size=5), "document", "a.zip", "application/octet-stream", 5),
    ],
)
async def test_get_file_link_describes_the_file(media: Any, kind: str, name: str, mime: str, size: int) -> None:
    h = link_harness(media, MEDIA_MAX_BYTES=1)
    data = await h.call("get_file_link", chat_id=DEV_ID, message_id=7)
    url = data.pop("url")
    assert data == {
        "chat": {"id": DEV_ID, "title": "Dev", "type": "supergroup"},
        "message_id": 7,
        "type": kind,
        "file_name": name,
        "mime_type": mime,
        "size": size,
        "expires_in": 600,
    }
    prefix, _, token = url.rpartition("/")
    assert prefix == f"https://{HOST}/files"
    link = h.links.find(token)
    assert link is not None
    assert (link.chat_id, link.message_id) == (DEV_ID, 7)
    assert not {"iter_download", "download_media"} & set(h.client.call_names())


async def test_each_call_gives_its_own_link() -> None:
    h = link_harness(PDF)
    urls = [(await h.call("get_file_link", chat_id=DEV_ID, message_id=7))["url"] for _ in range(2)]
    assert urls[0] != urls[1]


@pytest.mark.parametrize(
    "media",
    [
        None,
        GEO,
        PHOTO,
        types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
        types.MessageMediaDocument(document=types.DocumentEmpty(id=1)),
        photo_media(types.PhotoStrippedSize("i", b"x")),
        document(size=0),
    ],
)
async def test_message_without_a_file_gets_no_link(media: Any) -> None:
    with pytest.raises(ToolError, match="нет файла"):
        await link_harness(media).call("get_file_link", chat_id=DEV_ID, message_id=7)


async def test_link_needs_a_domain() -> None:
    h = link_harness(PDF, DOMAIN=None)
    with pytest.raises(ToolError, match="DOMAIN"):
        await h.call("get_file_link", chat_id=DEV_ID, message_id=7)
    assert h.client.calls == []


@pytest.mark.parametrize("message_id", [0, -1, 2**31])
async def test_bad_message_id_is_refused_without_touching_telegram(message_id: int) -> None:
    h = link_harness(PDF)
    with pytest.raises(ToolError, match="message_id"):
        await h.call("get_file_link", chat_id=DEV_ID, message_id=message_id)
    assert h.client.calls == []


async def test_missing_message_gets_no_link() -> None:
    with pytest.raises(ToolError, match="не найдено"):
        await link_harness(PDF).call("get_file_link", chat_id=DEV_ID, message_id=99)
