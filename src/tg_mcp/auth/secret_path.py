from __future__ import annotations

import hmac

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send


async def send_not_found(send: Send) -> None:
    await send({"type": "http.response.start", "status": 404, "headers": [(b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


def _equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class SecretPathGuard:
    def __init__(
        self,
        app: ASGIApp,
        *,
        secret: str,
        api_key: str | None,
        public_prefix: str,
        internal_path: str,
    ) -> None:
        self._app = app
        self._secret = secret
        self._api_key = api_key
        self._prefix = public_prefix
        self._internal_path = internal_path

    def _authorized(self, scope: Scope) -> bool:
        path: str = scope.get("path", "")
        if not path.startswith(self._prefix):
            return False
        if not _equal(path[len(self._prefix) :], self._secret):
            return False
        if self._api_key is None:
            return True
        header = Headers(scope=scope).get("authorization", "")
        scheme, _, token = header.partition(" ")
        return scheme.lower() == "bearer" and _equal(token.strip(), self._api_key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        if not self._authorized(scope):
            await send_not_found(send)
            return
        inner = dict(scope)
        inner["path"] = self._internal_path
        inner["raw_path"] = self._internal_path.encode()
        await self._app(inner, receive, send)
