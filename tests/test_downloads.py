from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import uvicorn
from conftest import (
    ALICE,
    ALICE_ID,
    DEV,
    DEV_ID,
    HOST,
    INITIALIZE,
    MCP_HEADERS,
    SECRET,
    Clock,
    FakeChat,
    FakeTelegramClient,
    Harness,
    document,
    make_harness,
    make_message,
    photo_media,
)
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tg_mcp import downloads
from tg_mcp.app import Application, build_app
from tg_mcp.downloads import MAX_DOWNLOADS
from tg_mcp.files import LINK_TTL, FileLinks, MediaFile, media_file
from tg_mcp.telegram import PART_SIZE, DownloadIncomplete, TelegramGateway

FILE_ID = 1
MESSAGE_ID = 7
FILE_NAME = "секретное-имя-файла-6161.bin"
DATA = bytes(range(251)) * (2 * PART_SIZE // 251 + 100)
SIZE = len(DATA)


@dataclass
class Answer:
    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    complete: bool = False


@dataclass
class Site:
    harness: Harness
    app: Application
    clock: Clock

    @property
    def client(self) -> FakeTelegramClient:
        return self.harness.client

    async def link(self, message_id: int = MESSAGE_ID, chat_id: int = DEV_ID) -> str:
        data = await self.harness.call("get_file_link", chat_id=chat_id, message_id=message_id)
        self.client.calls.clear()
        return data["url"].removeprefix(f"https://{HOST}")

    async def request(
        self,
        path: str,
        method: str = "GET",
        *,
        gone: asyncio.Event | None = None,
        on_body: Callable[[Answer], Awaitable[None]] | None = None,
        **headers: str,
    ) -> Answer:
        answer = Answer()
        finished = asyncio.Event()
        incoming = [{"type": "http.request", "body": b"", "more_body": False}]
        fields = {"host": HOST, **{name.replace("_", "-"): value for name, value in headers.items()}}

        async def receive() -> dict[str, Any]:
            if incoming:
                return incoming.pop()
            waits = [asyncio.ensure_future(event.wait()) for event in (finished, gone) if event is not None]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                assert answer.status is None
                answer.status = message["status"]
                answer.headers = {k.decode(): v.decode() for k, v in message["headers"]}
                return
            assert answer.status is not None
            assert not answer.complete
            answer.body += message["body"]
            if on_body is not None:
                await on_body(answer)
            if not message.get("more_body", False):
                answer.complete = True
                finished.set()

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(k.encode(), v.encode()) for k, v in fields.items()],
        }
        await self.app(scope, receive, send)
        return answer


def file_message(media: Any = None, chat: Any = DEV) -> Any:
    if media is None:
        media = document(types.DocumentAttributeFilename(file_name=FILE_NAME), mime="video/mp4", size=SIZE)
    return make_message(chat, MESSAGE_ID, "", sender=ALICE, media=media)


def make_site(
    media: Any = None, *, data: bytes = DATA, request_timeout: float = 30.0, on_session_invalid: Any = None, **env: Any
) -> Site:
    client = FakeTelegramClient([FakeChat(DEV, [file_message(media)]), FakeChat(ALICE, [file_message(media, ALICE)])])
    client.file_data = {1: data, 2: data}
    clock = Clock()
    h = make_harness(
        client, request_timeout=request_timeout, on_session_invalid=on_session_invalid, links=FileLinks(clock), **env
    )
    return Site(h, build_app(h.settings, h.gateway, h.links), clock)


@pytest.fixture
def site() -> Site:
    return make_site()


async def start_downloads(site: Site, path: str, gone: list[asyncio.Event]) -> list[asyncio.Task[Answer]]:
    site.client.hang.add("GetFileRequest")
    running = [asyncio.create_task(site.request(path, gone=event)) for event in gone]
    async with asyncio.timeout(1):
        while len(site.client.pending) < len(gone):
            await asyncio.sleep(0)
    return running


def all_closed(client: FakeTelegramClient) -> bool:
    return bool(client.downloads) and all(d.closed for d in client.downloads)


async def test_file_is_downloaded_byte_for_byte(site: Site) -> None:
    answer = await site.request(await site.link())
    assert answer.status == 200
    assert answer.complete
    assert answer.body == DATA
    name = "%D1%81%D0%B5%D0%BA%D1%80%D0%B5%D1%82%D0%BD%D0%BE%D0%B5-%D0%B8%D0%BC%D1%8F-%D1%84%D0%B0%D0%B9%D0%BB%D0%B0"
    assert answer.headers == {
        "content-type": "video/mp4",
        "content-length": str(SIZE),
        "content-disposition": f'attachment; filename="{"_" * 9}-{"_" * 3}-{"_" * 5}-6161.bin"; '
        f"filename*=UTF-8''{name}-6161.bin",
        "accept-ranges": "bytes",
        "etag": '"1"',
        "x-content-type-options": "nosniff",
        "cache-control": "private, no-store",
        "referrer-policy": "no-referrer",
        "content-security-policy": "sandbox",
    }
    assert site.client.part_offsets() == [0, PART_SIZE, 2 * PART_SIZE]
    assert all_closed(site.client)
    assert not site.client.forbidden_calls()


async def test_largest_photo_is_downloaded() -> None:
    media = photo_media(
        types.PhotoSize("m", 320, 240, 10),
        types.PhotoSizeProgressive("w", 2560, 1920, [5, SIZE]),
        types.PhotoSize("x", 800, 600, 20),
    )
    site = make_site(media)
    answer = await site.request(await site.link())
    assert answer.body == DATA
    assert answer.headers["content-type"] == "image/jpeg"
    assert "photo_7.jpg" in answer.headers["content-disposition"]
    assert site.client.downloads[0].location.thumb_size == "w"


async def test_file_of_whole_parts_needs_no_extra_request() -> None:
    size = 2 * PART_SIZE
    site = make_site(document(size=size), data=DATA[:size])
    answer = await site.request(await site.link())
    assert answer.complete
    assert answer.body == DATA[:size]
    assert site.client.part_offsets() == [0, PART_SIZE]


@pytest.mark.parametrize(
    ("header", "start", "stop", "offsets"),
    [
        ("bytes=0-", 0, SIZE, [0, PART_SIZE, 2 * PART_SIZE]),
        ("bytes=0-0", 0, 1, [0]),
        (f"bytes=0-{PART_SIZE - 1}", 0, PART_SIZE, [0]),
        (f"bytes=0-{PART_SIZE}", 0, PART_SIZE + 1, [0, PART_SIZE]),
        (f"bytes={PART_SIZE - 1}-{PART_SIZE}", PART_SIZE - 1, PART_SIZE + 1, [0, PART_SIZE]),
        (f"bytes={PART_SIZE}-{PART_SIZE}", PART_SIZE, PART_SIZE + 1, [PART_SIZE]),
        (f"bytes={PART_SIZE + 1}-", PART_SIZE + 1, SIZE, [PART_SIZE, 2 * PART_SIZE]),
        (f"bytes={2 * PART_SIZE - 1}-", 2 * PART_SIZE - 1, SIZE, [PART_SIZE, 2 * PART_SIZE]),
        (f"bytes={SIZE - 1}-", SIZE - 1, SIZE, [2 * PART_SIZE]),
        (f"bytes=5-{SIZE * 9}", 5, SIZE, [0, PART_SIZE, 2 * PART_SIZE]),
        ("bytes=-1", SIZE - 1, SIZE, [2 * PART_SIZE]),
    ],
)
async def test_one_range_is_resumed_from_the_right_byte(
    site: Site, header: str, start: int, stop: int, offsets: list[int]
) -> None:
    answer = await site.request(await site.link(), range=header)
    assert answer.status == 206
    assert answer.complete
    assert answer.body == DATA[start:stop]
    assert answer.headers["content-range"] == f"bytes {start}-{stop - 1}/{SIZE}"
    assert answer.headers["content-length"] == str(stop - start)
    assert site.client.part_offsets() == offsets
    assert all_closed(site.client)


@pytest.mark.parametrize("header", [f"bytes={SIZE}-", "bytes=-0"])
async def test_range_outside_the_file_is_416(site: Site, header: str) -> None:
    answer = await site.request(await site.link(), range=header)
    assert (answer.status, answer.body, answer.complete) == (416, b"", True)
    assert answer.headers["content-range"] == f"bytes */{SIZE}"
    assert answer.headers["content-length"] == "0"
    assert site.client.part_offsets() == []


@pytest.mark.parametrize("header", ["bytes=0-1,5-6", "bytes=x-", "bytes=9-1", "lines=1-2"])
async def test_ranges_that_are_not_understood_give_the_whole_file(site: Site, header: str) -> None:
    answer = await site.request(await site.link(), range=header)
    assert answer.status == 200
    assert "content-range" not in answer.headers
    assert answer.body == DATA


@pytest.mark.parametrize(
    ("validator", "status"), [('"1"', 206), ('"2"', 200), ('W/"1"', 200), ("Tue, 01 Dec 2026 12:00:00 GMT", 200)]
)
async def test_if_range_resumes_only_the_same_file(site: Site, validator: str, status: int) -> None:
    answer = await site.request(await site.link(), range="bytes=5-9", if_range=validator)
    assert answer.status == status
    assert answer.body == (DATA[5:10] if status == 206 else DATA)


async def test_head_has_the_same_headers_and_reads_no_file(site: Site) -> None:
    path = await site.link()
    head = await site.request(path, "HEAD", range="bytes=5-9")
    assert (head.status, head.body, head.complete) == (200, b"", True)
    assert "GetFileRequest" not in site.client.call_names()
    assert head.headers == (await site.request(path)).headers


@pytest.mark.parametrize("api_key", [None, "k" * 40])
async def test_wrong_links_look_like_any_foreign_path(api_key: str | None) -> None:
    site = make_site(MCP_API_KEY=api_key)
    path = await site.link()
    foreign = await site.request("/nothing")
    assert foreign.status == 404
    token = path.removeprefix("/files/")
    wrong = [
        "/files",
        "/files/",
        "/files/x",
        f"/files/{token[:-1]}",
        f"/files/{token}x",
        f"/files/{token}/",
        f"/files/{token}/a.pdf",
        f"/files//{token}",
        f"//files/{token}",
        f"/Files/{token}",
        f"/{token}",
        f"/mcp/{token}",
        f"/mcp/{SECRET}{path}",
    ]
    for candidate in wrong:
        for method in ("GET", "HEAD"):
            assert await site.request(candidate, method) == foreign, candidate
    for method in ("POST", "PUT", "DELETE", "OPTIONS", "PATCH", "get"):
        assert await site.request(path, method) == foreign, method
    assert site.client.calls == []
    assert (await site.request(path)).status == 200


async def test_websocket_to_a_link_is_closed(site: Site) -> None:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    await site.app({"type": "websocket", "path": await site.link(), "headers": []}, None, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_mcp_endpoint_works_as_before(site: Site) -> None:
    transport = httpx2.ASGITransport(app=site.app)
    async with (
        site.app.mcp.session_manager.run(),
        httpx2.AsyncClient(transport=transport, base_url=f"http://{HOST}") as http,
    ):
        good = await http.post(f"/mcp/{SECRET}", headers=MCP_HEADERS, json=INITIALIZE)
        wrong = await http.post("/mcp/wrong", headers=MCP_HEADERS, json=INITIALIZE)
    assert (good.status_code, wrong.status_code) == (200, 404)
    assert "get_file_link" in good.json()["result"]["instructions"]


async def test_link_expires(site: Site) -> None:
    path = await site.link()
    site.clock.now += LINK_TTL - 1
    assert (await site.request(path, "HEAD")).status == 200
    site.clock.now += 1
    assert (await site.request(path)).status == 404
    assert (await site.request(path, "HEAD")).status == 404


async def test_running_download_outlives_the_link_and_extends_it(site: Site) -> None:
    path = await site.link()

    async def slowly(answer: Answer) -> None:
        site.clock.now += LINK_TTL

    answer = await site.request(path, on_body=slowly)
    assert answer.complete
    assert answer.body == DATA
    site.clock.now += LINK_TTL - 1
    assert (await site.request(path, range="bytes=5-")).status == 206


async def test_broken_download_extends_the_link(site: Site) -> None:
    path = await site.link()
    site.clock.now += LINK_TTL - 1
    site.client.part_errors[PART_SIZE] = [ConnectionError()]
    assert not (await site.request(path)).complete
    site.clock.now += LINK_TTL - 1
    rest = await site.request(path, range=f"bytes={PART_SIZE}-")
    assert rest.status == 206
    assert rest.body == DATA[PART_SIZE:]


async def test_third_download_waits_for_a_free_place(site: Site, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    path = await site.link()
    gone = [asyncio.Event() for _ in range(MAX_DOWNLOADS)]
    running = await start_downloads(site, path, gone)
    busy = await site.request(path)
    assert (busy.status, busy.complete) == (503, True)
    assert int(busy.headers["retry-after"]) > 0
    assert (await site.request(path, "HEAD")).status == 200
    gone[0].set()
    left = await asyncio.wait_for(running[0], 1)
    assert not left.complete
    site.client.hang.clear()
    assert (await site.request(path)).body == DATA
    assert (await site.request("/files/x")).status == 404
    gone[1].set()
    await asyncio.wait_for(running[1], 1)
    assert all_closed(site.client)
    assert "status=503" in caplog.text


async def test_failed_downloads_give_their_places_back(site: Site) -> None:
    path = await site.link()
    for _ in range(MAX_DOWNLOADS + 1):
        site.client.part_errors[PART_SIZE] = [ConnectionError()]
        assert not (await site.request(path)).complete
        site.client.part_errors[0] = [RuntimeError()]
        assert (await site.request(path)).status == 500
    assert (await site.request(path)).body == DATA


async def test_short_flood_wait_continues_from_the_same_place(site: Site) -> None:
    path = await site.link()
    site.client.part_errors = {
        0: [errors.FloodWaitError(request=None, capture=5)],
        PART_SIZE: [errors.FloodPremiumWaitError(request=None, capture=7)],
        2 * PART_SIZE: [errors.FloodWaitError(request=None, capture=30)],
    }
    answer = await site.request(path)
    assert answer.complete
    assert answer.body == DATA
    assert site.harness.sleep.calls == [5, 7, 30]
    assert site.client.part_offsets() == [0, 0, PART_SIZE, PART_SIZE, 2 * PART_SIZE, 2 * PART_SIZE]
    assert all_closed(site.client)


async def test_long_flood_wait_before_the_body_is_503(site: Site) -> None:
    path = await site.link()
    site.client.part_errors[0] = [errors.FloodWaitError(request=None, capture=77)]
    answer = await site.request(path)
    assert (answer.status, answer.complete) == (503, True)
    assert answer.headers["retry-after"] == "77"
    assert "Flood" not in answer.body.decode()
    site.client.flood["get_messages"] = [88]
    assert (await site.request(path)).headers["retry-after"] == "88"
    assert site.harness.sleep.calls == []
    assert all_closed(site.client)


async def test_long_flood_wait_in_the_body_breaks_it(site: Site) -> None:
    path = await site.link()
    site.client.part_errors[PART_SIZE] = [errors.FloodWaitError(request=None, capture=77)]
    answer = await site.request(path)
    assert (answer.status, answer.complete) == (200, False)
    assert answer.body == DATA[:PART_SIZE]
    assert all_closed(site.client)


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("Cannot send requests while disconnected"),
        errors.TimedOutError(None, "Timeout"),
        ValueError("Request was unsuccessful 6 time(s)"),
        errors.LocationInvalidError(request=None),
        RuntimeError(FILE_NAME),
    ],
)
async def test_failure_in_the_body_never_looks_like_success(site: Site, error: Exception) -> None:
    path = await site.link()
    site.client.part_errors[2 * PART_SIZE] = [error]
    answer = await site.request(path)
    assert (answer.status, answer.complete) == (200, False)
    assert answer.body == DATA[: 2 * PART_SIZE]
    assert all_closed(site.client)


@pytest.mark.parametrize("length", [1, PART_SIZE, PART_SIZE + 5, 2 * PART_SIZE, SIZE - 1])
async def test_file_shorter_than_declared_never_looks_complete(length: int) -> None:
    site = make_site(data=DATA[:length])
    answer = await site.request(await site.link())
    assert not answer.complete or answer.status == 503


@pytest.mark.parametrize(
    ("op", "error", "status"),
    [
        ("GetFileRequest", ConnectionError(), 503),
        ("GetFileRequest", errors.TimedOutError(None, "Timeout"), 503),
        ("GetFileRequest", ValueError("Request was unsuccessful 6 time(s)"), 503),
        ("GetFileRequest", RuntimeError(FILE_NAME), 500),
        ("get_messages", ConnectionError(), 503),
        ("get_messages", errors.ChannelPrivateError(request=None), 404),
        ("get_messages", errors.ChatForbiddenError(request=None), 404),
        ("get_messages", RuntimeError(FILE_NAME), 500),
    ],
)
async def test_failure_before_the_body_is_an_http_error(site: Site, op: str, error: Exception, status: int) -> None:
    path = await site.link()
    site.client.op_errors[op] = error
    answer = await site.request(path)
    assert (answer.status, answer.complete) == (status, True)
    assert type(error).__name__ not in answer.body.decode()
    assert FILE_NAME not in answer.body.decode()
    assert "content-disposition" not in answer.headers


async def test_part_has_its_own_timeout() -> None:
    site = make_site(request_timeout=0.02)
    path = await site.link()
    site.client.hang.add("GetFileRequest")
    assert (await site.request(path)).status == 503
    site.client.hang.clear()

    async def hang_next(answer: Answer) -> None:
        site.client.hang.add("GetFileRequest")

    answer = await site.request(path, on_body=hang_next)
    assert (answer.status, answer.complete) == (200, False)
    assert answer.body == DATA[:PART_SIZE]
    assert all_closed(site.client)


def replace_file(site: Site, media: Any) -> None:
    site.client.chats[DEV_ID].messages[0].media = media


def other_document() -> Any:
    media = document(size=SIZE)
    media.document.id = 99
    return media


@pytest.mark.parametrize("change", ["deleted", "other_file", "no_file", "not_allowed", "chat_is_gone"])
async def test_link_to_a_file_that_is_gone_is_404(site: Site, change: str) -> None:
    path = await site.link()
    foreign = await site.request("/nothing")
    if change == "deleted":
        site.client.chats[DEV_ID].messages.clear()
    elif change == "other_file":
        replace_file(site, other_document())
    elif change == "no_file":
        replace_file(site, None)
    elif change == "not_allowed":
        site.harness.gateway._allowed = frozenset({ALICE_ID})
    else:
        del site.client.chats[DEV_ID]
    for method in ("GET", "HEAD"):
        assert await site.request(path, method) == foreign
    assert site.client.part_offsets() == []


async def test_expired_file_reference_is_refreshed_in_the_middle(site: Site) -> None:
    path = await site.link()

    async def expire(answer: Answer) -> None:
        if len(answer.body) == PART_SIZE:
            site.client.file_references[FILE_ID] = b"new"
            message = file_message()
            message.media.document.file_reference = b"new"
            site.client.chats[DEV_ID].messages[:] = [message]

    answer = await site.request(path, on_body=expire)
    assert answer.complete
    assert answer.body == DATA
    assert site.client.part_offsets() == [0, PART_SIZE, PART_SIZE, 2 * PART_SIZE]
    assert all_closed(site.client)


async def test_file_reference_that_stays_expired_breaks_the_body(site: Site) -> None:
    path = await site.link()

    async def expire(answer: Answer) -> None:
        site.client.file_references[FILE_ID] = b"new"

    answer = await site.request(path, on_body=expire)
    assert not answer.complete
    assert site.client.part_offsets() == [0, PART_SIZE, PART_SIZE]


async def test_file_replaced_during_the_download_breaks_the_body(site: Site) -> None:
    path = await site.link()

    async def replace(answer: Answer) -> None:
        site.client.file_references[FILE_ID] = b"new"
        replace_file(site, other_document())

    answer = await site.request(path, on_body=replace)
    assert not answer.complete
    assert answer.body == DATA[:PART_SIZE]


@pytest.mark.parametrize("offset", [0, PART_SIZE])
async def test_revoked_session_switches_to_degraded_mode(offset: int) -> None:
    alerts: list[str] = []

    async def on_invalid(reason: str) -> None:
        alerts.append(reason)

    site = make_site(on_session_invalid=on_invalid)
    path = await site.link()
    site.client.part_errors[offset] = [errors.SessionRevokedError(request=None)]
    answer = await site.request(path)
    assert (answer.status, answer.complete) == ((503, True) if offset == 0 else (200, False))
    assert alerts == ["SessionRevokedError"]
    assert site.harness.gateway.session_error == "SessionRevokedError"
    assert (await site.request(path)).status == 503
    assert alerts == ["SessionRevokedError"]


async def test_disconnected_client_stops_reading_at_once(site: Site, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    path = await site.link()
    gone = asyncio.Event()

    async def leave(answer: Answer) -> None:
        gone.set()
        await asyncio.Event().wait()

    answer = await asyncio.wait_for(site.request(path, gone=gone, on_body=leave), 1)
    assert not answer.complete
    assert site.client.part_offsets() == [0]
    assert all_closed(site.client)
    assert "error=ClientDisconnected" in caplog.text


async def test_client_that_left_with_the_last_byte_is_not_an_error(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    path = await site.link()
    gone = asyncio.Event()
    close = site.client.iter_download

    def slow_close(*args: Any, **kwargs: Any) -> Any:
        download = close(*args, **kwargs)
        original = download.close

        async def slowly() -> None:
            gone.set()
            await asyncio.sleep(0.01)
            await original()

        download.close = slowly
        return download

    site.client.iter_download = slow_close
    await site.request(path, gone=gone)
    await asyncio.sleep(0.02)
    assert all_closed(site.client)
    assert f"sent={SIZE}" in caplog.text
    assert "error=" not in caplog.text


async def test_stalled_client_loses_its_place(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(downloads, "SEND_TIMEOUT", 0.01)
    path = await site.link()

    async def stall(answer: Answer) -> None:
        await asyncio.Event().wait()

    answer = await asyncio.wait_for(site.request(path, on_body=stall), 1)
    assert not answer.complete
    assert site.client.part_offsets() == [0]
    assert all_closed(site.client)


async def test_tools_work_while_downloads_are_running(site: Site) -> None:
    path = await site.link()
    gone = asyncio.Event()
    running = await start_downloads(site, path, [gone] * MAX_DOWNLOADS)
    data = await asyncio.wait_for(site.harness.call("get_messages", chat_id=DEV_ID), 1)
    assert data["count"] == 1
    gone.set()
    await asyncio.gather(*running)


async def test_host_and_origin_follow_the_mcp_rules(site: Site) -> None:
    path = await site.link()
    assert (await site.request(path, host="evil.example.org")).status == 421
    assert (await site.request(path, origin="https://evil.example.org")).status == 403
    assert site.client.calls == []
    assert (await site.request(path, host="127.0.0.1:8000")).status == 200
    assert (await site.request("/files/x", host="evil.example.org")).status == 404


async def test_rate_limit_counts_only_live_links() -> None:
    site = make_site(RATE_LIMIT_PER_MIN=2)
    path = await site.link()
    for _ in range(5):
        assert (await site.request("/files/x")).status == 404
    assert [(await site.request(path, "HEAD")).status for _ in range(3)] == [200, 200, 429]


async def test_download_is_one_log_line_without_token_or_name(site: Site, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    path = await site.link()
    site.client.part_errors[2 * PART_SIZE] = [RuntimeError(f"{FILE_NAME} {path}")]
    caplog.clear()
    assert not (await site.request(path, range=f"bytes={PART_SIZE}-")).complete
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert lines[0].startswith(
        f"file chat_id={DEV_ID} message_id=7 method=GET status=206 offset={PART_SIZE} sent={PART_SIZE} "
        "error=RuntimeError duration_ms="
    )
    await site.request(path)
    await site.request(path, "HEAD")
    await site.request(path, host="evil.example.org")
    assert len([r for r in caplog.records if r.name == "tg_mcp.downloads"]) == 3
    assert path.removeprefix("/files/") not in caplog.text
    assert "секретное" not in caplog.text


async def test_link_token_and_name_are_not_logged_by_the_tool(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    path = await make_site().link()
    assert "tool=get_file_link" in caplog.text
    assert path.removeprefix("/files/") not in caplog.text
    assert "секретное" not in caplog.text


class Borrowed:
    def __init__(self) -> None:
        self.dcs: list[int] = []
        self.returned = 0
        self.offsets: list[int] = []
        self.errors: dict[int, Exception] = {}
        self.borrow_error: Exception | None = None

    async def borrow(self, dc_id: int) -> Any:
        if self.borrow_error is not None:
            error, self.borrow_error = self.borrow_error, None
            raise error
        self.dcs.append(dc_id)
        return SimpleNamespace(dc_id=dc_id)

    async def give_back(self, sender: Any) -> None:
        self.returned += 1

    async def call(self, sender: Any, request: Any) -> Any:
        assert isinstance(request, functions.upload.GetFileRequest)
        self.offsets.append(request.offset)
        if request.offset in self.errors:
            raise self.errors.pop(request.offset)
        part = DATA[request.offset : request.offset + request.limit]
        return types.upload.File(types.storage.FileUnknown(), 0, part)


def telethon_gateway(borrowed: Borrowed, sleep: Any) -> TelegramGateway:
    client = TelegramClient(StringSession(), 1, "0" * 32)
    client._borrow_exported_sender = borrowed.borrow
    client._return_exported_sender = borrowed.give_back
    client._call = borrowed.call
    client.is_connected = lambda: True
    return TelegramGateway(client, allowed_chats=None, flood_wait_max=30, sleep=sleep)


async def read_stream(gateway: TelegramGateway, offset: int, length: int, file: MediaFile | None = None) -> bytes:
    file = file or media_file(file_message())
    assert file is not None

    async def reload() -> MediaFile:
        return file

    return b"".join([part async for part in gateway.stream(file, offset, length, reload)])


@pytest.mark.parametrize(
    ("offset", "length"), [(0, SIZE), (0, 1), (PART_SIZE - 1, 2), (PART_SIZE, PART_SIZE), (SIZE - 1, 1)]
)
async def test_telethon_iterator_gives_the_right_bytes_and_returns_the_sender(offset: int, length: int) -> None:
    borrowed = Borrowed()
    gateway = telethon_gateway(borrowed, asyncio.sleep)
    assert await read_stream(gateway, offset, length) == DATA[offset : offset + length]
    assert all(o % PART_SIZE == 0 for o in borrowed.offsets)
    assert borrowed.dcs == [2]
    assert borrowed.returned == 1


async def test_telethon_iterator_is_reopened_after_flood_wait_and_expired_reference() -> None:
    borrowed = Borrowed()
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    borrowed.borrow_error = errors.FloodWaitError(request=None, capture=3)
    borrowed.errors = {
        PART_SIZE: errors.FloodWaitError(request=None, capture=4),
        2 * PART_SIZE: errors.FileReferenceExpiredError(request=None),
    }
    assert await read_stream(telethon_gateway(borrowed, sleep), 0, SIZE) == DATA
    assert waits == [3, 4]
    assert borrowed.offsets == [0, PART_SIZE, PART_SIZE, 2 * PART_SIZE, 2 * PART_SIZE]
    assert borrowed.returned == len(borrowed.dcs) == 3


async def test_telethon_iterator_that_ends_early_is_an_error() -> None:
    borrowed = Borrowed()
    with pytest.raises(DownloadIncomplete):
        await read_stream(telethon_gateway(borrowed, asyncio.sleep), 0, SIZE + 1)
    assert borrowed.returned == len(borrowed.dcs) == 1


@asynccontextmanager
async def served(app: Application) -> AsyncIterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        config = uvicorn.Config(app, access_log=False, log_config=None, lifespan="off", timeout_graceful_shutdown=1)
        server = uvicorn.Server(config)
        task = asyncio.create_task(server._serve(sockets=[listener]))
        while not server.started:
            await asyncio.sleep(0.005)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def read_until_error(http: httpx2.AsyncClient, path: str, start: int) -> tuple[bytes, bool]:
    received = b""
    try:
        async with http.stream("GET", path, headers={"Range": f"bytes={start}-"}) as response:
            assert response.status_code == 206
            async for chunk in response.aiter_raw():
                received += chunk
    except httpx2.RemoteProtocolError:
        return received, True
    return received, False


async def test_uvicorn_shows_a_broken_body_as_an_error_and_the_rest_can_be_resumed(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    path = await site.link()
    site.client.part_errors[PART_SIZE] = [RuntimeError(f"{FILE_NAME} {path}")]
    async with served(site.app) as base, httpx2.AsyncClient(base_url=base, trust_env=False) as http:
        head, broken = await read_until_error(http, path, 0)
        assert broken
        assert head == DATA[:PART_SIZE]
        tail, broken = await read_until_error(http, path, len(head))
        assert not broken
        assert head + tail == DATA
        assert (await http.head(path)).headers["content-length"] == str(SIZE)
        assert (await http.get("/files/x")).status_code == 404
    server_log = "\n".join(
        logging.Formatter().format(r) for r in caplog.records if r.name.startswith(("uvicorn", "tg_mcp", "starlette"))
    )
    assert "error=RuntimeError" in server_log
    assert path.removeprefix("/files/") not in server_log
    assert "секретное" not in server_log


async def test_uvicorn_client_that_leaves_stops_the_download(site: Site) -> None:
    path = await site.link()
    site.client.hang.add("GetFileRequest")
    async with served(site.app) as base:
        host, port = base.removeprefix("http://").split(":")
        _, writer = await asyncio.open_connection(host, int(port))
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        async with asyncio.timeout(1):
            while not site.client.pending:
                await asyncio.sleep(0.005)
            writer.close()
            while not all_closed(site.client):
                await asyncio.sleep(0.005)


class VirtualFile:
    def __getitem__(self, wanted: slice) -> bytes:
        return bytes(min(wanted.stop, 200 * PART_SIZE) - wanted.start)


async def test_uvicorn_client_that_leaves_while_reading_slowly_costs_no_extra_part(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    site = make_site(document(size=200 * PART_SIZE))
    site.client.file_data[FILE_ID] = VirtualFile()
    path = await site.link()
    async with served(site.app) as base:
        host, port = base.removeprefix("http://").split(":")
        _, writer = await asyncio.open_connection(host, int(port), limit=1024)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        requested = -1
        async with asyncio.timeout(3):
            while requested != len(site.client.part_offsets()) or requested == 0:
                requested = len(site.client.part_offsets())
                await asyncio.sleep(0.05)
            writer.close()
            while not all_closed(site.client):
                await asyncio.sleep(0.005)
    assert 0 < requested < 200
    assert len(site.client.part_offsets()) == requested
    assert "error=ClientDisconnected" in caplog.text
