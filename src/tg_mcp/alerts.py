from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable

from tg_mcp.config import Settings

logger = logging.getLogger("tg_mcp.alerts")

Post = Callable[[str, bytes], Awaitable[None]]


def _urllib_post(timeout: float) -> Post:
    def send(url: str, body: bytes) -> None:
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()

    async def post(url: str, body: bytes) -> None:
        await asyncio.to_thread(send, url, body)

    return post


class Alerter:
    def __init__(self, token: str, chat_id: int, *, post: Post | None = None, timeout: float = 10.0) -> None:
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._timeout = timeout
        self._post = post or _urllib_post(timeout)

    async def session_invalid(self, reason: str) -> None:
        try:
            text = (
                f"tg-mcp: сессия Telegram недействительна ({reason}). Сервер работает в деградированном режиме: "
                "запустите login.py, обновите TG_SESSION и перезапустите контейнер."
            )
            body = json.dumps({"chat_id": self._chat_id, "text": text}).encode()
            await asyncio.wait_for(self._post(self._url, body), self._timeout)
        except urllib.error.HTTPError as exc:
            logger.warning("alert failed: %s status=%s", type(exc).__name__, exc.code)
            return
        except Exception as exc:
            logger.warning("alert failed: %s", type(exc).__name__)
            return
        logger.info("alert sent")


def build_alerter(settings: Settings) -> Alerter | None:
    if settings.alert_bot_token is None or settings.alert_chat_id is None:
        return None
    return Alerter(settings.alert_bot_token, settings.alert_chat_id)
