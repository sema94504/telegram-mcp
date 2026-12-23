from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from telethon.tl import types

from tg_mcp.config import Settings
from tg_mcp.limits import MAX_DELETE_IDS, MAX_MESSAGE_CHARS
from tg_mcp.serializers import (
    chat_ref,
    has_markdown,
    in_thread,
    lost_formatting,
    parse_text,
    render_text,
    survives_markdown,
    write_result,
)
from tg_mcp.telegram import TelegramGateway
from tg_mcp.tool_runtime import CHAT_ID_HELP, Payload, check_message_id, invoke

SEND = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
DRAFT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)

GENERAL_TOPIC_ID = 1
TOO_LONG = f"Текст длиннее {MAX_MESSAGE_CHARS} символов: разбейте на несколько сообщений"
EMPTY_TEXT = "text пуст: нужен текст сообщения"
TEXT_HELP = f"Текст сообщения, до {MAX_MESSAGE_CHARS} символов после разбора разметки"
FORMAT_HELP = (
    "markdown - разметка, как в текстах get_messages: **жирный**, __курсив__, ~~зачёркнутый~~, `код`, "
    "```блок```, [текст](url); plain - текст как есть"
)
REPLY_HELP = (
    "Ответить на сообщение с этим id из этого чата; вместе с thread_id - только на сообщение этой ветки "
    "(у поста канала - из группы обсуждения)"
)
THREAD_HELP = "Тема форума (id из list_topics, 1 - общая тема) или пост канала (id поста) для комментария"
DRAFT_TEXT_HELP = f"Текст черновика, до {MAX_MESSAGE_CHARS} символов после разбора разметки; пустой - очистить черновик"
DRAFT_REPLY_HELP = "Черновик ответа на сообщение с этим id из этого чата"
EDIT_ID_HELP = "id своего сообщения из get_messages или search_messages этого чата"
EDIT_TEXT_HELP = f"Новый текст сообщения целиком, до {MAX_MESSAGE_CHARS} символов после разбора разметки"
DELETE_IDS_HELP = f"id своих сообщений этого чата из get_messages или search_messages, до {MAX_DELETE_IDS} за вызов"
FOR_EVERYONE_HELP = "false - удалить только у себя; в каналах и супергруппах Telegram всегда удаляет у всех"

SERVICE_MESSAGE = "служебное сообщение"
FORWARDED_MESSAGE = "пересланное сообщение"
FOREIGN_MESSAGE = "чужое сообщение"
NOT_FOUND = "не найдено"
NOT_DELETED = "Telegram не удалил"
LOGGED_IDS = 5

Format = Literal["markdown", "plain"]


def own_message_reason(message: Any, chat: Any) -> str | None:
    if isinstance(message, types.MessageService) or getattr(message, "action", None):
        return SERVICE_MESSAGE
    if getattr(message, "fwd_from", None):
        return FORWARDED_MESSAGE
    if message.out:
        return None
    broadcast = isinstance(chat, types.Channel) and chat.broadcast
    if broadcast and (chat.creator or getattr(chat.admin_rights, "edit_messages", False)):
        return None
    return FOREIGN_MESSAGE


def prepare_text(text: str, fmt: str) -> tuple[str, list[Any]]:
    if fmt == "markdown":
        body, entities = parse_text(text)
    else:
        body, entities = text, []
    if len(body) > MAX_MESSAGE_CHARS:
        raise ToolError(TOO_LONG)
    return body, list(entities)


def unique_delete_ids(message_ids: list[int]) -> list[int]:
    if not message_ids:
        raise ToolError("message_ids пуст: нужен хотя бы один id сообщения")
    if len(message_ids) > MAX_DELETE_IDS:
        raise ToolError(f"message_ids: не больше {MAX_DELETE_IDS} id за вызов, передано {len(message_ids)}")
    for index, message_id in enumerate(message_ids):
        check_message_id(f"message_ids[{index}]", message_id)
    return list(dict.fromkeys(message_ids))


def register_write_tools(mcp: MCPServer, gateway: TelegramGateway, settings: Settings) -> None:
    timeout = settings.tool_timeout
    max_text = settings.max_text_chars

    async def send_message(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        text: Annotated[str, Field(description=TEXT_HELP)],
        reply_to: Annotated[int | None, Field(description=REPLY_HELP)] = None,
        thread_id: Annotated[int | None, Field(description=THREAD_HELP)] = None,
        format: Annotated[Format, Field(description=FORMAT_HELP)] = "markdown",
    ) -> str:
        fields: dict[str, Any] = {
            "chat_id": chat_id,
            "reply_to": reply_to,
            "thread_id": thread_id,
            "text_len": len(text),
            "format": format,
        }

        async def impl() -> Payload:
            check_message_id("reply_to", reply_to)
            check_message_id("thread_id", thread_id, what="id темы или поста")
            body, entities = prepare_text(text, format)
            if not body.strip():
                raise ToolError(EMPTY_TEXT)
            entity = await gateway.resolve(chat_id)
            target = reply_to
            payload: dict[str, Any] = {}
            thread = None
            if thread_id is not None:
                thread = await gateway.thread(entity, thread_id)
                entity = thread.entity
                if thread.channel is not None:
                    payload.update(channel=chat_ref(thread.channel), post_id=thread.post_id)
                in_forum = thread.channel is None and getattr(entity, "forum", False)
                if target is None and not (in_forum and thread.top_id == GENERAL_TOPIC_ID):
                    target = thread.top_id
                if reply_to is not None and not in_thread(await gateway.message(entity, reply_to), thread):
                    raise ToolError(
                        f"Сообщение {reply_to} не из ветки thread_id={thread_id}: "
                        "возьмите reply_to из get_messages с этим thread_id"
                    )
            message = await gateway.send(entity, body, entities, reply_to=target)
            fields["sent_id"] = message.id
            return {"chat": chat_ref(entity), "sent": write_result(message, entity, thread), **payload}, 1

        return await invoke("send_message", fields, impl, gateway, timeout)

    async def save_draft(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        text: Annotated[str, Field(description=DRAFT_TEXT_HELP)],
        reply_to: Annotated[int | None, Field(description=DRAFT_REPLY_HELP)] = None,
        format: Annotated[Format, Field(description=FORMAT_HELP)] = "markdown",
    ) -> str:
        fields: dict[str, Any] = {"chat_id": chat_id, "reply_to": reply_to, "text_len": len(text)}

        async def impl() -> Payload:
            check_message_id("reply_to", reply_to)
            body, entities = prepare_text(text, format)
            entity = await gateway.resolve(chat_id)
            if not body.strip():
                await gateway.save_draft(entity, "", [])
                fields["cleared"] = True
                return {"chat": chat_ref(entity), "cleared": True}, 1
            await gateway.save_draft(entity, body, entities, reply_to=reply_to)
            draft: dict[str, Any] = {"text_length": len(body)}
            if reply_to is not None:
                draft["reply_to"] = reply_to
            return {"chat": chat_ref(entity), "draft": draft}, 1

        return await invoke("save_draft", fields, impl, gateway, timeout)

    async def edit_message(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        message_id: Annotated[int, Field(description=EDIT_ID_HELP)],
        text: Annotated[str, Field(description=EDIT_TEXT_HELP)],
        format: Annotated[Format, Field(description=FORMAT_HELP)] = "markdown",
    ) -> str:
        fields: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text_len": len(text)}

        async def impl() -> Payload:
            check_message_id("message_id", message_id)
            body, entities = prepare_text(text, format)
            if not body.strip():
                raise ToolError(EMPTY_TEXT)
            entity = await gateway.resolve(chat_id)
            message = await gateway.message(entity, message_id)
            reason = own_message_reason(message, entity)
            if reason is not None:
                raise ToolError(f"Сообщение {message_id} нельзя изменить: {reason}")
            lost = lost_formatting(message)
            if lost:
                raise ToolError(
                    f"Сообщение {message_id} нельзя изменить: правка убрала бы форматирование, которое не передаёт "
                    f"разметка ({', '.join(lost)}). Измените его в клиенте Telegram"
                )
            if len(render_text(message)) > max_text:
                raise ToolError(
                    f"Текст сообщения {message_id} длиннее MAX_TEXT_CHARS={max_text}: Claude видел его обрезанным, "
                    "правка потеряла бы конец. Увеличьте MAX_TEXT_CHARS"
                )
            if format == "markdown" and not survives_markdown(message):
                way = "измените его в клиенте Telegram" if has_markdown(message) else 'передайте текст с format="plain"'
                raise ToolError(
                    f"Сообщение {message_id} нельзя изменить с разметкой: она читает его текст иначе, "
                    f"и правка исказила бы текст или ссылки; {way}"
                )
            preview = isinstance(message.media, types.MessageMediaWebPage)
            edited = await gateway.edit(entity, message.id, body, entities, link_preview=preview)
            result = write_result(message if edited is None else edited, entity)
            return {"chat": chat_ref(entity), "edited": result}, 1

        return await invoke("edit_message", fields, impl, gateway, timeout)

    async def delete_messages(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        message_ids: Annotated[list[int], Field(description=DELETE_IDS_HELP)],
        for_everyone: Annotated[bool, Field(description=FOR_EVERYONE_HELP)] = True,
    ) -> str:
        preview = ",".join(map(str, message_ids[:LOGGED_IDS]))
        fields: dict[str, Any] = {
            "chat_id": chat_id,
            "ids_count": len(message_ids),
            "message_ids": preview + (",..." if len(message_ids) > LOGGED_IDS else ""),
            "for_everyone": for_everyone,
        }

        async def impl() -> Payload:
            ids = unique_delete_ids(message_ids)
            entity = await gateway.resolve(chat_id)
            found = {m.id: m for m in await gateway.messages_by_id(entity, ids) if m is not None}
            reasons: dict[int, str] = {}
            candidates: list[Any] = []
            for message_id in ids:
                message = found.get(message_id)
                reason = NOT_FOUND if message is None else own_message_reason(message, entity)
                if reason is None:
                    candidates.append(message)
                else:
                    reasons[message_id] = reason
            if candidates:
                candidate_ids = [m.id for m in candidates]
                removed = await gateway.delete(entity, candidate_ids, revoke=for_everyone)
                if removed < len(candidate_ids):
                    left = {m.id for m in await gateway.messages_by_id(entity, candidate_ids) if m is not None}
                    reasons.update((i, NOT_DELETED) for i in candidate_ids if i in left)
            deleted = [write_result(m, entity) for m in candidates if m.id not in reasons]
            skipped = [{"id": i, "reason": reasons[i]} for i in ids if i in reasons]
            fields.update(deleted=len(deleted), skipped=len(skipped))
            payload = {"chat": chat_ref(entity), "deleted": deleted, "skipped": skipped, "for_everyone": for_everyone}
            return payload, len(deleted)

        return await invoke("delete_messages", fields, impl, gateway, timeout)

    tools: list[tuple[Callable[..., Awaitable[str]], str, str, ToolAnnotations]] = [
        (
            send_message,
            "Отправить сообщение",
            "Отправить сообщение от имени пользователя, только по его явной просьбе. "
            f"text до {MAX_MESSAGE_CHARS} символов после разбора разметки, длиннее - ошибка: разбей на несколько. "
            "format=markdown (по умолчанию) - тот же диалект, что в текстах get_messages "
            "(одиночные _ и * остаются как есть); plain - отправить текст как есть. "
            "reply_to - ответ на сообщение этого чата, вместе с thread_id - на сообщение этой же ветки. "
            "thread_id - в тему форума (id из list_topics, 1 - общая тема) "
            "или комментарием к посту канала (id поста): комментарий уходит в группу обсуждения, "
            "chat в ответе - она, рядом channel и post_id. Ответ: sent - id, date и link отправленного. "
            "Если ошибка говорит, что сообщение могло уйти, повторный вызов может его продублировать: "
            "сначала проверь get_messages этого чата.",
            SEND,
        ),
        (
            save_draft,
            "Сохранить черновик",
            "Сохранить черновик в чате, только по явной просьбе пользователя: сообщение не отправляется, "
            "пользователь сам отправит его из клиента Telegram. Заменяет текущий черновик чата; "
            "пустой text (или только пробелы) очищает черновик. "
            f"text до {MAX_MESSAGE_CHARS} символов после разбора разметки, длиннее - ошибка. "
            "format=markdown (по умолчанию) - тот же диалект, что в текстах get_messages; plain - текст как есть. "
            "reply_to - черновик ответа на сообщение этого чата. "
            "Ответ: draft с text_length (и reply_to, если задан) или cleared: true.",
            DRAFT,
        ),
        (
            edit_message,
            "Изменить своё сообщение",
            "Изменить текст своего сообщения, только по явной просьбе пользователя. "
            "Своё - то, что пользователь может отредактировать: его исходящие сообщения (в том числе в Избранном "
            "и в группах) и посты каналов, где он создатель или админ с правом редактирования, включая посты "
            "других админов. Чужое, пересланное или служебное сообщение - ошибка, правка в Telegram не отправляется. "
            f"text заменяет текст целиком, до {MAX_MESSAGE_CHARS} символов после разбора разметки; "
            "format - как у send_message: чтобы сохранить форматирование, передай текст из get_messages с правками; "
            "текст с text_truncated неполный, им не править. "
            "Сообщение со спойлером, цитатой, подчёркиванием, кастомными эмодзи или языком у блока кода не правится: "
            "разметка их не передаёт, и ошибка перечисляет, что правка убрала бы. "
            "Сообщение, текст которого разметка читает иначе (например __init__.py), с format=markdown не правится: "
            "ошибка советует format=plain или клиент Telegram. "
            "Если Telegram уже не даёт править старое сообщение, ошибка содержит его код "
            "(например MessageEditTimeExpiredError). Ответ: edited - id, date и link сообщения.",
            DESTRUCTIVE,
        ),
        (
            delete_messages,
            "Удалить свои сообщения",
            "Удалить свои сообщения, только по явной просьбе пользователя. "
            f"message_ids - до {MAX_DELETE_IDS} id сообщений этого чата за вызов. Удаляются только свои сообщения, "
            "как у edit_message: исходящие (в том числе в Избранном и в группах) и посты каналов, где пользователь "
            "создатель или админ с правом редактирования; срок давности удалению не мешает. "
            "Чужие, пересланные, служебные и не найденные в этом чате сообщения не удаляются: "
            "они перечислены в skipped (id и reason). "
            "for_everyone=true (по умолчанию) - удалить у всех; false - только у себя, "
            "но в каналах и супергруппах Telegram всегда удаляет у всех. "
            "Ответ: deleted - id, date и link удалённых; сообщение, которое Telegram не удалил, - в skipped "
            'с reason "Telegram не удалил". Свои сообщения чата находит search_messages(chat_id, from_user="me").',
            DESTRUCTIVE,
        ),
    ]
    for fn, title, description, annotations in tools:
        mcp.add_tool(fn, title=title, description=description, annotations=annotations, structured_output=False)
