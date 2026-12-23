from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Coroutine
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send
from telethon import errors

from tg_mcp.auth.secret_path import send_not_found
from tg_mcp.files import (
    FILES_PREFIX,
    FileLink,
    FileLinks,
    MediaFile,
    content_disposition,
    media_file,
    requested_range,
)
from tg_mcp.limits import RateLimitMiddleware, TokenBucket, to_json
from tg_mcp.telegram import (
    ChatNotAllowed,
    ChatNotFound,
    GatewayError,
    MessageNotFound,
    RateLimited,
    TelegramGateway,
    describe_rpc_error,
)
from tg_mcp.tool_runtime import log_fields

logger = logging.getLogger("tg_mcp.downloads")

MAX_DOWNLOADS = 2
RETRY_AFTER = 30
SEND_TIMEOUT = 120.0

RawHeaders = list[tuple[bytes, bytes]]


class FileGone(Exception):
    pass


class TooManyDownloads(Exception):
    pass


class ClientStalled(Exception):
    pass


GONE = (FileGone, ChatNotAllowed, ChatNotFound, MessageNotFound, errors.BadRequestError, errors.ForbiddenError)
UNAVAILABLE = (TooManyDownloads, GatewayError, errors.RPCError, TimeoutError)


@dataclass
class Transfer:
    method: str
    status: int | None = None
    offset: int = 0
    length: int = 0
    sent: int = 0
    error: str | None = None


def _describe(exc: Exception) -> str:
    return f"rpc:{describe_rpc_error(exc)}" if isinstance(exc, errors.RPCError) else type(exc).__name__


def _file_headers(file: MediaFile) -> RawHeaders:
    return [
        (b"content-type", file.mime_type.encode()),
        (b"content-disposition", content_disposition(file.name).encode()),
        (b"accept-ranges", b"bytes"),
        (b"etag", _etag(file).encode()),
        (b"x-content-type-options", b"nosniff"),
        (b"cache-control", b"private, no-store"),
        (b"referrer-policy", b"no-referrer"),
        (b"content-security-policy", b"sandbox"),
    ]


def _etag(file: MediaFile) -> str:
    return f'"{file.file_id}"'


def _wanted_range(headers: Headers, file: MediaFile) -> range | None:
    ranges = headers.getlist("range")
    if len(ranges) != 1 or headers.get("if-range", _etag(file)) != _etag(file):
        return None
    return requested_range(ranges[0], file.size)


class FileDownloads:
    def __init__(
        self,
        app: ASGIApp,
        links: FileLinks,
        gateway: TelegramGateway,
        *,
        security: TransportSecuritySettings,
        bucket: TokenBucket | None,
        lookup_timeout: float,
    ) -> None:
        self._app = app
        self._links = links
        self._gateway = gateway
        self._security = TransportSecurityMiddleware(security)
        self._bucket = bucket
        self._lookup_timeout = lookup_timeout
        self._running = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith(FILES_PREFIX):
            await self._app(scope, receive, send)
            return
        link = self._links.find(path[len(FILES_PREFIX) :]) if scope["method"] in ("GET", "HEAD") else None
        if link is None:
            await send_not_found(send)
            return
        rejection = await self._security.validate_request(Request(scope))
        if rejection is not None:
            await rejection(scope, receive, send)
            return
        await RateLimitMiddleware(functools.partial(self._serve, link), self._bucket)(scope, receive, send)

    async def _serve(self, link: FileLink, scope: Scope, receive: Receive, send: Send) -> None:
        started = time.perf_counter()
        transfer = Transfer(scope["method"])
        try:
            await self._until_disconnect(self._answer(link, Headers(scope=scope), send, transfer), receive, transfer)
        finally:
            fields = {
                "chat_id": link.chat_id,
                "message_id": link.message_id,
                "method": transfer.method,
                "status": transfer.status,
                "offset": transfer.offset,
                "sent": transfer.sent,
                "error": transfer.error,
            }
            level = logging.INFO if transfer.error is None else logging.WARNING
            logger.log(level, "file %s duration_ms=%d", log_fields(fields), (time.perf_counter() - started) * 1000)

    @staticmethod
    async def _until_disconnect(answer: Coroutine[Any, Any, None], receive: Receive, transfer: Transfer) -> None:
        work = asyncio.ensure_future(answer)

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            work.cancel()

        watcher = asyncio.ensure_future(watch())
        try:
            await asyncio.wait({work})
        finally:
            work.cancel()
            watcher.cancel()
            await asyncio.gather(work, watcher, return_exceptions=True)
            if work.cancelled() and (transfer.status is None or transfer.sent < transfer.length):
                transfer.error = "ClientDisconnected"

    async def _answer(self, link: FileLink, headers: Headers, send: Send, transfer: Transfer) -> None:
        try:
            if transfer.method == "HEAD":
                await self._send_file(link, headers, send, transfer)
            else:
                await self._download(link, headers, send, transfer)
        except Exception as exc:
            transfer.error = _describe(exc)
            if transfer.status is None:
                await self._refuse(exc, send, transfer)

    async def _load(self, link: FileLink) -> MediaFile:
        async with self._gateway.tool_call(self._lookup_timeout):
            entity = await self._gateway.resolve(link.chat_id)
            file = media_file(await self._gateway.message(entity, link.message_id))
        if file is None or not file.same_as(link.file):
            raise FileGone()
        return file

    async def _download(self, link: FileLink, headers: Headers, send: Send, transfer: Transfer) -> None:
        if self._running >= MAX_DOWNLOADS:
            raise TooManyDownloads()
        self._running += 1
        try:
            with self._links.downloading(link):
                await self._send_file(link, headers, send, transfer)
        finally:
            self._running -= 1

    async def _send_file(self, link: FileLink, headers: Headers, send: Send, transfer: Transfer) -> None:
        file = await self._load(link)
        wanted = None if transfer.method == "HEAD" else _wanted_range(headers, file)
        status, reply = 200, _file_headers(file)
        if wanted is None:
            wanted = range(file.size)
        elif wanted:
            status = 206
            reply.append((b"content-range", f"bytes {wanted.start}-{wanted.stop - 1}/{file.size}".encode()))
        else:
            status = 416
            reply.append((b"content-range", f"bytes */{file.size}".encode()))
        reply.append((b"content-length", str(len(wanted)).encode()))
        start = {"type": "http.response.start", "status": status, "headers": reply}
        if transfer.method == "HEAD" or not wanted:
            transfer.status = status
            await send(start)
            await send({"type": "http.response.body", "body": b""})
            return
        transfer.offset, transfer.length = wanted.start, len(wanted)
        parts = self._gateway.stream(file, wanted.start, len(wanted), functools.partial(self._load, link))
        async with aclosing(parts):
            async for part in parts:
                if transfer.status is None:
                    transfer.status = status
                    await send(start)
                await self._send_part(part, send)
                transfer.sent += len(part)
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    async def _send_part(part: bytes, send: Send) -> None:
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await send({"type": "http.response.body", "body": part, "more_body": True})
        except TimeoutError:
            raise ClientStalled() from None

    @staticmethod
    async def _refuse(exc: Exception, send: Send, transfer: Transfer) -> None:
        if isinstance(exc, GONE):
            transfer.status = 404
            await send_not_found(send)
            return
        transfer.status = 503 if isinstance(exc, UNAVAILABLE) else 500
        body = to_json({"error": "unavailable" if transfer.status == 503 else "internal"}).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
        ]
        if transfer.status == 503:
            seconds = exc.seconds if isinstance(exc, RateLimited) and exc.seconds is not None else RETRY_AFTER
            headers.append((b"retry-after", str(seconds).encode()))
        await send({"type": "http.response.start", "status": transfer.status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
