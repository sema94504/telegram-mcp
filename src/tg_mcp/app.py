from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from tg_mcp import __version__
from tg_mcp.auth import INTERNAL_MCP_PATH, build_guard
from tg_mcp.config import Settings
from tg_mcp.downloads import FileDownloads
from tg_mcp.files import FileLinks
from tg_mcp.limits import RateLimitMiddleware, TokenBucket
from tg_mcp.telegram import TelegramGateway
from tg_mcp.tools import INSTRUCTIONS, register_tools

logger = logging.getLogger("tg_mcp.app")

Lifespan = Callable[[], AbstractAsyncContextManager[None]]


class Application:
    def __init__(self, http_app: ASGIApp, lifespan: Lifespan, mcp: MCPServer) -> None:
        self._http_app = http_app
        self._lifespan = lifespan
        self.mcp = mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._serve_lifespan(receive, send)
            return
        await self._http_app(scope, receive, send)

    async def _serve_lifespan(self, receive: Receive, send: Send) -> None:
        await receive()
        context = self._lifespan()
        try:
            await context.__aenter__()
        except Exception as exc:
            logger.error("startup failed: %s", exc)
            await send({"type": "lifespan.startup.failed", "message": str(exc)})
            return
        await send({"type": "lifespan.startup.complete"})
        await receive()
        try:
            await context.__aexit__(None, None, None)
        except Exception as exc:
            logger.error("shutdown failed: %s", type(exc).__name__)
            await send({"type": "lifespan.shutdown.failed", "message": type(exc).__name__})
            return
        await send({"type": "lifespan.shutdown.complete"})


def build_mcp(settings: Settings, gateway: TelegramGateway, links: FileLinks) -> MCPServer:
    mcp = MCPServer(name="telegram", instructions=INSTRUCTIONS, version=__version__)
    register_tools(mcp, gateway, settings, links)
    return mcp


def build_app(settings: Settings, gateway: TelegramGateway, links: FileLinks | None = None) -> Application:
    links = FileLinks() if links is None else links
    mcp = build_mcp(settings, gateway, links)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=list(settings.allowed_origins),
    )
    sdk_app = mcp.streamable_http_app(
        streamable_http_path=INTERNAL_MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host=settings.host,
    )
    bucket = TokenBucket(settings.rate_limit_per_min) if settings.rate_limit_per_min > 0 else None
    guard = build_guard(settings, RateLimitMiddleware(sdk_app, bucket))
    http_app = FileDownloads(
        guard, links, gateway, security=security, bucket=bucket, lookup_timeout=settings.tool_timeout
    )

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        await gateway.start()
        try:
            async with mcp.session_manager.run():
                logger.info("mcp endpoint ready: %s/<secret>", INTERNAL_MCP_PATH)
                yield
        finally:
            await gateway.stop()

    return Application(http_app, lifespan, mcp)
