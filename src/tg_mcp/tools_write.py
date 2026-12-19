from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from telethon.extensions import markdown

from tg_mcp.config import Settings
from tg_mcp.limits import MAX_MESSAGE_CHARS
from tg_mcp.serializers import chat_ref, write_result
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
REPLY_HELP = "Ответить на сообщение с этим id из этого чата (с thread_id поста канала - из группы обсуждения)"
THREAD_HELP = "Тема форума (id из list_topics, 1 - общая тема) или пост канала (id поста) для комментария"
DRAFT_TEXT_HELP = f"Текст черновика, до {MAX_MESSAGE_CHARS} символов после разбора разметки; пустой - очистить черновик"
DRAFT_REPLY_HELP = "Черновик ответа на сообщение с этим id из этого чата"

Format = Literal["markdown", "plain"]


def prepare_text(text: str, fmt: str) -> tuple[str, list[Any]]:
    if fmt == "markdown":
        body, entities = markdown.parse(text)
    else:
        body, entities = text, []
    if len(body) > MAX_MESSAGE_CHARS:
        raise ToolError(TOO_LONG)
    return body, list(entities)


def register_write_tools(mcp: MCPServer, gateway: TelegramGateway, settings: Settings) -> None:
    timeout = settings.tool_timeout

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
            if thread_id is not None:
                thread = await gateway.thread(entity, thread_id)
                entity = thread.entity
                if thread.channel is not None:
                    payload.update(channel=chat_ref(thread.channel), post_id=thread.post_id)
                in_forum = thread.channel is None and getattr(entity, "forum", False)
                if target is None and not (in_forum and thread.top_id == GENERAL_TOPIC_ID):
                    target = thread.top_id
            message = await gateway.send(entity, body, entities, reply_to=target)
            fields["sent_id"] = message.id
            return {"chat": chat_ref(entity), "sent": write_result(message, entity), **payload}, 1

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

    tools: list[tuple[Callable[..., Awaitable[str]], str, str, ToolAnnotations]] = [
        (
            send_message,
            "Отправить сообщение",
            "Отправить сообщение от имени пользователя, только по его явной просьбе. "
            f"text до {MAX_MESSAGE_CHARS} символов после разбора разметки, длиннее - ошибка: разбей на несколько. "
            "format=markdown (по умолчанию) - тот же диалект, что в текстах get_messages "
            "(одиночные _ и * остаются как есть); plain - отправить текст как есть. "
            "reply_to - ответ на сообщение этого чата. thread_id - в тему форума (id из list_topics, 1 - общая тема) "
            "или комментарием к посту канала (id поста): комментарий уходит в группу обсуждения, "
            "chat в ответе - она, рядом channel и post_id. Ответ: sent - id, date и link отправленного.",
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
    ]
    for fn, title, description, annotations in tools:
        mcp.add_tool(fn, title=title, description=description, annotations=annotations, structured_output=False)
