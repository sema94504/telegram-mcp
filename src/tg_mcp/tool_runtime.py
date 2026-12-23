import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from telethon import errors

from tg_mcp.limits import to_json
from tg_mcp.telegram import (
    FIRST_DATE,
    LAST_DATE,
    GatewayError,
    RateLimited,
    RequestTimeout,
    TelegramGateway,
    TelegramServerError,
    TelegramUnavailable,
    describe_rpc_error,
)

logger = logging.getLogger("tg_mcp.tools")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

CHAT_ID_HELP = "id чата из list_dialogs: пользователь > 0, группа < 0, канал или супергруппа -100..."
MAX_MESSAGE_ID = 2**31 - 1

Payload = tuple[dict[str, Any], int]

INTERRUPTIONS = (RateLimited, RequestTimeout, TelegramUnavailable, TimeoutError)
CHAT_ERRORS = (errors.RPCError, TelegramServerError)


def parse_since(value: str | None, name: str = "since") -> datetime | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(f"{name}: ожидается дата ISO 8601, например 2026-12-01 или 2026-12-01T10:00:00+03:00") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if not FIRST_DATE <= parsed <= LAST_DATE:
        raise ToolError(
            f"{name}: Telegram принимает даты с {FIRST_DATE:%Y-%m-%dT%H:%M:%S} по {LAST_DATE:%Y-%m-%dT%H:%M:%S} UTC"
        )
    return parsed


def check_message_id(name: str, value: int | None, *, low: int = 1, what: str = "id сообщения") -> None:
    if value is not None and not low <= value <= MAX_MESSAGE_ID:
        raise ToolError(f"{name} должен быть положительным {what}, не больше {MAX_MESSAGE_ID}")


def log_fields(fields: dict[str, Any]) -> str:
    return " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)


def interruption(tool: str, exc: BaseException, timeout: float) -> dict[str, Any]:
    logger.warning("tool=%s interrupted=%s: returning partial result", tool, type(exc).__name__)
    if isinstance(exc, TimeoutError):
        return {"interrupted": f"не хватило времени на вызов (TOOL_TIMEOUT={timeout:g} с)"}
    info: dict[str, Any] = {"interrupted": str(exc)}
    if isinstance(exc, RateLimited) and exc.seconds is not None:
        info["retry_after"] = exc.seconds
    return info


def chat_error(tool: str, chat_id: int, exc: errors.RPCError | TelegramServerError) -> str:
    if isinstance(exc, TelegramServerError):
        logger.warning("tool=%s chat_id=%s error=%s: skipping chat", tool, chat_id, type(exc).__name__)
        return str(exc)
    code = describe_rpc_error(exc)
    logger.warning("tool=%s chat_id=%s error=rpc:%s: skipping chat", tool, chat_id, code)
    return code


async def execute(
    name: str,
    fields: dict[str, Any],
    impl: Callable[[], Awaitable[tuple[Any, int]]],
    gateway: TelegramGateway,
    timeout: float,
) -> Any:
    started = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    try:
        async with gateway.tool_call(timeout):
            result, count = await impl()
    except ToolError:
        logger.warning("tool=%s %s error=invalid_argument duration_ms=%d", name, log_fields(fields), elapsed())
        raise
    except TimeoutError:
        logger.warning("tool=%s %s error=timeout duration_ms=%d", name, log_fields(fields), elapsed())
        raise ToolError(
            f"Вызов не уложился в TOOL_TIMEOUT={timeout:g} с: Telegram отвечает медленно, повторите позже"
        ) from None
    except GatewayError as exc:
        logger.warning("tool=%s %s error=%s duration_ms=%d", name, log_fields(fields), type(exc).__name__, elapsed())
        raise ToolError(str(exc)) from None
    except errors.RPCError as exc:
        code = describe_rpc_error(exc)
        logger.warning("tool=%s %s error=rpc:%s duration_ms=%d", name, log_fields(fields), code, elapsed())
        raise ToolError(f"Telegram вернул ошибку {code}") from None
    except Exception as exc:
        logger.error("tool=%s %s error=%s duration_ms=%d", name, log_fields(fields), type(exc).__name__, elapsed())
        raise ToolError("Внутренняя ошибка сервера при обращении к Telegram") from None
    logger.info("tool=%s %s results=%d duration_ms=%d", name, log_fields(fields), count, elapsed())
    return result


async def invoke(
    name: str,
    fields: dict[str, Any],
    impl: Callable[[], Awaitable[Payload]],
    gateway: TelegramGateway,
    timeout: float,
) -> str:
    return to_json(await execute(name, fields, impl, gateway, timeout))
