import io
import logging
import struct
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator

import pytest
from conftest import (
    API_HASH,
    BOT_TOKEN,
    DEV,
    DEV_ID,
    FORUM_ID,
    INITIALIZE,
    MCP_HEADERS,
    ME,
    ROUND,
    SECRET,
    SESSION,
    VOICE,
    FakeChat,
    FakeTelegramClient,
    document,
    forum_chat,
    http_client,
    make_env,
    make_harness,
    make_message,
    make_pdf,
    make_settings,
    rpc,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tg_mcp.alerts import Alerter
from tg_mcp.config import ConfigError, load_settings
from tg_mcp.logging_setup import QUIET_LOGGERS, RedactingFormatter, setup_logging

MESSAGE_TEXT = "Совершенно-секретный-текст-сообщения-4242"
QUERY = "секретный-поисковый-запрос-9393"
DESCRIPTION = "Секретное-описание-чата-7171"
FILE_TEXT = "секретное-содержимое-файла-5151"
PDF_TEXT = "secret-file-content-5151"
FILE_NAME = "секретное-имя-файла-6161"
TRANSCRIPT = "секретная-расшифровка-6262"
SENT_TEXT = "секретный-отправляемый-текст-8181"
DRAFT_TEXT = "секретный-текст-черновика-8282"
EDITED_TEXT = "секретный-новый-текст-правки-8383"


def leaky_client() -> FakeTelegramClient:
    chat = FakeChat(
        DEV,
        [make_message(DEV, 1, f"{MESSAGE_TEXT} {QUERY}", minutes=1)],
        unread_count=1,
        about=DESCRIPTION,
        participants=[],
    )
    return FakeTelegramClient([chat])


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    saved = {name: logging.getLogger(name).level for name in ("", *QUIET_LOGGERS)}
    saved_handlers = list(root.handlers)
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)
    for handler in list(root.handlers):
        if handler not in saved_handlers:
            root.removeHandler(handler)
    for handler in saved_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)


@pytest.fixture
def debug_logging(restore_logging: None) -> None:
    setup_logging("DEBUG", make_settings().secrets())


@pytest.fixture
def log_output(restore_logging: None) -> io.StringIO:
    setup_logging("INFO", make_settings().secrets())
    stream = io.StringIO()
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)
    return stream


def sent_request() -> functions.messages.SendMessageRequest:
    return functions.messages.SendMessageRequest(peer=types.InputPeerSelf(), message=SENT_TEXT, random_id=7)


def assert_clean(text: str) -> None:
    for secret in (
        MESSAGE_TEXT,
        QUERY,
        DESCRIPTION,
        FILE_TEXT,
        PDF_TEXT,
        FILE_NAME,
        TRANSCRIPT,
        SENT_TEXT,
        DRAFT_TEXT,
        EDITED_TEXT,
        SESSION,
        SECRET,
        API_HASH,
        BOT_TOKEN,
    ):
        assert secret not in text


async def test_tool_calls_do_not_log_texts_queries_or_secrets(
    debug_logging: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    harness = make_harness(leaky_client())
    harness.client.flood["iter_messages"] = [1]
    await harness.call("get_messages", chat_id=DEV_ID)
    await harness.call("search_messages", query=QUERY)
    await harness.call("search_messages", query=QUERY, chat_id=DEV_ID)
    harness.client.filter_from_fails = True
    await harness.call("search_messages", query=QUERY, chat_id=DEV_ID, from_user="me", media_type="document")
    await harness.call("get_unread")
    await harness.call("get_recent", since="2026-12-01", chat_ids=[DEV_ID])
    await harness.call("get_chat_info", chat_id=DEV_ID)
    await harness.call("list_dialogs")
    await harness.call("list_dialogs", query=QUERY)
    with pytest.raises(ToolError):
        await harness.call("get_messages", chat_id=DEV_ID, since=MESSAGE_TEXT)

    assert "tool=search_messages" in caplog.text
    assert "tool=get_recent" in caplog.text
    assert f"query_len={len(QUERY)}" in caplog.text
    assert "media_type=document" in caplog.text
    assert "flood wait" in caplog.text
    assert_clean(caplog.text)


async def test_forum_tools_do_not_log_queries(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    harness = make_harness(FakeTelegramClient([forum_chat()]))
    await harness.call("list_topics", chat_id=FORUM_ID, query=QUERY)
    await harness.call("search_messages", query=QUERY, chat_id=FORUM_ID, thread_id=501, from_user=77)

    assert "tool=list_topics" in caplog.text
    assert "thread_id=501" in caplog.text
    assert "sender not resolved" in caplog.text
    assert_clean(caplog.text)


async def test_media_files_do_not_log_contents_or_names(
    debug_logging: None, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    text_file = document(types.DocumentAttributeFilename(file_name=f"{FILE_NAME}.txt"))
    pdf_file = document(types.DocumentAttributeFilename(file_name=f"{FILE_NAME}.pdf"), mime="application/pdf")
    chat = FakeChat(
        DEV,
        [
            make_message(DEV, 1, media=text_file),
            make_message(DEV, 2, media=pdf_file),
            make_message(DEV, 3, media=pdf_file),
        ],
        files={1: FILE_TEXT.encode(), 2: make_pdf(PDF_TEXT), 3: f"%PDF-1.4 {PDF_TEXT}".encode()},
    )
    harness = make_harness(FakeTelegramClient([chat]))
    assert (await harness.call("get_media", chat_id=DEV_ID, message_id=1))["text"] == FILE_TEXT
    assert PDF_TEXT in (await harness.call("get_media", chat_id=DEV_ID, message_id=2))["text"]
    with pytest.raises(ToolError, match="Не удалось прочитать PDF"):
        await harness.call("get_media", chat_id=DEV_ID, message_id=3)

    assert "kind=text" in caplog.text
    assert "pages=1" in caplog.text
    assert "pypdf" not in caplog.text
    assert_clean(caplog.text)
    output = capfd.readouterr()
    assert "EOF marker" not in output.err
    assert_clean(output.out + output.err)


async def test_transcriptions_are_not_logged(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    chat = FakeChat(
        DEV,
        [make_message(DEV, 1, media=VOICE), make_message(DEV, 2, media=ROUND)],
        transcripts={1: [(TRANSCRIPT, False)], 2: [(TRANSCRIPT, True)]},
    )
    harness = make_harness(FakeTelegramClient([chat]))
    assert (await harness.call("get_media", chat_id=DEV_ID, message_id=1))["text"] == TRANSCRIPT
    assert (await harness.call("get_media", chat_id=DEV_ID, message_id=2))["status"] == "pending"

    assert f"text_len={len(TRANSCRIPT)}" in caplog.text
    assert "status=pending" in caplog.text
    assert_clean(caplog.text)


async def test_sent_text_is_not_logged(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    harness = make_harness(FakeTelegramClient([FakeChat(DEV, [make_message(DEV, 1, "привет", minutes=1)])]))
    await harness.call("send_message", chat_id=DEV_ID, text=f"**{SENT_TEXT}**")
    with pytest.raises(ToolError):
        await harness.call("send_message", chat_id=DEV_ID, text=SENT_TEXT * 200)
    harness.client.op_errors["send_message"] = errors.ChatWriteForbiddenError(request=None)
    with pytest.raises(ToolError):
        await harness.call("send_message", chat_id=DEV_ID, text=SENT_TEXT, format="plain")

    assert "tool=send_message" in caplog.text
    assert f"text_len={len(SENT_TEXT) + 4}" in caplog.text
    assert "sent_id=2" in caplog.text
    assert "error=rpc:ChatWriteForbiddenError" in caplog.text
    assert_clean(caplog.text)


async def test_draft_text_is_not_logged(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    harness = make_harness(FakeTelegramClient([FakeChat(DEV, [make_message(DEV, 1, "привет", minutes=1)])]))
    await harness.call("save_draft", chat_id=DEV_ID, text=f"**{DRAFT_TEXT}**", reply_to=1)
    await harness.call("save_draft", chat_id=DEV_ID, text="")
    with pytest.raises(ToolError):
        await harness.call("save_draft", chat_id=DEV_ID, text=DRAFT_TEXT * 200)
    harness.client.op_errors["SaveDraftRequest"] = errors.ChatWriteForbiddenError(request=None)
    with pytest.raises(ToolError):
        await harness.call("save_draft", chat_id=DEV_ID, text=DRAFT_TEXT, format="plain")

    assert "tool=save_draft" in caplog.text
    assert f"chat_id={DEV_ID} reply_to=1 text_len={len(DRAFT_TEXT) + 4}" in caplog.text
    assert "text_len=0 cleared=True" in caplog.text
    assert "error=rpc:ChatWriteForbiddenError" in caplog.text
    assert_clean(caplog.text)


async def test_edited_text_is_not_logged(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    own = make_message(DEV, 1, "привет", sender=ME, minutes=1, out=True)
    harness = make_harness(FakeTelegramClient([FakeChat(DEV, [own])]))
    await harness.call("edit_message", chat_id=DEV_ID, message_id=1, text=f"**{EDITED_TEXT}**")
    with pytest.raises(ToolError):
        await harness.call("edit_message", chat_id=DEV_ID, message_id=1, text=EDITED_TEXT * 200)
    harness.client.op_errors["edit_message"] = errors.MessageEditTimeExpiredError(request=None)
    with pytest.raises(ToolError):
        await harness.call("edit_message", chat_id=DEV_ID, message_id=1, text=EDITED_TEXT, format="plain")

    assert f"tool=edit_message chat_id={DEV_ID} message_id=1 text_len={len(EDITED_TEXT) + 4}" in caplog.text
    assert "error=rpc:MessageEditTimeExpiredError" in caplog.text
    assert_clean(caplog.text)


async def test_deleted_messages_text_is_not_logged(debug_logging: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    own = make_message(DEV, 1, MESSAGE_TEXT, sender=ME, minutes=1, out=True)
    foreign = make_message(DEV, 2, MESSAGE_TEXT, minutes=2)
    harness = make_harness(FakeTelegramClient([FakeChat(DEV, [own, foreign])]))
    await harness.call("delete_messages", chat_id=DEV_ID, message_ids=[1, 2, 3])
    harness.client.chats[DEV_ID].messages.append(own)
    harness.client.op_errors["delete_messages"] = errors.MessageDeleteForbiddenError(request=None)
    with pytest.raises(ToolError):
        await harness.call("delete_messages", chat_id=DEV_ID, message_ids=[1])

    assert (
        f"tool=delete_messages chat_id={DEV_ID} ids_count=3 message_ids=1,2,3 for_everyone=True deleted=1 skipped=2"
        in caplog.text
    )
    assert "error=rpc:MessageDeleteForbiddenError" in caplog.text
    assert_clean(caplog.text)


async def test_delete_log_has_id_count_and_only_the_first_ids(caplog: pytest.LogCaptureFixture) -> None:
    harness = make_harness()
    with caplog.at_level(logging.INFO, logger="tg_mcp"), pytest.raises(ToolError, match="не больше 100"):
        await harness.call("delete_messages", chat_id=DEV_ID, message_ids=list(range(1, 1001)))
    line = next(r.getMessage() for r in caplog.records if "tool=delete_messages" in r.getMessage())
    assert f"chat_id={DEV_ID} ids_count=1000 message_ids=1,2,3,4,5,... for_everyone=True" in line
    assert len(line) < 200


async def test_telethon_unmapped_edit_warning_hides_edited_text(log_output: io.StringIO) -> None:
    client = TelegramClient(StringSession(), 12345, API_HASH, receive_updates=False)
    request = functions.messages.EditMessageRequest(peer=types.InputPeerSelf(), id=5, message=EDITED_TEXT)
    echoed = types.Message(id=6, peer_id=types.PeerUser(1), date=None, message=EDITED_TEXT)
    updates = types.Updates(
        updates=[types.UpdateEditMessage(message=echoed, pts=1, pts_count=1)], users=[], chats=[], date=None, seq=0
    )
    assert client._get_response_message(request, updates, types.InputPeerSelf()) is None
    output = log_output.getvalue()
    assert "No random_id in EditMessageRequest to map to, returning None message for Updates" in output
    assert_clean(output)


async def test_http_requests_do_not_log_secret_path_or_texts(
    debug_logging: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with http_client(leaky_client(), LOG_LEVEL="DEBUG") as (http, _):
        path = f"/mcp/{SECRET}"
        await http.post(path, headers=MCP_HEADERS, json=INITIALIZE)
        await http.post(
            path,
            headers=MCP_HEADERS,
            json=rpc("tools/call", {"name": "search_messages", "arguments": {"query": QUERY}}, request_id=2),
        )
        await http.post(path, headers={**MCP_HEADERS, "Host": "evil.example.org"}, json=INITIALIZE)
        await http.post(f"/mcp/{SECRET}x", headers=MCP_HEADERS, json=INITIALIZE)
    assert "tool=search_messages" in caplog.text
    assert_clean(caplog.text)


async def test_telethon_missing_message_mapping_warning_hides_sent_text(log_output: io.StringIO) -> None:
    client = TelegramClient(StringSession(), 12345, API_HASH, receive_updates=False)
    echoed = types.Message(id=5, peer_id=types.PeerUser(1), date=None, message=SENT_TEXT)
    updates = types.Updates(
        updates=[types.UpdateNewMessage(message=echoed, pts=1, pts_count=1)], users=[], chats=[], date=None, seq=0
    )
    assert client._get_response_message(sent_request(), updates, types.InputPeerSelf()) is None
    output = log_output.getvalue()
    assert "telethon.client.messageparse" in output
    assert "Request SendMessageRequest had missing message mapping Updates" in output
    assert_clean(output)


def test_telethon_error_with_request_hides_its_content(log_output: io.StringIO) -> None:
    logging.getLogger("telethon.network.mtprotosender").error(
        "Request caused struct.error: %s: %s", struct.error("bad"), sent_request()
    )
    output = log_output.getvalue()
    assert "ERROR telethon.network.mtprotosender: Request caused struct.error: bad: SendMessageRequest" in output
    assert_clean(output)


def test_telethon_objects_as_message_or_inside_containers_are_named(log_output: io.StringIO) -> None:
    log = logging.getLogger("telethon")
    log.warning(sent_request())
    log.warning("batch %r", [sent_request(), sent_request()])
    log.warning("%(request)s", {"request": sent_request()})
    output = log_output.getvalue()
    assert output.count("SendMessageRequest") == 4
    assert_clean(output)


def test_redacting_formatter_masks_secrets_in_foreign_log_lines() -> None:
    record = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, "bad request %s", (f"/mcp/{SECRET}",), None)
    assert RedactingFormatter("%(message)s", [SECRET, SESSION]).format(record) == "bad request /mcp/***"


def test_settings_repr_hides_secrets() -> None:
    assert_clean(repr(make_settings(MCP_API_KEY="a" * 40, ALERT_BOT_TOKEN=BOT_TOKEN, ALERT_CHAT_ID="42")))


def test_redacting_formatter_masks_bot_token_in_bot_api_url() -> None:
    settings = make_settings(ALERT_BOT_TOKEN=BOT_TOKEN, ALERT_CHAT_ID="42")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    record = logging.LogRecord("urllib3", logging.ERROR, __file__, 1, "POST %s failed", (url,), None)
    formatted = RedactingFormatter("%(message)s", settings.secrets()).format(record)
    assert formatted == "POST https://api.telegram.org/bot***/sendMessage failed"


def test_invalid_bot_token_is_not_echoed_in_config_error() -> None:
    token = "123456:" + "A" * 20
    with pytest.raises(ConfigError) as error:
        load_settings(make_env(ALERT_BOT_TOKEN=token, ALERT_CHAT_ID="42"))
    assert token not in str(error.value)
    with pytest.raises(ConfigError) as error:
        load_settings(make_env(ALERT_BOT_TOKEN=BOT_TOKEN))
    assert BOT_TOKEN not in str(error.value)


def _http_error(request: urllib.request.Request) -> Exception:
    return urllib.error.HTTPError(request.full_url, 403, f"Forbidden {request.full_url}", None, None)


def _url_error(request: urllib.request.Request) -> Exception:
    return urllib.error.URLError(f"cannot reach {request.full_url}")


@pytest.mark.parametrize(("make_error", "logged"), [(_http_error, "HTTPError status=403"), (_url_error, "URLError")])
async def test_failed_alert_does_not_log_bot_token_from_url_in_exception(
    debug_logging: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    make_error: Callable[[urllib.request.Request], Exception],
    logged: str,
) -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        raise make_error(request)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    await Alerter(BOT_TOKEN, 42).session_invalid("AuthKeyUnregisteredError")
    assert f"alert failed: {logged}" in caplog.text
    assert_clean(caplog.text)
    assert "api.telegram.org" not in caplog.text


def test_traceback_with_secrets_is_redacted_in_log_output(restore_logging: None) -> None:
    setup_logging("INFO", make_settings().secrets())
    stream = io.StringIO()
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)
    try:
        raise RuntimeError(f"bad path /mcp/{SECRET} session {SESSION}")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    output = stream.getvalue()
    assert "RuntimeError: bad path /mcp/*** session ***" in output
    assert "Exception in ASGI application" in output
    assert_clean(output)
