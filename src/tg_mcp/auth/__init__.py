from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp

    from tg_mcp.config import Settings


class AuthMode(StrEnum):
    SECRET_PATH = "secret_path"
    OAUTH = "oauth"


PUBLIC_MCP_PREFIX = "/mcp/"
INTERNAL_MCP_PATH = "/mcp"


def build_guard(settings: Settings, app: ASGIApp) -> ASGIApp:
    if settings.auth_mode is AuthMode.OAUTH:
        from tg_mcp.auth.oauth import build_oauth_guard

        return build_oauth_guard(settings, app)

    from tg_mcp.auth.secret_path import SecretPathGuard

    return SecretPathGuard(
        app,
        secret=settings.secret_path,
        api_key=settings.api_key,
        public_prefix=PUBLIC_MCP_PREFIX,
        internal_path=INTERNAL_MCP_PATH,
    )
