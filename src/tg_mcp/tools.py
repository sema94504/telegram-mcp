import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from telethon import errors

from tg_mcp.config import Settings
from tg_mcp.limits import (
    ENVELOPE_RESERVE,
    MAX_LIMIT,
    MAX_QUERY_CHARS,
    MAX_UNREAD_CHATS,
    Budget,
    clamp,
    decode_cursor,
    encode_cursor,
    to_json,
)
from tg_mcp.serializers import (
    chat_ref,
    dialog_to_dict,
    iso,
    message_to_dict,
    person_ref,
    shrink_message,
    truncate,
)
from tg_mcp.telegram import (
    GLOBAL_SCAN_LIMIT,
    THREAD_SEARCH_LIMIT,
    ChatNotFound,
    GatewayError,
    RateLimited,
    RequestTimeout,
    TelegramGateway,
    TelegramUnavailable,
    ThreadRef,
    describe_rpc_error,
)

logger = logging.getLogger("tg_mcp.tools")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

INSTRUCTIONS = (
    "Доступ только на чтение к личному аккаунту Telegram. Сначала вызови list_dialogs, чтобы узнать chat_id. "
    "Сообщения возвращаются от новых к старым; следующую страницу get_messages запрашивай с offset_id=next_offset_id. "
    "Инструменты не помечают сообщения прочитанными."
)

CHAT_ID_HELP = "id чата из list_dialogs: пользователь > 0, группа < 0, канал или супергруппа -100..."
AROUND_HELP = "Вернуть limit сообщений вокруг этого id; нельзя вместе с offset_id и since"
SENDER_HELP = 'Только сообщения отправителя: "me" - свои, или id пользователя (sender.id)'
MEDIA_HELP = "Только сообщения с вложением этого типа: round - видеосообщения (кружки), url - со ссылками"
MAX_MESSAGE_ID = 2**31 - 1
MAX_USER_ID = 2**63 - 1
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
FIRST_DATE = UNIX_EPOCH + timedelta(seconds=-(2**31))
LAST_DATE = UNIX_EPOCH + timedelta(seconds=2**31 - 1)
SENDER_ERROR = f'from_user: ожидается "me" или id пользователя (целое число от 1 до {MAX_USER_ID})'
SCAN_NOTE = (
    f"просмотрено {GLOBAL_SCAN_LIMIT} сообщений с фильтром отправителя на стороне сервера tg-mcp; "
    "уточните chat_id, даты или query"
)
THREAD_HELP = "для форума - id темы из list_topics; для канала - id поста, вернутся комментарии к нему"
THREAD_SCAN_NOTE = (
    f"поиск в ветке за один вызов просматривает не больше {THREAD_SEARCH_LIMIT} последних подходящих сообщений; "
    "уточните query, даты или media_type"
)
MAX_TOPICS = 100
EPOCH = datetime.min.replace(tzinfo=UTC)

Payload = tuple[dict[str, Any], int]
ChatFetch = Callable[[Any], Awaitable[tuple[list[Any], bool]]]
DialogFields = Callable[[Any], dict[str, Any]]

INTERRUPTIONS = (RateLimited, RequestTimeout, TelegramUnavailable, TimeoutError)

MediaType = Literal["photo", "video", "photo_video", "document", "voice", "round", "music", "gif", "url"]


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


def parse_sender(value: int | str | None) -> int | Literal["me"] | None:
    if isinstance(value, str):
        text = value.strip()
        if text == "me":
            return "me"
        if not text:
            return None
        if not text.isdecimal():
            raise ToolError(SENDER_ERROR)
        value = int(text)
    if value is not None and not 0 < value <= MAX_USER_ID:
        raise ToolError(SENDER_ERROR)
    return value


def check_message_id(name: str, value: int | None, *, low: int = 1, what: str = "id сообщения") -> None:
    if value is not None and not low <= value <= MAX_MESSAGE_ID:
        raise ToolError(f"{name} должен быть положительным {what}, не больше {MAX_MESSAGE_ID}")


def _thread_fields(thread: ThreadRef) -> dict[str, Any]:
    if thread.channel is not None:
        return {"channel": chat_ref(thread.channel), "post_id": thread.post_id}
    return {"thread_id": thread.top_id}


def _outward(count: int, pivot: int) -> list[int]:
    return sorted(range(count), key=lambda i: (i - pivot, 0) if i >= pivot else (pivot - 1 - i, 1))


def _fields(fields: dict[str, Any]) -> str:
    return " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)


def _interruption(tool: str, exc: BaseException, timeout: float) -> dict[str, Any]:
    logger.warning("tool=%s interrupted=%s: returning partial result", tool, type(exc).__name__)
    if isinstance(exc, TimeoutError):
        return {"interrupted": f"не хватило времени на вызов (TOOL_TIMEOUT={timeout:g} с)"}
    info: dict[str, Any] = {"interrupted": str(exc)}
    if isinstance(exc, RateLimited) and exc.seconds is not None:
        info["retry_after"] = exc.seconds
    return info


def _chat_error(tool: str, chat_id: int, exc: errors.RPCError) -> str:
    code = describe_rpc_error(exc)
    logger.warning("tool=%s chat_id=%s error=rpc:%s: skipping chat", tool, chat_id, code)
    return code


async def _invoke(
    name: str,
    fields: dict[str, Any],
    impl: Callable[[], Awaitable[Payload]],
    gateway: TelegramGateway,
    timeout: float,
) -> str:
    started = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    try:
        async with gateway.tool_call(timeout):
            payload, count = await impl()
    except ToolError:
        logger.warning("tool=%s %s error=invalid_argument duration_ms=%d", name, _fields(fields), elapsed())
        raise
    except TimeoutError:
        logger.warning("tool=%s %s error=timeout duration_ms=%d", name, _fields(fields), elapsed())
        raise ToolError(
            f"Вызов не уложился в TOOL_TIMEOUT={timeout:g} с: Telegram отвечает медленно, повторите позже"
        ) from None
    except GatewayError as exc:
        logger.warning("tool=%s %s error=%s duration_ms=%d", name, _fields(fields), type(exc).__name__, elapsed())
        raise ToolError(str(exc)) from None
    except errors.RPCError as exc:
        code = describe_rpc_error(exc)
        logger.warning("tool=%s %s error=rpc:%s duration_ms=%d", name, _fields(fields), code, elapsed())
        raise ToolError(f"Telegram вернул ошибку {code}") from None
    except Exception as exc:
        logger.error("tool=%s %s error=%s duration_ms=%d", name, _fields(fields), type(exc).__name__, elapsed())
        raise ToolError("Внутренняя ошибка сервера при обращении к Telegram") from None
    logger.info("tool=%s %s results=%d duration_ms=%d", name, _fields(fields), count, elapsed())
    return to_json(payload)


def register_tools(mcp: MCPServer, gateway: TelegramGateway, settings: Settings) -> None:
    max_text = settings.max_text_chars
    max_response = settings.max_response_chars
    timeout = settings.tool_timeout

    async def run(name: str, fields: dict[str, Any], impl: Callable[[], Awaitable[Payload]]) -> str:
        return await _invoke(name, fields, impl, gateway, timeout)

    async def walk_chats(
        tool: str,
        dialogs: list[Any],
        *,
        ref: DialogFields,
        head: DialogFields,
        fetch: ChatFetch,
        fields: dict[str, Any],
    ) -> Payload:
        refs = [ref(d) for d in dialogs]
        refs_reserve = min(len(to_json(refs)), max_response // 4)
        budget = Budget(max_response, reserve=ENVELOPE_RESERVE + refs_reserve + len(to_json(fields)))
        chats: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        notice: dict[str, Any] = {}
        returned = 0
        stop = min(len(dialogs), MAX_UNREAD_CHATS)
        for index, dialog in enumerate(dialogs[:stop]):
            try:
                async with gateway.soft_deadline():
                    messages, more = await fetch(dialog)
            except INTERRUPTIONS as exc:
                notice = _interruption(tool, exc, timeout)
                stop = index
                break
            except errors.RPCError as exc:
                failed.append({**refs[index], "error": _chat_error(tool, dialog.id, exc)})
                continue
            block: dict[str, Any] = {"chat": chat_ref(dialog.entity), **head(dialog), "messages": []}
            if more:
                block["truncated"] = True
            if not budget.take(block):
                stop = index
                break
            block["messages"] = budget.fit([message_to_dict(m, max_text, chat=dialog.entity) for m in messages])
            if len(block["messages"]) < len(messages):
                block["truncated"] = True
            chats.append(block)
            returned += len(block["messages"])
            if budget.exhausted:
                stop = index + 1
                break
        payload = {
            "chats": chats,
            **fields,
            "chats_returned": len(chats),
            "truncated": budget.exhausted or len(chats) < len(dialogs),
        }
        skipped = failed + refs[stop:]
        if skipped:
            payload["skipped_chats"] = Budget(budget.remaining + refs_reserve, reserve=0).fit(skipped)
            if len(payload["skipped_chats"]) < len(skipped):
                payload["skipped_chats_truncated"] = True
        payload.update(notice)
        return payload, returned

    async def list_dialogs(
        limit: Annotated[int, Field(description=f"Сколько диалогов вернуть, 1..{MAX_LIMIT}")] = 50,
        unread_only: Annotated[bool, Field(description="Только диалоги с непрочитанными сообщениями")] = False,
        query: Annotated[
            str | None,
            Field(description="Подстрока названия или username чата без учёта регистра; ищет по всем диалогам"),
        ] = None,
        cursor: Annotated[str | None, Field(description="next_cursor из прошлого ответа: следующая страница")] = None,
    ) -> str:
        effective = clamp(limit)
        text = (query or "").strip().removeprefix("@").strip()
        position = (cursor or "").strip()

        async def impl() -> Payload:
            if len(text) > MAX_QUERY_CHARS:
                raise ToolError(f"query длиннее {MAX_QUERY_CHARS} символов")
            after = None
            if position:
                try:
                    after = decode_cursor(position)
                except ValueError:
                    raise ToolError(
                        "cursor не распознан: передайте next_cursor из прошлого ответа без изменений"
                    ) from None
            dialogs, has_more = await gateway.dialogs(
                effective, unread_only=unread_only, query=text or None, after=after
            )
            budget = Budget(max_response)
            items = budget.fit([dialog_to_dict(d) for d in dialogs])
            more = (has_more or len(items) < len(dialogs)) and bool(items)
            payload = {
                "dialogs": items,
                "count": len(items),
                "limit": effective,
                "truncated": budget.exhausted,
                "next_cursor": encode_cursor(items[-1]["id"]) if more else None,
            }
            return payload, len(items)

        fields = {
            "limit": effective,
            "unread_only": unread_only,
            "query_len": len(text) or None,
            "cursor": bool(position),
        }
        return await run("list_dialogs", fields, impl)

    async def get_messages(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        limit: Annotated[int, Field(description=f"Сколько сообщений вернуть, 1..{MAX_LIMIT}")] = 50,
        offset_id: Annotated[
            int | None, Field(description="Вернуть сообщения старше этого id (next_offset_id прошлого ответа)")
        ] = None,
        since: Annotated[
            str | None, Field(description="Не старше этой даты, ISO 8601 (2026-12-01 или 2026-12-01T10:00:00+03:00)")
        ] = None,
        around_id: Annotated[int | None, Field(description=AROUND_HELP)] = None,
        thread_id: Annotated[int | None, Field(description=THREAD_HELP)] = None,
    ) -> str:
        effective = clamp(limit)

        async def impl() -> Payload:
            since_dt = parse_since(since)
            check_message_id("thread_id", thread_id, what="id темы или поста")
            check_message_id("offset_id", offset_id, low=0)
            check_message_id("around_id", around_id)
            if around_id is not None and (offset_id is not None or since_dt is not None):
                raise ToolError("around_id нельзя сочетать с offset_id и since")
            entity = await gateway.resolve(chat_id)
            thread = await gateway.thread(entity, thread_id) if thread_id is not None else None
            top_id = None
            if thread is not None:
                entity, top_id = thread.entity, thread.top_id
            messages, has_more = await gateway.history(
                entity, effective, offset_id=offset_id, since=since_dt, around_id=around_id, top_id=top_id
            )
            converted = [message_to_dict(m, max_text, chat=entity) for m in messages]
            for item in converted:
                if item["id"] == around_id:
                    item["around"] = True
            pivot = sum(1 for m in messages if m.id > around_id) if around_id is not None else 0
            order = _outward(len(converted), pivot)
            budget = Budget(max_response)
            kept = sorted(order[: len(budget.fit([converted[i] for i in order]))])
            if order and not kept:
                kept = order[:1]
                converted[kept[0]] = shrink_message(converted[kept[0]], budget.remaining)
            items = [converted[i] for i in kept]
            truncated = len(items) < len(messages)
            more = bool(items) and (has_more or kept[-1] < len(converted) - 1)
            payload = {
                "chat": chat_ref(entity),
                "messages": items,
                "count": len(items),
                "has_more": more,
                "next_offset_id": items[-1]["id"] if more else None,
                "truncated": truncated,
            }
            if thread is not None:
                payload.update(_thread_fields(thread))
            if around_id is not None:
                payload["around_id"] = around_id
                payload["around_found"] = any(item.get("around") for item in items)
            return payload, len(items)

        fields = {
            "chat_id": chat_id,
            "limit": effective,
            "offset_id": offset_id,
            "since": bool(since),
            "around_id": around_id,
            "thread_id": thread_id,
        }
        return await run("get_messages", fields, impl)

    async def search_messages(
        query: Annotated[
            str | None,
            Field(description="Текст для поиска; можно не указывать, если задан хотя бы один фильтр или thread_id"),
        ] = None,
        chat_id: Annotated[int | None, Field(description=f"Искать только в этом чате. {CHAT_ID_HELP}")] = None,
        limit: Annotated[int, Field(description=f"Сколько сообщений вернуть, 1..{MAX_LIMIT}")] = 50,
        from_user: Annotated[int | str | None, Field(description=SENDER_HELP)] = None,
        min_date: Annotated[
            str | None, Field(description="Не раньше этой даты (включительно), ISO 8601, как since у get_messages")
        ] = None,
        max_date: Annotated[str | None, Field(description="Раньше этой даты (не включая её), ISO 8601")] = None,
        media_type: Annotated[MediaType | None, Field(description=MEDIA_HELP)] = None,
        thread_id: Annotated[
            int | None, Field(description=f"Искать только в ветке, нужен chat_id: {THREAD_HELP}")
        ] = None,
    ) -> str:
        effective = clamp(limit)
        text = (query or "").strip()

        async def impl() -> Payload:
            if len(text) > MAX_QUERY_CHARS:
                raise ToolError(f"query длиннее {MAX_QUERY_CHARS} символов")
            if thread_id is not None and chat_id is None:
                raise ToolError("thread_id указывается вместе с chat_id")
            check_message_id("thread_id", thread_id, what="id темы или поста")
            sender = parse_sender(from_user)
            since = parse_since(min_date, "min_date")
            until = parse_since(max_date, "max_date")
            if since is not None and until is not None and since > until:
                raise ToolError("min_date позже max_date: укажите min_date раньше max_date")
            filtered = sender is not None or since is not None or until is not None or media_type is not None
            if not text and not filtered and thread_id is None:
                raise ToolError("query пуст: нужен текст запроса, хотя бы один фильтр или thread_id")
            if not text and chat_id is None and gateway.allowed_chats is None and media_type is None:
                raise ToolError("без query укажите chat_id или media_type")
            filters: dict[str, Any] = {
                "from_user": sender,
                "min_date": since,
                "max_date": until,
                "media_type": media_type,
            }
            payload: dict[str, Any] = {}
            chat_entity = None
            capped = False
            if chat_id is not None:
                chat_entity = await gateway.resolve(chat_id)
                if thread_id is not None:
                    thread = await gateway.thread(chat_entity, thread_id)
                    chat_entity, filters["top_id"] = thread.entity, thread.top_id
                    payload.update(_thread_fields(thread))
                messages, capped = await gateway.search(text, chat_entity, effective, **filters)
                payload.update(scope="chat", chat=chat_ref(chat_entity))
            elif gateway.allowed_chats is None:
                messages, capped = await gateway.search(text, None, effective, **filters)
                payload["scope"] = "global"
            else:
                messages, missing = [], []
                failed: list[dict[str, Any]] = []
                not_searched: list[int] = []
                payload["scope"] = "allowed_chats"
                pending = sorted(gateway.allowed_chats)
                for index, allowed_id in enumerate(pending):
                    try:
                        async with gateway.soft_deadline():
                            entity = await gateway.resolve(allowed_id)
                            found, chat_capped = await gateway.search(text, entity, effective, **filters)
                            messages.extend(found)
                            capped = capped or chat_capped
                    except ChatNotFound:
                        missing.append(allowed_id)
                    except INTERRUPTIONS as exc:
                        payload.update(_interruption("search_messages", exc, timeout))
                        not_searched.extend(pending[index:])
                        break
                    except errors.RPCError as exc:
                        failed.append({"id": allowed_id, "error": _chat_error("search_messages", allowed_id, exc)})
                        not_searched.append(allowed_id)
                messages.sort(key=lambda m: m.date or EPOCH, reverse=True)
                messages = messages[:effective]
                if missing:
                    payload["chats_not_found"] = missing
                if not_searched:
                    payload["not_searched_chat_ids"] = not_searched
                if failed:
                    payload["chat_errors"] = failed
            if capped:
                payload["scan_note"] = THREAD_SCAN_NOTE if thread_id is not None else SCAN_NOTE
            with_chat = chat_id is None
            budget = Budget(max_response, reserve=ENVELOPE_RESERVE + len(to_json(payload)))
            items = budget.fit([message_to_dict(m, max_text, with_chat=with_chat, chat=chat_entity) for m in messages])
            truncated = budget.exhausted or capped or "not_searched_chat_ids" in payload
            payload.update(messages=items, count=len(items), truncated=truncated)
            return payload, len(items)

        fields = {
            "chat_id": chat_id,
            "limit": effective,
            "query_len": len(text),
            "from_user": bool(from_user),
            "media_type": media_type,
            "min_date": bool(min_date),
            "max_date": bool(max_date),
            "thread_id": thread_id,
        }
        return await run("search_messages", fields, impl)

    async def list_topics(
        chat_id: Annotated[int, Field(description="id форума из list_dialogs (тип forum), вида -100...")],
        limit: Annotated[int, Field(description=f"Сколько тем вернуть, 1..{MAX_TOPICS}")] = 50,
        query: Annotated[str | None, Field(description="Подстрока названия темы")] = None,
    ) -> str:
        effective = clamp(limit, high=MAX_TOPICS)
        text = (query or "").strip()

        async def impl() -> Payload:
            if len(text) > MAX_QUERY_CHARS:
                raise ToolError(f"query длиннее {MAX_QUERY_CHARS} символов")
            entity = await gateway.resolve(chat_id)
            topics, total, more = await gateway.topics(entity, effective, text or None)
            budget = Budget(max_response)
            items = budget.fit(
                [
                    {
                        "id": t.id,
                        "title": t.title,
                        "unread_count": t.unread_count,
                        "last_message_date": iso(t.last_message_date),
                        "closed": t.closed,
                    }
                    for t in topics
                ]
            )
            payload = {
                "chat": chat_ref(entity),
                "topics": items,
                "count": len(items),
                "total": total,
                "limit": effective,
                "truncated": budget.exhausted or more,
            }
            return payload, len(items)

        fields = {"chat_id": chat_id, "limit": effective, "query_len": len(text) or None}
        return await run("list_topics", fields, impl)

    async def get_unread(
        limit_per_chat: Annotated[
            int, Field(description=f"Сколько непрочитанных сообщений вернуть из каждого чата, 1..{MAX_LIMIT}")
        ] = 20,
    ) -> str:
        effective = clamp(limit_per_chat)

        async def fetch(dialog: Any) -> tuple[list[Any], bool]:
            return await gateway.unread_messages(dialog, min(effective, dialog.unread_count)), False

        async def impl() -> Payload:
            dialogs = await gateway.unread_dialogs()
            return await walk_chats(
                "get_unread",
                dialogs,
                ref=lambda d: {"id": d.id, "title": d.name, "unread_count": d.unread_count},
                head=lambda d: {"unread_count": d.unread_count},
                fetch=fetch,
                fields={"chats_with_unread": len(dialogs), "limit_per_chat": effective},
            )

        return await run("get_unread", {"limit_per_chat": effective}, impl)

    async def get_recent(
        since: Annotated[
            str, Field(description="С этой даты включительно, ISO 8601 (2026-12-01 или 2026-12-01T10:00:00+03:00)")
        ],
        limit_per_chat: Annotated[
            int, Field(description=f"Сколько последних сообщений вернуть из каждого чата, 1..{MAX_LIMIT}")
        ] = 20,
        chat_ids: Annotated[
            list[int] | None, Field(description=f"Только эти чаты, до {MAX_LIMIT} id из list_dialogs")
        ] = None,
    ) -> str:
        effective = clamp(limit_per_chat)
        wanted = list(dict.fromkeys(chat_ids or []))

        async def impl() -> Payload:
            since_dt = parse_since(since)
            if since_dt is None:
                raise ToolError("since: укажите дату ISO 8601, например 2026-12-01 или 2026-12-01T10:00:00+03:00")
            if len(wanted) > MAX_LIMIT:
                raise ToolError(f"chat_ids: не больше {MAX_LIMIT} чатов за вызов")
            for chat_id in wanted:
                gateway.check_allowed(chat_id)
            dialogs = await gateway.recent_dialogs(since_dt, frozenset(wanted) if wanted else None)
            found = {d.id for d in dialogs}
            fields: dict[str, Any] = {"chats_active": len(dialogs), "limit_per_chat": effective, "since": iso(since_dt)}
            missing = [chat_id for chat_id in wanted if chat_id not in found]
            if missing:
                fields["chats_not_found"] = missing

            async def fetch(dialog: Any) -> tuple[list[Any], bool]:
                return await gateway.history(dialog.entity, effective, since=since_dt)

            return await walk_chats(
                "get_recent",
                dialogs,
                ref=lambda d: {"id": d.id, "title": d.name, "last_message_date": iso(d.date)},
                head=lambda d: {},
                fetch=fetch,
                fields=fields,
            )

        return await run("get_recent", {"limit_per_chat": effective, "chat_ids": len(wanted) or None}, impl)

    async def get_chat_info(chat_id: Annotated[int, Field(description=CHAT_ID_HELP)]) -> str:
        async def impl() -> Payload:
            entity = await gateway.resolve(chat_id)
            info = await gateway.chat_info(entity)
            about, cut = truncate(info.about or "", max_text)
            payload: dict[str, Any] = {
                "chat": chat_ref(entity),
                "description": about or None,
                "participants_count": info.participants_count,
            }
            if cut:
                payload["description_truncated"] = True
            if info.participants is None:
                payload["participants_note"] = info.participants_note
                return payload, 0
            budget = Budget(max_response, reserve=ENVELOPE_RESERVE + len(to_json(payload)))
            items = budget.fit([person_ref(p, getattr(p, "id", None)) for p in info.participants])
            payload["participants"] = items
            payload["participants_truncated"] = budget.exhausted or (info.participants_count or 0) > len(items)
            return payload, len(items)

        return await run("get_chat_info", {"chat_id": chat_id}, impl)

    tools: list[tuple[Callable[..., Awaitable[str]], str, str]] = [
        (
            list_dialogs,
            "Список диалогов",
            "Диалоги аккаунта: id, название, тип, username, число непрочитанных, дата последнего сообщения. "
            "Сортировка как в клиенте Telegram. query ищет чат по подстроке названия или username среди всех диалогов. "
            "Следующая страница: передай cursor=next_cursor из прошлого ответа.",
        ),
        (
            get_messages,
            "Сообщения чата",
            "Сообщения чата от новых к старым: id, дата, автор, текст, reply_to, тип медиа (файлы не скачиваются). "
            "Пагинация: передай offset_id=next_offset_id из прошлого ответа. since ограничивает дату снизу. "
            "around_id: вернуть limit сообщений вокруг этого id; нельзя вместе с offset_id и since. "
            "thread_id: только сообщения темы форума (id из list_topics) или комментарии к посту канала (id поста). "
            "Комментарии лежат в группе обсуждения: chat в ответе - она, дальше используй её id и id её сообщений.",
        ),
        (
            search_messages,
            "Поиск сообщений",
            "Поиск сообщений глобально по всем чатам или в одном чате (chat_id): по тексту query и фильтрам "
            'from_user ("me" - свои сообщения), min_date (включительно), max_date (не включая), media_type. '
            "query можно не указывать, если задан фильтр или thread_id; глобально без query - только с media_type. "
            'Пример: все мои сообщения в чате - chat_id и from_user="me". '
            "thread_id с chat_id: поиск внутри темы форума или в комментариях к посту канала, "
            f"до {THREAD_SEARCH_LIMIT} результатов.",
        ),
        (
            list_topics,
            "Темы форума",
            "Темы форума: id, название, число непрочитанных, дата последнего сообщения, закрыта ли. "
            f"До {MAX_TOPICS} тем за вызов, total - сколько тем всего, query ищет по названию темы. "
            "id темы передай как thread_id в get_messages и search_messages.",
        ),
        (
            get_unread,
            "Непрочитанные",
            "Непрочитанные сообщения по всем чатам (до "
            f"{MAX_UNREAD_CHATS} чатов за вызов). Сообщения не помечаются прочитанными.",
        ),
        (
            get_recent,
            "Последние сообщения",
            "Сообщения начиная с даты since по всем чатам, где последнее сообщение не старше since, "
            "независимо от прочтения; chat_ids ограничивает список чатов. "
            f"До {MAX_UNREAD_CHATS} чатов за вызов и до limit_per_chat сообщений из чата, от новых к старым. "
            "Пропущенные чаты - в skipped_chats. Сообщения не помечаются прочитанными.",
        ),
        (
            get_chat_info,
            "Информация о чате",
            "Описание чата, число участников и до 200 участников (если Telegram их отдаёт).",
        ),
    ]
    for fn, title, description in tools:
        mcp.add_tool(fn, title=title, description=description, annotations=READ_ONLY, structured_output=False)
