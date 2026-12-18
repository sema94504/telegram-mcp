from __future__ import annotations

import logging
import sys

import uvicorn

from tg_mcp.app import build_app
from tg_mcp.config import ConfigError, load_settings
from tg_mcp.logging_setup import setup_logging
from tg_mcp.telegram import StartupError, TelegramGateway, create_client


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level, settings.secrets())
    log = logging.getLogger("tg_mcp")
    try:
        client = create_client(settings)
        gateway = TelegramGateway(client, allowed_chats=settings.allowed_chats, flood_wait_max=settings.flood_wait_max)
        app = build_app(settings, gateway)
    except (StartupError, NotImplementedError) as exc:
        log.error("%s", exc)
        return 2
    if settings.allowed_chats is not None:
        log.info("ALLOWED_CHATS: %d chats", len(settings.allowed_chats))
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        access_log=False,
        log_config=None,
        lifespan="on",
        server_header=False,
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
