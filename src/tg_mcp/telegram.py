from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tg_mcp.limits import MAX_LIMIT, MAX_PARTICIPANTS

if TYPE_CHECKING:
    from tg_mcp.config import Settings
    from tg_mcp.files import MediaFile

T = TypeVar("T")

logger = logging.getLogger("tg_mcp.telegram")

STARTUP_TIMEOUT = 45.0
RECONNECT_TIMEOUT = 20.0
REQUEST_TIMEOUT = 30.0
DOWNLOAD_TIMEOUT = 120.0
PART_SIZE = 512 * 1024
DIALOG_SCAN_TIMEOUT_FACTOR = 3
SOFT_DEADLINE_MARGIN = 5.0
DIALOG_REFRESH_INTERVAL = 60.0
GLOBAL_SCAN_LIMIT = 1000
THREAD_SEARCH_LIMIT = 100
THREAD_PAGE_FLOOR = 20
TRANSCRIBE_POLL_INTERVAL = 2.0
TRANSCRIBE_MAX_WAIT = 20.0
ALERT_WAIT = 15.0
STOP_ALERT_WAIT = 5.0
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
FIRST_DATE = UNIX_EPOCH + timedelta(seconds=-(2**31))
LAST_DATE = UNIX_EPOCH + timedelta(seconds=2**31 - 1)
ScanCap = Literal["sender", "max_date", "thread"]
MENTION_URL = re.compile(r"^@|\+|tg://user\?id=(\d+)")

SESSION_ERRORS = (
    errors.AuthKeyUnregisteredError,
    errors.AuthKeyDuplicatedError,
    errors.AuthKeyInvalidError,
    errors.AuthKeyPermEmptyError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)

STALE_REFERENCE_ERRORS = (
    errors.FileReferenceExpiredError,
    errors.FileReferenceInvalidError,
    errors.FileReferenceEmptyError,
    errors.FilerefUpgradeNeededError,
)

MEDIA_FILTERS: dict[str, type] = {
    "photo": types.InputMessagesFilterPhotos,
    "video": types.InputMessagesFilterVideo,
    "photo_video": types.InputMessagesFilterPhotoVideo,
    "document": types.InputMessagesFilterDocument,
    "voice": types.InputMessagesFilterVoice,
    "round": types.InputMessagesFilterRoundVideo,
    "music": types.InputMessagesFilterMusic,
    "gif": types.InputMessagesFilterGif,
    "url": types.InputMessagesFilterUrl,
}


class GatewayError(Exception):
    pass


class ChatNotAllowed(GatewayError):
    def __init__(self, chat_id: int) -> None:
        super().__init__(f"Чат {chat_id} недоступен: его нет в ALLOWED_CHATS")


class ChatNotFound(GatewayError):
    def __init__(self, chat_id: int) -> None:
        super().__init__(f"Чат {chat_id} не найден среди диалогов аккаунта")


class RateLimited(GatewayError):
    def __init__(self, seconds: int | None) -> None:
        self.seconds = seconds
        when = f"через {seconds} с" if seconds is not None else "позже"
        super().__init__(f"Telegram ограничил частоту запросов (FloodWait), повторите {when}")


class TelegramUnavailable(GatewayError):
    reason = "Связь с Telegram прервалась"

    def __init__(self, message: str = "Нет связи с Telegram, повторите позже") -> None:
        super().__init__(message)


class TelegramServerError(TelegramUnavailable):
    reason = "Сбой на стороне Telegram"

    def __init__(self) -> None:
        super().__init__(f"{self.reason}: запрос не выполнен, повторите позже")


class RequestTimeout(GatewayError):
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        super().__init__(f"Telegram не ответил за {seconds:g} с, повторите позже")


class CursorExpired(GatewayError):
    def __init__(self) -> None:
        super().__init__("cursor устарел: диалог больше не найден, запросите список без cursor")


class ThreadUnsupported(GatewayError):
    def __init__(self) -> None:
        super().__init__("thread_id работает только для форумов и каналов с комментариями")


class NotForum(GatewayError):
    def __init__(self, chat_id: int) -> None:
        super().__init__(f"Чат {chat_id} не является форумом")


class NoDiscussion(GatewayError):
    def __init__(self, post_id: int) -> None:
        super().__init__(f"У поста {post_id} нет обсуждения")


class DiscussionNotAllowed(GatewayError):
    def __init__(self, group_id: int) -> None:
        super().__init__(f"Комментарии лежат в группе обсуждения {group_id}: добавьте её в ALLOWED_CHATS")


class MessageNotFound(GatewayError):
    def __init__(self, chat_id: int, message_id: int) -> None:
        super().__init__(f"Сообщение {message_id} в чате {chat_id} не найдено")


class SendUnconfirmed(GatewayError):
    def __init__(self, reason: str = "Telegram не подтвердил отправку", *, late: bool = False) -> None:
        later = ". Оно может появиться и позже" if late else ""
        super().__init__(f"{reason}: сообщение могло уйти, проверьте get_messages перед повтором{later}")


class DownloadFailed(GatewayError):
    def __init__(self, message_id: int) -> None:
        super().__init__(f"Telegram не отдал файл сообщения {message_id}: повторите вызов")


class DownloadIncomplete(GatewayError):
    def __init__(self) -> None:
        super().__init__("Telegram отдал файл не целиком")


class TranscriptionUnavailable(GatewayError):
    def __init__(self, code: str) -> None:
        super().__init__(
            f"Расшифровка недоступна: Telegram вернул {code}. "
            "Нужен Telegram Premium; у аккаунтов без него расшифровки ограничены"
        )


class TranscriptionFailed(GatewayError):
    def __init__(self, code: str) -> None:
        super().__init__(f"Telegram не смог расшифровать сообщение: {code}")


class SessionInvalid(GatewayError):
    def __init__(self) -> None:
        super().__init__("Сессия Telegram недействительна: запустите login.py")


class SessionInvalidAfterSend(GatewayError):
    def __init__(self) -> None:
        super().__init__(
            "Сессия Telegram недействительна: запустите login.py. "
            "Сообщение могло уйти: после входа проверьте get_messages перед повтором"
        )


SENDER_FILTER_REJECTED = (errors.RpcCallFailError, errors.InputFilterInvalidError, TelegramServerError)


class StartupError(RuntimeError):
    pass


def describe_rpc_error(exc: errors.RPCError) -> str:
    if type(exc).__module__.endswith("rpcbaseerrors"):
        return str(exc.message)
    return type(exc).__name__


def loose_max_date(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    whole = value.replace(microsecond=0)
    return min(whole + timedelta(seconds=2 if value.microsecond else 1), LAST_DATE)


def in_dates(message: Any, min_date: datetime | None, max_date: datetime | None) -> bool:
    if message.date is None:
        return True
    return (min_date is None or message.date >= min_date) and (max_date is None or message.date < max_date)


def reached_before(messages: list[Any], min_date: datetime | None) -> bool:
    return min_date is not None and any(m.date is not None and m.date < min_date for m in messages)


def sent_by(message: Any, from_user: int | Literal["me"], self_id: int) -> bool:
    if from_user == "me" or from_user == self_id:
        return bool(message.out) or message.sender_id == self_id
    return message.sender_id == from_user


def _dialog_matches(dialog: Any, needle: str) -> bool:
    names = (dialog.name, getattr(dialog.entity, "username", None))
    return any(needle in name.casefold() for name in names if name)


def drop_cancelled_requests(client: Any) -> None:
    try:
        pending, queue = client._sender._pending_state, client._sender._send_queue._deque
    except AttributeError:
        return
    for msg_id in [msg_id for msg_id, state in pending.items() if state.future.cancelled()]:
        del pending[msg_id]
    waiting = [state for state in queue if not state.future.cancelled()]
    queue.clear()
    queue.extend(waiting)


def create_client(settings: Settings) -> TelegramClient:
    try:
        session = StringSession(settings.session)
    except Exception:
        raise StartupError("TG_SESSION повреждена или неполная: получите новую строку через login.py") from None
    return TelegramClient(
        session,
        settings.api_id,
        settings.api_hash,
        receive_updates=False,
        catch_up=False,
        flood_sleep_threshold=0,
        auto_reconnect=True,
        connection_retries=3,
        retry_delay=1,
        timeout=10,
    )


@dataclass
class CallBudget:
    flood_wait_left: float
    soft_deadline: float | None = None
    send_issued: bool = False


_call_budget: ContextVar[CallBudget | None] = ContextVar("tg_mcp_call_budget", default=None)


@dataclass
class ChatInfo:
    entity: Any
    about: str | None
    participants_count: int | None
    participants: list[Any] | None
    participants_note: str | None


@dataclass
class TopicInfo:
    id: int
    title: str
    unread_count: int
    last_message_date: datetime | None
    closed: bool


@dataclass
class Transcription:
    text: str
    pending: bool


@dataclass
class ThreadRef:
    entity: Any
    top_id: int
    channel: Any | None = None
    post_id: int | None = None


class TelegramGateway:
    def __init__(
        self,
        client: Any,
        *,
        allowed_chats: frozenset[int] | None,
        flood_wait_max: int,
        max_concurrency: int = 2,
        startup_timeout: float = STARTUP_TIMEOUT,
        request_timeout: float = REQUEST_TIMEOUT,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_session_invalid: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._client = client
        self._allowed = allowed_chats
        self._flood_wait_max = flood_wait_max
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._startup_timeout = startup_timeout
        self._request_timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._dialogs_refreshed_at: float | None = None
        self._self_id: int | None = None
        self._on_session_invalid = on_session_invalid
        self._session_error: str | None = None
        self._alert: asyncio.Task[None] | None = None

    @property
    def allowed_chats(self) -> frozenset[int] | None:
        return self._allowed

    @property
    def session_error(self) -> str | None:
        return self._session_error

    def is_allowed(self, chat_id: int | None) -> bool:
        return self._allowed is None or chat_id in self._allowed

    def check_allowed(self, chat_id: int) -> None:
        if not self.is_allowed(chat_id):
            raise ChatNotAllowed(chat_id)

    @asynccontextmanager
    async def tool_call(self, timeout: float) -> AsyncIterator[None]:
        deadline = asyncio.get_running_loop().time() + timeout
        soft_deadline = deadline - min(SOFT_DEADLINE_MARGIN, timeout / 10)
        budget = CallBudget(float(self._flood_wait_max), soft_deadline)
        token = _call_budget.set(budget)
        try:
            async with asyncio.timeout_at(deadline):
                yield
        except TimeoutError:
            if not budget.send_issued:
                raise
            raise SendUnconfirmed(f"Вызов не уложился в TOOL_TIMEOUT={timeout:g} с", late=True) from None
        finally:
            _call_budget.reset(token)

    def soft_deadline(self) -> asyncio.Timeout:
        budget = _call_budget.get()
        return asyncio.timeout_at(budget.soft_deadline if budget is not None else None)

    async def start(self) -> None:
        try:
            async with asyncio.timeout(self._startup_timeout):
                await self._client.connect()
                await self._client(functions.updates.GetStateRequest())
        except TimeoutError:
            await self._safe_disconnect()
            raise StartupError(
                f"Нет ответа от Telegram за {self._startup_timeout:.0f} с: проверьте сеть и TG_SESSION"
            ) from None
        except OSError as exc:
            await self._safe_disconnect()
            raise StartupError(f"Нет связи с Telegram: {exc}") from None
        except (*SESSION_ERRORS, errors.UnauthorizedError) as exc:
            await self._mark_session_invalid(type(exc).__name__)
            return
        except Exception as exc:
            await self._safe_disconnect()
            raise StartupError(f"Не удалось подключиться к Telegram: {type(exc).__name__}") from None
        logger.info("telegram connected")
        try:
            async with asyncio.timeout(self._startup_timeout):
                await self._refresh_dialogs()
        except Exception as exc:
            logger.warning("dialog cache warm-up failed: %s", type(exc).__name__)

    async def stop(self) -> None:
        alert = self._alert
        if alert is not None and not alert.done():
            await asyncio.wait({alert}, timeout=STOP_ALERT_WAIT)
            alert.cancel()
            await asyncio.gather(alert, return_exceptions=True)
        await self._safe_disconnect()

    async def _safe_disconnect(self) -> None:
        try:
            async with asyncio.timeout(5):
                await self._client.disconnect()
        except Exception as exc:
            logger.warning("telegram disconnect failed: %s", type(exc).__name__)

    async def _mark_session_invalid(self, reason: str) -> None:
        if self._session_error is not None:
            return
        self._session_error = reason
        logger.error("telegram session invalid: %s", reason)
        if self._on_session_invalid is not None:
            self._alert = asyncio.create_task(self._notify(self._on_session_invalid, reason))
        await self._safe_disconnect()
        if self._alert is not None:
            await asyncio.wait({self._alert}, timeout=self._alert_wait())

    @staticmethod
    async def _notify(callback: Callable[[str], Awaitable[None]], reason: str) -> None:
        try:
            await callback(reason)
        except Exception as exc:
            logger.warning("session invalid alert failed: %s", type(exc).__name__)

    def _alert_wait(self) -> float:
        deadline = self.soft_deadline().when()
        if deadline is None:
            return ALERT_WAIT
        return max(0.0, min(ALERT_WAIT, deadline - asyncio.get_running_loop().time()))

    def _check_session(self) -> None:
        if self._session_error is not None:
            raise SessionInvalid()

    async def _ensure_connected(self) -> None:
        if self._client.is_connected():
            return
        logger.warning("telegram disconnected, reconnecting")
        try:
            async with asyncio.timeout(RECONNECT_TIMEOUT):
                await self._client.connect()
        except (OSError, TimeoutError, errors.AuthKeyNotFound) as exc:
            logger.warning("telegram reconnect failed: %s", type(exc).__name__)
            raise TelegramUnavailable() from None

    @staticmethod
    def _flood_seconds(exc: errors.FloodError) -> int | None:
        seconds = getattr(exc, "seconds", None)
        return int(seconds) if seconds is not None else None

    @staticmethod
    def _can_wait(seconds: int | None, budget: CallBudget) -> bool:
        if seconds is None or seconds > budget.flood_wait_left:
            return False
        if budget.soft_deadline is None:
            return True
        return asyncio.get_running_loop().time() + seconds < budget.soft_deadline

    async def _attempt(self, op: str, factory: Callable[[], Awaitable[T]], timeout: float) -> T:
        try:
            async with asyncio.timeout(timeout):
                return await factory()
        except TimeoutError:
            logger.warning("telegram op=%s: no response in %ss", op, timeout)
            raise RequestTimeout(timeout) from None
        except (OSError, errors.AuthKeyNotFound) as exc:
            logger.warning("telegram op=%s: connection lost (%s)", op, type(exc).__name__)
            raise TelegramUnavailable() from None
        except ValueError as exc:
            if not str(exc).startswith("Request was unsuccessful"):
                raise
            logger.warning("telegram op=%s: telegram server error, retries exhausted", op)
            raise TelegramServerError() from None

    async def _run(
        self,
        op: str,
        factory: Callable[[], Awaitable[T]],
        *,
        scan: bool = False,
        timeout: float | None = None,
        queued: bool = True,
    ) -> T:
        budget = _call_budget.get() or CallBudget(float(self._flood_wait_max))
        if timeout is None:
            timeout = self._request_timeout * (DIALOG_SCAN_TIMEOUT_FACTOR if scan else 1)
        retried = False
        self._check_session()
        while True:
            try:
                async with self._semaphore if queued else nullcontext():
                    self._check_session()
                    try:
                        await self._ensure_connected()
                        return await self._attempt(op, factory, timeout)
                    except errors.FloodError as exc:
                        seconds = self._flood_seconds(exc)
            except SESSION_ERRORS as exc:
                await self._mark_session_invalid(type(exc).__name__)
                raise SessionInvalid() from None
            except TelegramUnavailable:
                if self._session_error is None:
                    raise
                raise SessionInvalid() from None
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if self._session_error is None or (task is not None and task.cancelling()):
                    raise
                raise SessionInvalid() from None
            if retried or not self._can_wait(seconds, budget):
                logger.warning("flood wait op=%s seconds=%s retried=%s: giving up", op, seconds, retried)
                raise RateLimited(seconds)
            logger.warning("flood wait op=%s seconds=%s: waiting and retrying once", op, seconds)
            budget.flood_wait_left -= seconds
            await self._sleep(seconds)
            retried = True

    async def _refresh_dialogs(self) -> bool:
        now = self._clock()
        if self._dialogs_refreshed_at is not None and now - self._dialogs_refreshed_at < DIALOG_REFRESH_INTERVAL:
            return False
        await self._run("get_dialogs", lambda: self._client.get_dialogs(limit=None), scan=True)
        self._dialogs_refreshed_at = self._clock()
        return True

    async def resolve(self, chat_id: int) -> Any:
        self.check_allowed(chat_id)
        try:
            entity = await self._run("get_entity", lambda: self._client.get_entity(chat_id))
        except (ValueError, KeyError):
            if not await self._refresh_dialogs():
                raise ChatNotFound(chat_id) from None
            try:
                entity = await self._run("get_entity", lambda: self._client.get_entity(chat_id))
            except (ValueError, KeyError):
                raise ChatNotFound(chat_id) from None
        self.check_allowed(utils.get_peer_id(entity))
        return entity

    async def dialogs(
        self, limit: int, *, unread_only: bool = False, query: str | None = None, after: int | None = None
    ) -> tuple[list[Any], bool]:
        if after is not None and not self.is_allowed(after):
            raise CursorExpired()
        needle = query.casefold() if query else None
        full_scan = unread_only or needle is not None or after is not None or self._allowed is not None

        async def collect() -> tuple[list[Any], bool]:
            result: list[Any] = []
            skipping = after is not None
            async for dialog in self._client.iter_dialogs(limit=None if full_scan else limit + 1):
                if skipping:
                    skipping = dialog.id != after
                    continue
                if not self.is_allowed(dialog.id):
                    continue
                if unread_only and dialog.unread_count <= 0:
                    continue
                if needle is not None and not _dialog_matches(dialog, needle):
                    continue
                if len(result) >= limit:
                    return result, True
                result.append(dialog)
            if skipping:
                raise CursorExpired()
            return result, False

        return await self._run("iter_dialogs", collect, scan=True)

    async def history(
        self,
        entity: Any,
        limit: int,
        *,
        offset_id: int | None = None,
        since: datetime | None = None,
        around_id: int | None = None,
        top_id: int | None = None,
    ) -> tuple[list[Any], bool]:
        async def collect() -> tuple[list[Any], bool]:
            result: list[Any] = []
            async for message in self._client.iter_messages(
                entity, limit=limit + 1, offset_id=offset_id or 0, reply_to=top_id
            ):
                if since is not None and message.date is not None and message.date < since:
                    return result, False
                if len(result) >= limit:
                    return result, True
                result.append(message)
            return result, False

        async def newer_than(start: int, count: int) -> list[Any]:
            if count <= 0:
                return []
            return [
                m
                async for m in self._client.iter_messages(
                    entity, limit=count, offset_id=start, reverse=True, reply_to=top_id
                )
            ]

        async def collect_around(anchor: int) -> tuple[list[Any], bool]:
            newer_limit = limit // 2
            newer = await newer_than(anchor, newer_limit)
            older_limit = limit - len(newer)
            older = [
                m
                async for m in self._client.iter_messages(
                    entity, limit=older_limit + 1, offset_id=anchor + 1, reply_to=top_id
                )
            ]
            has_more = len(older) > older_limit
            older = older[:older_limit]
            if len(newer) == newer_limit:
                newer += await newer_than(newer[-1].id if newer else anchor, limit - len(newer) - len(older))
            return newer[::-1] + older, has_more

        if around_id is not None:
            return await self._run("iter_messages", lambda: collect_around(around_id))
        return await self._run("iter_messages", collect)

    async def message(self, entity: Any, message_id: int) -> Any:
        found = await self._run("get_messages", lambda: self._client.get_messages(entity, ids=message_id))
        if found is None:
            raise MessageNotFound(utils.get_peer_id(entity), message_id)
        return found

    async def messages_by_id(self, entity: Any, ids: list[int]) -> list[Any | None]:
        found = await self._run("get_messages", lambda: self._client.get_messages(entity, ids=list(ids)))
        return list(found)

    async def delete(self, entity: Any, ids: list[int], *, revoke: bool) -> int:
        affected = await self._run(
            "delete_messages", lambda: self._client.delete_messages(entity, list(ids), revoke=revoke)
        )
        return sum(result.pts_count for result in affected)

    async def _mention(self, span: Any, user: int | str) -> Any | None:
        try:
            peer = await self._run("get_input_entity", lambda: self._client.get_input_entity(user))
            return types.InputMessageEntityMentionName(span.offset, span.length, utils.get_input_user(peer))
        except (ValueError, TypeError):
            return None

    async def _with_mentions(self, spans: list[Any]) -> list[Any]:
        result: list[Any] = []
        for span in spans:
            match = MENTION_URL.match(span.url) if isinstance(span, types.MessageEntityTextUrl) else None
            if match is None:
                result.append(span)
                continue
            mention = await self._mention(span, int(match.group(1)) if match.group(1) else span.url)
            if mention is not None:
                result.append(mention)
        return result

    async def send(self, entity: Any, text: str, entities: list[Any], *, reply_to: int | None = None) -> Any:
        entities = await self._with_mentions(entities)
        budget = _call_budget.get() or CallBudget(float(self._flood_wait_max))

        async def request() -> Any:
            budget.send_issued = True
            try:
                return await self._client.send_message(entity, text, formatting_entities=entities, reply_to=reply_to)
            except (errors.FloodError, *SESSION_ERRORS):
                budget.send_issued = False
                raise
            except asyncio.CancelledError:
                drop_cancelled_requests(self._client)
                raise

        try:
            sent = await self._run("send_message", request)
        except RequestTimeout as exc:
            raise SendUnconfirmed(f"Telegram не ответил за {exc.seconds:g} с", late=True) from None
        except TelegramUnavailable as exc:
            if not budget.send_issued:
                raise
            raise SendUnconfirmed(exc.reason) from None
        except SessionInvalid:
            if not budget.send_issued:
                raise
            raise SessionInvalidAfterSend() from None
        except (errors.RPCError, GatewayError):
            raise
        except Exception as exc:
            if not budget.send_issued:
                raise
            logger.warning("telegram op=send_message: no usable answer (%s)", type(exc).__name__)
            raise SendUnconfirmed() from None
        if sent is None:
            raise SendUnconfirmed()
        return sent

    async def edit(self, entity: Any, message_id: int, text: str, entities: list[Any], *, link_preview: bool) -> Any:
        entities = await self._with_mentions(entities)
        return await self._run(
            "edit_message",
            lambda: self._client.edit_message(
                entity, message_id, text, formatting_entities=entities, link_preview=link_preview
            ),
        )

    async def save_draft(self, entity: Any, text: str, entities: list[Any], *, reply_to: int | None = None) -> None:
        entities = await self._with_mentions(entities)
        request = functions.messages.SaveDraftRequest(
            peer=entity,
            message=text,
            entities=entities or None,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=reply_to) if reply_to else None,
        )
        await self._run("save_draft", lambda: self._client(request))

    async def download(self, message: Any, *, thumb: str | None = None) -> bytes:
        data = await self._run(
            "download_media",
            lambda: self._client.download_media(message, file=bytes, thumb=thumb),
            timeout=DOWNLOAD_TIMEOUT,
        )
        if not data:
            raise DownloadFailed(message.id)
        return data

    @staticmethod
    async def _close_parts(parts: Any) -> None:
        async def close() -> None:
            try:
                await parts.close()
            except Exception as exc:
                logger.warning("telegram op=download_part: close failed (%s)", type(exc).__name__)

        await asyncio.shield(close())

    async def stream(
        self, file: MediaFile, offset: int, length: int, reload: Callable[[], Awaitable[MediaFile]]
    ) -> AsyncIterator[bytes]:
        skip = offset % PART_SIZE
        position = offset - skip
        left = length
        parts: Any = None
        reloaded = False

        async def next_part() -> bytes:
            nonlocal parts
            if parts is None:
                parts = self._client.iter_download(
                    file.location, offset=position, request_size=PART_SIZE, dc_id=file.dc_id
                )
            try:
                return await anext(parts, b"")
            except BaseException:
                broken, parts = parts, None
                await self._close_parts(broken)
                raise

        try:
            while left > 0:
                try:
                    part = await self._run("download_part", next_part, queued=False)
                except STALE_REFERENCE_ERRORS:
                    if reloaded:
                        raise
                    reloaded = True
                    file = await reload()
                    continue
                reloaded = False
                chunk = part[skip : skip + left]
                if not chunk or (len(part) < PART_SIZE and len(chunk) < left):
                    raise DownloadIncomplete()
                position += len(part)
                left -= len(chunk)
                skip = 0
                yield chunk
        finally:
            if parts is not None:
                await self._close_parts(parts)

    async def _transcribe_once(self, entity: Any, message_id: int) -> Any:
        request = functions.messages.TranscribeAudioRequest(peer=entity, msg_id=message_id)
        try:
            return await self._run("transcribe_audio", lambda: self._client(request))
        except errors.PremiumAccountRequiredError as exc:
            raise TranscriptionUnavailable(describe_rpc_error(exc)) from None
        except errors.BadRequestError as exc:
            raise TranscriptionFailed(describe_rpc_error(exc)) from None

    async def transcribe(self, entity: Any, message_id: int) -> Transcription:
        result = await self._transcribe_once(entity, message_id)
        deadline = self.soft_deadline().when()
        loop = asyncio.get_running_loop()
        for _ in range(int(TRANSCRIBE_MAX_WAIT / TRANSCRIBE_POLL_INTERVAL)):
            if not result.pending or (deadline is not None and deadline - loop.time() <= TRANSCRIBE_POLL_INTERVAL):
                break
            await self._sleep(TRANSCRIBE_POLL_INTERVAL)
            result = await self._transcribe_once(entity, message_id)
        return Transcription(result.text or "", bool(result.pending))

    async def self_id(self) -> int:
        if self._self_id is None:
            request = functions.users.GetUsersRequest([types.InputUserSelf()])
            (me,) = await self._run("get_users", lambda: self._client(request))
            self._self_id = int(me.id)
        return self._self_id

    async def search(
        self,
        query: str,
        entity: Any | None,
        limit: int,
        *,
        from_user: int | Literal["me"] | None = None,
        min_date: datetime | None = None,
        max_date: datetime | None = None,
        media_type: str | None = None,
        top_id: int | None = None,
    ) -> tuple[list[Any], ScanCap | None]:
        media = MEDIA_FILTERS[media_type] if media_type else None
        me = await self.self_id() if from_user is not None else 0
        if top_id is not None:
            return await self._search_thread(
                query,
                entity,
                limit,
                top_id,
                from_user=from_user,
                me=me,
                min_date=min_date,
                max_date=max_date,
                media=media,
            )

        async def collect(local: bool) -> tuple[list[Any], ScanCap | None]:
            result: list[Any] = []
            scanned = taken = 0
            async for message in self._client.iter_messages(
                entity,
                limit=None if local or max_date is not None else limit,
                search=query or None,
                filter=media,
                from_user=None if local else from_user,
                offset_date=loose_max_date(max_date),
                wait_time=None if local else 0,
            ):
                too_old = min_date is not None and message.date is not None and message.date < min_date
                if too_old and entity is not None:
                    break
                if scanned >= GLOBAL_SCAN_LIMIT:
                    return result, "sender" if local else "max_date"
                scanned += 1
                if not in_dates(message, None, max_date):
                    continue
                taken += 1
                if not too_old and (not local or sent_by(message, from_user, me)):
                    result.append(message)
                if len(result) >= limit or (not local and taken >= limit):
                    break
            return result, None

        local = from_user is not None and (entity is None or isinstance(entity, types.User))
        try:
            found, capped = await self._run("search", lambda: collect(local), scan=local)
        except (*SENDER_FILTER_REJECTED, ValueError) as exc:
            rejected = isinstance(exc, SENDER_FILTER_REJECTED)
            if local or from_user is None or (rejected and media is None):
                raise
            reason = f"{type(exc).__name__} with sender and media filter" if rejected else "sender not resolved"
            logger.warning("telegram op=search: %s, filtering sender locally", reason)
            found, capped = await self._run("search", lambda: collect(True), scan=True)
        return [m for m in found if self.is_allowed(getattr(m, "chat_id", None))], capped

    async def _search_thread(
        self,
        query: str,
        entity: Any,
        limit: int,
        top_id: int,
        *,
        from_user: int | Literal["me"] | None,
        me: int,
        min_date: datetime | None,
        max_date: datetime | None,
        media: type | None,
    ) -> tuple[list[Any], ScanCap | None]:
        async def fetch(page: int, sender: Any, offset_id: int) -> tuple[list[Any], int | None]:
            result = await self._client(
                functions.messages.SearchRequest(
                    peer=entity,
                    q=query,
                    filter=media() if media is not None else types.InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=loose_max_date(max_date),
                    offset_id=offset_id,
                    add_offset=0,
                    limit=page,
                    max_id=0,
                    min_id=0,
                    hash=0,
                    from_id=sender,
                    top_msg_id=top_id,
                )
            )
            by_id = {utils.get_peer_id(e): e for e in (*result.users, *result.chats)}
            for message in result.messages:
                message._sender = by_id.get(message.sender_id)
                message._chat = entity
            return list(result.messages), getattr(result, "count", None)

        async def scan(page: int, sender: Any) -> tuple[list[Any], bool]:
            fetched: list[Any] = []
            offset_id = 0
            more = False
            while not reached_before(fetched, min_date):
                missing = page - sum(1 for m in fetched if in_dates(m, None, max_date))
                room = page + THREAD_SEARCH_LIMIT - len(fetched)
                if missing <= 0 or room <= 0:
                    more = True
                    break
                wanted = min(max(missing, THREAD_PAGE_FLOOR) if fetched else missing, room)
                batch, count = await fetch(wanted, sender, offset_id)
                if not batch:
                    break
                oldest_id = min(m.id for m in batch)
                if offset_id and oldest_id >= offset_id:
                    logger.warning("telegram op=search: the next page is not older, stopping")
                    more = True
                    break
                fetched += batch
                offset_id = oldest_id
                if count is None or len(fetched) >= count:
                    break
            found = [m for m in fetched if in_dates(m, min_date, max_date)]
            return found[:page], more or len(found) > page

        def cap(found: list[Any], more: bool) -> ScanCap | None:
            return "thread" if more and len(found) < limit else None

        async def first_scan(page: int) -> tuple[list[Any], bool] | None:
            sender = None
            if from_user is not None:
                try:
                    sender = await self._client.get_input_entity(from_user)
                except ValueError:
                    return None
            return await scan(page, sender)

        page = min(limit, THREAD_SEARCH_LIMIT)
        try:
            first = await self._run("search", lambda: first_scan(page))
        except SENDER_FILTER_REJECTED as exc:
            if from_user is None or media is None:
                raise
            reason = f"{type(exc).__name__} with sender and media filter"
        else:
            if first is not None:
                found, more = first
                return found, cap(found, more)
            reason = "sender not resolved"
        logger.warning("telegram op=search: %s, filtering sender locally", reason)
        scanned, more = await self._run("search", lambda: scan(THREAD_SEARCH_LIMIT, None))
        found = [m for m in scanned if sent_by(m, from_user, me)][:limit]
        return found, cap(found, more)

    async def topics(self, entity: Any, limit: int, query: str | None) -> tuple[list[TopicInfo], int, bool]:
        chat_id = utils.get_peer_id(entity)
        if not (isinstance(entity, types.Channel) and entity.forum):
            raise NotForum(chat_id)
        request = functions.messages.GetForumTopicsRequest(
            peer=entity, offset_date=None, offset_id=0, offset_topic=0, limit=limit, q=query
        )
        try:
            result = await self._run("get_forum_topics", lambda: self._client(request))
        except errors.ChannelForumMissingError:
            raise NotForum(chat_id) from None
        dates = {m.id: m.date for m in result.messages}
        topics = [
            TopicInfo(t.id, t.title, t.unread_count, dates.get(t.top_message), bool(t.closed))
            for t in result.topics
            if not isinstance(t, types.ForumTopicDeleted)
        ]
        return topics, result.count, result.count > len(result.topics)

    async def thread(self, entity: Any, thread_id: int) -> ThreadRef:
        if isinstance(entity, types.Channel) and entity.megagroup:
            return ThreadRef(entity, thread_id)
        if not (isinstance(entity, types.Channel) and entity.broadcast):
            raise ThreadUnsupported()
        request = functions.messages.GetDiscussionMessageRequest(peer=entity, msg_id=thread_id)
        try:
            result = await self._run("get_discussion_message", lambda: self._client(request))
        except errors.MsgIdInvalidError:
            raise NoDiscussion(thread_id) from None
        if not result.messages:
            raise NoDiscussion(thread_id)
        root = min(result.messages, key=lambda m: m.id)
        group = next((c for c in result.chats if c.id == root.peer_id.channel_id), None)
        if group is None:
            raise NoDiscussion(thread_id)
        group_id = utils.get_peer_id(group)
        if not self.is_allowed(group_id):
            raise DiscussionNotAllowed(group_id)
        return ThreadRef(group, root.id, channel=entity, post_id=thread_id)

    async def unread_dialogs(self) -> list[Any]:
        async def collect() -> list[Any]:
            return [
                d async for d in self._client.iter_dialogs(limit=None) if d.unread_count > 0 and self.is_allowed(d.id)
            ]

        return await self._run("iter_dialogs", collect, scan=True)

    async def recent_dialogs(self, since: datetime, chat_ids: frozenset[int] | None) -> list[Any]:
        def wanted(dialog: Any) -> bool:
            if not self.is_allowed(dialog.id) or (chat_ids is not None and dialog.id not in chat_ids):
                return False
            return dialog.date is not None and dialog.date >= since

        async def collect() -> list[Any]:
            return [d async for d in self._client.iter_dialogs(limit=None) if wanted(d)]

        return await self._run("iter_dialogs", collect, scan=True)

    async def unread_messages(self, dialog: Any, limit: int) -> list[Any]:
        min_id = dialog.dialog.read_inbox_max_id

        async def collect() -> list[Any]:
            incoming: list[Any] = []
            offset_id, scanned = 0, 0
            while len(incoming) < limit and scanned < limit + MAX_LIMIT:
                wanted = limit - len(incoming)
                batch = [
                    m
                    async for m in self._client.iter_messages(
                        dialog.entity, min_id=min_id, offset_id=offset_id, limit=wanted
                    )
                ]
                incoming.extend(m for m in batch if not getattr(m, "out", False))
                if len(batch) < wanted:
                    break
                scanned += len(batch)
                offset_id = batch[-1].id
            return incoming

        return await self._run("iter_messages", collect)

    async def chat_info(self, entity: Any) -> ChatInfo:
        about: str | None = None
        count: int | None = None
        if isinstance(entity, types.User):
            full = await self._run("get_full_user", lambda: self._client(functions.users.GetFullUserRequest(entity)))
            return ChatInfo(entity, full.full_user.about, None, None, "личный чат: участников нет")
        if isinstance(entity, types.Chat):
            full = await self._run(
                "get_full_chat", lambda: self._client(functions.messages.GetFullChatRequest(entity.id))
            )
            about = full.full_chat.about
            count = len(getattr(full.full_chat.participants, "participants", None) or []) or entity.participants_count
        elif isinstance(entity, types.Channel):
            full = await self._run(
                "get_full_channel", lambda: self._client(functions.channels.GetFullChannelRequest(entity))
            )
            about = full.full_chat.about
            count = full.full_chat.participants_count

        try:
            participants = await self._run(
                "get_participants", lambda: self._client.get_participants(entity, limit=MAX_PARTICIPANTS)
            )
        except errors.RPCError as exc:
            return ChatInfo(entity, about, count, None, f"список участников недоступен: {describe_rpc_error(exc)}")
        except (TypeError, ValueError):
            return ChatInfo(entity, about, count, None, "список участников недоступен для этого типа чата")
        if count is None:
            count = getattr(participants, "total", None)
        return ChatInfo(entity, about, count, list(participants), None)
