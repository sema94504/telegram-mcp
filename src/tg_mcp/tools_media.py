import asyncio
import functools
from typing import Annotated, Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from telethon.tl import types

from tg_mcp.config import Settings
from tg_mcp.files import media_file
from tg_mcp.limits import Budget, to_json
from tg_mcp.media import (
    PDF_MAX_PAGES,
    PdfError,
    PdfLimitError,
    PdfText,
    PdfTimeout,
    cut_to_json_chars,
    decode_text,
    is_pdf_document,
    is_text_document,
    pick_photo_size,
    read_pdf,
    smallest_photo_bytes,
)
from tg_mcp.serializers import chat_ref, media_info
from tg_mcp.telegram import TelegramGateway
from tg_mcp.tool_runtime import CHAT_ID_HELP, READ_ONLY, check_message_id, execute

IMAGE_FORMATS = {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
MESSAGE_ID_HELP = "id сообщения с вложением из get_messages или search_messages"
UNSUPPORTED = "Тип медиа {kind} не поддерживается: доступны фото, голосовые, кружки, PDF и текстовые файлы"
LINK_HINT = ". Файл целиком: get_file_link"
PDF_ERROR = "Не удалось прочитать PDF: файл повреждён или защищён паролем"
NO_TEXT_LAYER = "в PDF нет текстового слоя (скан): текст извлечь нельзя"
PDF_TOO_HEAVY = "PDF не удалось разобрать: превышен предел памяти или процессора для разбора"
PDF_BUSY = "Другой PDF ещё разбирается, повторите позже"
PDF_CONCURRENCY = 1
PDF_SLOTS = asyncio.Semaphore(PDF_CONCURRENCY)
TRANSCRIBED = frozenset({"voice", "video_note"})
TRANSCRIPTION_PENDING = "расшифровка ещё готовится, повторите вызов через несколько секунд"

Fetched = tuple[bytes, str, dict[str, Any]]


def _image_size(document: types.Document) -> dict[str, Any]:
    for attr in document.attributes or []:
        if isinstance(attr, types.DocumentAttributeImageSize):
            return {"width": attr.w, "height": attr.h}
    return {"width": None, "height": None}


def _unsupported(message: Any, kind: str) -> ToolError:
    return ToolError(UNSUPPORTED.format(kind=kind) + (LINK_HINT if media_file(message) else ""))


def _release_pdf_slot(slots: asyncio.Semaphore, job: asyncio.Future[PdfText]) -> None:
    slots.release()
    if not job.cancelled():
        job.exception()


def _file_type(document: types.Document, file_name: str | None) -> str | None:
    if is_pdf_document(document.mime_type, file_name):
        return "pdf"
    if is_text_document(document.mime_type, file_name):
        return "text"
    return None


def register_media_tools(mcp: MCPServer, gateway: TelegramGateway, settings: Settings) -> None:
    timeout = settings.tool_timeout
    file_limit = settings.media_max_bytes
    image_limit = min(settings.media_image_max_bytes, settings.media_max_bytes)
    limit_name = "MEDIA_MAX_BYTES" if file_limit < settings.media_image_max_bytes else "MEDIA_IMAGE_MAX_BYTES"

    async def download_file(message: Any, document: types.Document) -> bytes:
        if document.size > file_limit:
            raise ToolError(f"Файл {document.size} байт больше MEDIA_MAX_BYTES={file_limit}{LINK_HINT}")
        return await gateway.download(message)

    async def photo(message: Any) -> Fetched:
        sizes = list(getattr(message.media.photo, "sizes", None) or [])
        size = pick_photo_size(sizes, image_limit)
        if size is None:
            smallest = smallest_photo_bytes(sizes)
            if smallest is None:
                raise ToolError("У фото нет размеров, пригодных для скачивания")
            raise ToolError(f"Фото: наименьший вариант {smallest} байт больше {limit_name}={image_limit}{LINK_HINT}")
        data = await gateway.download(message, thumb=size.type)
        return data, "jpeg", {"width": size.w, "height": size.h}

    async def image_document(message: Any, document: types.Document) -> Fetched:
        if document.size <= image_limit:
            data = await download_file(message, document)
            details = {"mime_type": document.mime_type, **_image_size(document), "preview": False}
            return data, IMAGE_FORMATS[document.mime_type], details
        previews = [t for t in document.thumbs or [] if isinstance(t, types.PhotoSize)]
        size = pick_photo_size(previews, image_limit)
        if size is None:
            raise ToolError(
                f"Картинка {document.size} байт больше {limit_name}={image_limit}, "
                f"подходящего превью у Telegram нет{LINK_HINT}"
            )
        data = await gateway.download(message, thumb=size.type)
        return data, "jpeg", {"mime_type": document.mime_type, "width": size.w, "height": size.h, "preview": True}

    def text_room(meta: dict[str, Any]) -> int:
        budget = Budget(settings.max_response_chars)
        budget.take({**meta, "text": "", "truncated": True})
        return budget.remaining

    def fit_text(meta: dict[str, Any], text: str) -> tuple[str, bool]:
        cut = cut_to_json_chars(text, text_room(meta))
        return cut, len(cut) < len(text)

    def text_file(meta: dict[str, Any], data: bytes) -> dict[str, Any]:
        full = decode_text(data)
        text, cut = fit_text({**meta, "text_length": len(full)}, full)
        answer = {**meta, "text": text, "truncated": cut}
        if cut:
            answer["text_length"] = len(full)
        return answer

    async def parse_pdf(data: bytes, max_chars: int) -> PdfText:
        slots = PDF_SLOTS
        deadline = gateway.soft_deadline().when()
        try:
            async with asyncio.timeout_at(deadline):
                await slots.acquire()
        except TimeoutError:
            raise ToolError(PDF_BUSY) from None
        time_left = None if deadline is None else deadline - asyncio.get_running_loop().time()
        job = asyncio.ensure_future(asyncio.to_thread(read_pdf, data, max_chars, time_left))
        job.add_done_callback(functools.partial(_release_pdf_slot, slots))
        return await asyncio.shield(job)

    async def pdf_file(meta: dict[str, Any], data: bytes, fields: dict[str, Any]) -> dict[str, Any]:
        try:
            pdf = await parse_pdf(data, text_room(meta))
        except PdfTimeout as exc:
            raise ToolError(f"PDF не удалось разобрать за {exc.seconds:.3g} с: файл слишком сложный") from None
        except PdfLimitError:
            raise ToolError(PDF_TOO_HEAVY) from None
        except PdfError:
            raise ToolError(PDF_ERROR) from None
        fields["pages"] = pdf.pages
        text, cut = fit_text({**meta, "pages": pdf.pages}, pdf.text)
        answer = {**meta, "text": text, "truncated": pdf.truncated or cut, "pages": pdf.pages}
        if not pdf.text:
            answer["note"] = NO_TEXT_LAYER
        return answer

    async def document_file(
        entity: Any, message: Any, document: types.Document, info: dict[str, Any], fields: dict[str, Any]
    ) -> dict[str, Any]:
        file_type = _file_type(document, info.get("file_name"))
        if file_type is None:
            raise _unsupported(message, info["type"])
        fields["kind"] = file_type
        data = await download_file(message, document)
        fields["bytes"] = len(data)
        meta = {
            "chat": chat_ref(entity),
            "message_id": message.id,
            "type": file_type,
            "file_name": info.get("file_name"),
        }
        if file_type == "pdf":
            return await pdf_file(meta, data, fields)
        return text_file(meta, data)

    async def transcription(entity: Any, message: Any, info: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
        result = await gateway.transcribe(entity, message.id)
        status = fields["status"] = "pending" if result.pending else "done"
        fields["text_len"] = len(result.text)
        answer = {
            "chat": chat_ref(entity),
            "message_id": message.id,
            "type": info["type"],
            "duration": info.get("duration"),
            "status": status,
        }
        hint = {"hint": TRANSCRIPTION_PENDING} if result.pending else {}
        text, cut = fit_text({**answer, **hint}, result.text)
        answer = {**answer, "text": text, **hint}
        if cut:
            answer["truncated"] = True
        return answer

    async def get_media(
        chat_id: Annotated[int, Field(description=CHAT_ID_HELP)],
        message_id: Annotated[int, Field(description=MESSAGE_ID_HELP)],
    ) -> list[Any]:
        fields: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}

        async def impl() -> tuple[list[Any], int]:
            check_message_id("message_id", message_id)
            entity = await gateway.resolve(chat_id)
            message = await gateway.message(entity, message_id)
            info = media_info(message.media)
            if info is None:
                raise ToolError("В сообщении нет медиа")
            kind = fields["kind"] = info["type"]
            document = getattr(message.media, "document", None)
            if kind in TRANSCRIBED:
                return [to_json(await transcription(entity, message, info, fields))], 1
            if kind == "photo":
                data, image_format, details = await photo(message)
            elif isinstance(document, types.Document) and kind != "sticker" and document.mime_type in IMAGE_FORMATS:
                data, image_format, details = await image_document(message, document)
            elif isinstance(document, types.Document) and kind == "document":
                return [to_json(await document_file(entity, message, document, info, fields))], 1
            else:
                raise _unsupported(message, kind)
            fields["bytes"] = len(data)
            meta = {"chat": chat_ref(entity), "message_id": message_id, "type": kind, **details, "bytes": len(data)}
            return [to_json(meta), Image(data=data, format=image_format)], 1

        return await execute("get_media", fields, impl, gateway, timeout)

    mcp.add_tool(
        get_media,
        title="Медиа сообщения",
        description=(
            "Вложение сообщения по chat_id и message_id (id из get_messages или search_messages), "
            "одно изображение за вызов. Фото - наибольший вариант, который хранит Telegram, "
            f"не больше {image_limit} байт. Картинка, отправленная файлом (jpeg, png, gif, webp), - оригинал, "
            "если он не больше этого предела, иначе превью Telegram (preview: true). "
            "Голосовые и кружки (video_note) - текст расшифровки Telegram (нужен Telegram Premium): "
            "status done или pending; при pending повторите вызов через несколько секунд. "
            f"PDF - извлечённый текст (не больше первых {PDF_MAX_PAGES} страниц) и число страниц (pages); "
            "у скана без текстового слоя text пустой и есть note. "
            "Текстовые файлы (text/*, .txt, .md, .csv, .json, .log) - текст в UTF-8, битые байты заменены. "
            "Длинный текст обрезается по пределу ответа (truncated: true, у текстового файла text_length - "
            f"полная длина). Файлы больше {file_limit} байт не скачиваются. "
            "Остальные типы и файлы больше предела - по ссылке: get_file_link."
        ),
        annotations=READ_ONLY,
        structured_output=False,
    )
