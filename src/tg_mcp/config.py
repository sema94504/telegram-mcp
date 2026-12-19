from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from tg_mcp.auth import AuthMode

MIN_SECRET_LENGTH = 32
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]+$")
BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{30,}$", re.ASCII)
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOCAL_HOSTS = ("127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*")
MEDIA_MAX_BYTES = 20 * 1024 * 1024
MEDIA_MAX_BYTES_CAP = 200 * 1024 * 1024
MEDIA_IMAGE_MAX_BYTES = 100_000


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str = field(repr=False)
    session: str = field(repr=False)
    secret_path: str = field(repr=False)
    allowed_chats: frozenset[int] | None = None
    log_level: str = "INFO"
    domain: str | None = None
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS
    api_key: str | None = field(default=None, repr=False)
    rate_limit_per_min: int = 60
    max_text_chars: int = 10_000
    max_response_chars: int = 100_000
    flood_wait_max: int = 30
    tool_timeout: float = 200
    media_max_bytes: int = MEDIA_MAX_BYTES
    media_image_max_bytes: int = MEDIA_IMAGE_MAX_BYTES
    auth_mode: AuthMode = AuthMode.SECRET_PATH
    host: str = "0.0.0.0"
    port: int = 8000
    alert_bot_token: str | None = field(default=None, repr=False)
    alert_chat_id: int | None = None

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        origins = ["https://claude.ai", "https://claude.com", "http://localhost:*", "http://127.0.0.1:*"]
        origins += [f"https://{h}" for h in self.allowed_hosts if "*" not in h and h not in LOCAL_HOSTS]
        return tuple(dict.fromkeys(origins))

    def secrets(self) -> tuple[str, ...]:
        values = (self.session, self.secret_path, self.api_key, self.api_hash, self.alert_bot_token)
        return tuple(s for s in values if s)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"не задана переменная окружения {name}")
    return value


def _int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} должно быть целым числом") from None
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f"от {minimum}" + (f" до {maximum}" if maximum is not None else "")
        raise ConfigError(f"{name} должно быть {bounds}")
    return value


def _split(raw: str) -> list[str]:
    return [part for part in re.split(r"[\s,;]+", raw.strip()) if part]


def parse_allowed_chats(raw: str) -> frozenset[int] | None:
    if not raw.strip():
        return None
    message = "ALLOWED_CHATS: ожидается список числовых id через запятую (каналы и супергруппы с префиксом -100)"
    parts = _split(raw)
    if not parts:
        raise ConfigError(message)
    try:
        return frozenset(int(p) for p in parts)
    except ValueError:
        raise ConfigError(message) from None


def _alert_bot(env: Mapping[str, str]) -> tuple[str | None, int | None]:
    token = env.get("ALERT_BOT_TOKEN", "").strip()
    raw_chat_id = env.get("ALERT_CHAT_ID", "").strip()
    if not token and not raw_chat_id:
        return None, None
    if not token or not raw_chat_id:
        raise ConfigError("ALERT_BOT_TOKEN и ALERT_CHAT_ID задаются вместе")
    if not BOT_TOKEN_RE.match(token):
        raise ConfigError("ALERT_BOT_TOKEN: ожидается токен бота от @BotFather")
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        raise ConfigError("ALERT_CHAT_ID должно быть целым числом") from None
    return token, chat_id


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    try:
        api_id = int(_required(env, "TG_API_ID"))
    except ValueError:
        raise ConfigError("TG_API_ID должно быть числом (см. my.telegram.org)") from None
    api_hash = _required(env, "TG_API_HASH")
    session = _required(env, "TG_SESSION")

    secret_path = _required(env, "MCP_SECRET_PATH")
    if len(secret_path) < MIN_SECRET_LENGTH:
        raise ConfigError(f"MCP_SECRET_PATH должен быть не короче {MIN_SECRET_LENGTH} символов")
    if not SECRET_RE.match(secret_path):
        raise ConfigError("MCP_SECRET_PATH может содержать только латиницу, цифры, '-' и '_'")

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if log_level not in LOG_LEVELS:
        raise ConfigError(f"LOG_LEVEL должен быть одним из: {', '.join(LOG_LEVELS)}")

    domain = env.get("DOMAIN", "").strip().lower() or None
    hosts = _split(env.get("MCP_ALLOWED_HOSTS", "").lower())
    if not hosts:
        hosts = ([domain] if domain else []) + list(LOCAL_HOSTS)

    api_key = env.get("MCP_API_KEY", "").strip() or None
    if api_key is not None and len(api_key) < MIN_SECRET_LENGTH:
        raise ConfigError(f"MCP_API_KEY должен быть не короче {MIN_SECRET_LENGTH} символов")

    raw_mode = env.get("AUTH_MODE", AuthMode.SECRET_PATH.value).strip().lower() or AuthMode.SECRET_PATH.value
    try:
        auth_mode = AuthMode(raw_mode)
    except ValueError:
        raise ConfigError(f"AUTH_MODE должен быть одним из: {', '.join(m.value for m in AuthMode)}") from None

    max_response_chars = _int(env, "MAX_RESPONSE_CHARS", 100_000, 5_000, 1_000_000)
    max_text_chars = _int(env, "MAX_TEXT_CHARS", 10_000, 100)
    if max_text_chars > max_response_chars // 4:
        raise ConfigError("MAX_TEXT_CHARS должен быть не больше четверти MAX_RESPONSE_CHARS")

    alert_bot_token, alert_chat_id = _alert_bot(env)

    return Settings(
        api_id=api_id,
        api_hash=api_hash,
        session=session,
        secret_path=secret_path,
        allowed_chats=parse_allowed_chats(env.get("ALLOWED_CHATS", "")),
        log_level=log_level,
        domain=domain,
        allowed_hosts=tuple(dict.fromkeys(hosts)),
        api_key=api_key,
        rate_limit_per_min=_int(env, "RATE_LIMIT_PER_MIN", 60, 0),
        max_text_chars=max_text_chars,
        max_response_chars=max_response_chars,
        flood_wait_max=_int(env, "FLOOD_WAIT_MAX", 30, 0, 200),
        tool_timeout=_int(env, "TOOL_TIMEOUT", 200, 1, 3600),
        media_max_bytes=_int(env, "MEDIA_MAX_BYTES", MEDIA_MAX_BYTES, 1, MEDIA_MAX_BYTES_CAP),
        media_image_max_bytes=_int(env, "MEDIA_IMAGE_MAX_BYTES", MEDIA_IMAGE_MAX_BYTES, 1),
        auth_mode=auth_mode,
        port=_int(env, "PORT", 8000, 1, 65535),
        alert_bot_token=alert_bot_token,
        alert_chat_id=alert_chat_id,
    )
