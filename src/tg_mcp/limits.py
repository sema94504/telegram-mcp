from __future__ import annotations

import base64
import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

MAX_LIMIT = 200
MAX_PARTICIPANTS = 200
MAX_QUERY_CHARS = 256
MAX_UNREAD_CHATS = 50
ENVELOPE_RESERVE = 1500
MAX_CURSOR_CHARS = 64
MAX_MESSAGE_CHARS = 4096
MAX_DELETE_IDS = 100

logger = logging.getLogger("tg_mcp.limits")


def clamp(value: int, low: int = 1, high: int = MAX_LIMIT) -> int:
    return max(low, min(high, value))


def to_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def encode_cursor(peer_id: int) -> str:
    return base64.urlsafe_b64encode(to_json({"after": peer_id}).encode()).decode().rstrip("=")


def decode_cursor(value: str) -> int:
    if len(value) > MAX_CURSOR_CHARS:
        raise ValueError("cursor")
    data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    after = data.get("after") if isinstance(data, dict) else None
    if not isinstance(after, int) or isinstance(after, bool):
        raise ValueError("cursor")
    return after


class Budget:
    def __init__(self, max_chars: int, reserve: int = ENVELOPE_RESERVE) -> None:
        self.remaining = max_chars - reserve
        self.exhausted = False

    def take(self, item: Any) -> bool:
        if self.exhausted:
            return False
        size = len(to_json(item)) + 1
        if size > self.remaining:
            self.exhausted = True
            return False
        self.remaining -= size
        return True

    def fit(self, items: list[Any]) -> list[Any]:
        kept = []
        for item in items:
            if not self.take(item):
                break
            kept.append(item)
        return kept


class TokenBucket:
    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._capacity = float(per_minute)
        self._rate = per_minute / 60.0
        self._tokens = self._capacity
        self._clock = clock
        self._updated = clock()

    def acquire(self) -> float:
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / self._rate


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp, bucket: TokenBucket | None) -> None:
        self._app = app
        self._bucket = bucket

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self._bucket is not None:
            wait = self._bucket.acquire()
            if wait > 0:
                retry_after = str(max(1, math.ceil(wait)))
                logger.warning("rate limit exceeded, retry_after=%ss", retry_after)
                body = to_json({"error": "rate_limited", "retry_after": int(retry_after)}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"retry-after", retry_after.encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)
