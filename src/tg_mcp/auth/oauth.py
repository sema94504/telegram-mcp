"""OAuth 2.1 для claude.ai custom connector (v2, не реализовано).

План подключения (mcp 2.3):
- MCPServer(auth=AuthSettings(issuer_url=..., resource_server_url=https://DOMAIN/mcp,
  client_registration_options=ClientRegistrationOptions(enabled=True)),
  auth_server_provider=<OAuthAuthorizationServerProvider>): register_client даёт DCR,
  authorize/exchange_authorization_code проверяют PKCE S256 (SDK требует code_challenge).
- Провайдер хранит клиентов и токены (sqlite в volume), подтверждение входа -
  одноразовая страница с паролем владельца.
- streamable_http_app() добавит маршруты в корне; гард пропускает только их:
  OAUTH_ROUTES и /.well-known/oauth-protected-resource/mcp, всё прочее - 404.
- Эндпоинт MCP становится /mcp (без секрета), Bearer проверяет RequireAuthMiddleware SDK.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp

    from tg_mcp.config import Settings

OAUTH_ROUTES = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
    "/authorize",
    "/token",
    "/register",
    "/revoke",
)


def build_oauth_guard(settings: Settings, app: ASGIApp) -> ASGIApp:
    raise NotImplementedError("AUTH_MODE=oauth запланирован на v2; в v1 используйте AUTH_MODE=secret_path")
