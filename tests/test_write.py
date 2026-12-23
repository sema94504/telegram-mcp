import asyncio
from datetime import timedelta
from typing import Any

import pytest
from conftest import (
    ALICE,
    ALICE_ID,
    ALLOWED_WRITES,
    BASE,
    BLOG_ID,
    BOT_ID,
    DEV,
    DEV_ID,
    FAMILY_ID,
    FORUM,
    FORUM_ID,
    GROUP,
    GROUP_ID,
    ME,
    OWNED,
    OWNED_ID,
    FakeChat,
    FakeTelegramClient,
    Harness,
    default_chats,
    discussion_chats,
    forum_chat,
    make_harness,
    make_message,
    make_pdf,
    topic_header,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors
from telethon.tl import types

from tg_mcp.telegram import TelegramGateway, TelegramUnavailable
from tg_mcp.tools_write import own_message_reason

READ_TOOL_CALLS = [
    ("list_dialogs", {"unread_only": True}),
    ("get_messages", {"chat_id": ALICE_ID}),
    ("get_messages", {"chat_id": BLOG_ID, "thread_id": 801}),
    ("search_messages", {"query": "deploy"}),
    ("search_messages", {"chat_id": ALICE_ID, "from_user": "me"}),
    ("get_unread", {}),
    ("get_recent", {"since": "2026-12-01"}),
    ("get_chat_info", {"chat_id": DEV_ID}),
    ("list_topics", {"chat_id": FORUM_ID}),
    ("get_media", {"chat_id": DEV_ID, "message_id": 103}),
    ("get_file_link", {"chat_id": DEV_ID, "message_id": 103}),
]
WRITE_TOOL_CALLS = [
    ("send_message", {"chat_id": ALICE_ID, "text": "ок"}),
    ("save_draft", {"chat_id": ALICE_ID, "text": "ок"}),
    ("edit_message", {"chat_id": ALICE_ID, "message_id": 2, "text": "ок"}),
    ("delete_messages", {"chat_id": ALICE_ID, "message_ids": [2]}),
]

ADMIN = types.Channel(
    id=91,
    title="Admin",
    photo=types.ChatPhotoEmpty(),
    date=BASE,
    broadcast=True,
    admin_rights=types.ChatAdminRights(edit_messages=True),
)
POSTER = types.Channel(
    id=92,
    title="Poster",
    photo=types.ChatPhotoEmpty(),
    date=BASE,
    broadcast=True,
    admin_rights=types.ChatAdminRights(post_messages=True),
)
MY_GROUP = types.Channel(id=93, title="Mine", photo=types.ChatPhotoEmpty(), date=BASE, megagroup=True, creator=True)
FWD = types.MessageFwdHeader(date=BASE, from_name="X")
MAY_HAVE_GONE = "сообщение могло уйти, проверьте get_messages перед повтором"


@pytest.fixture
def full() -> Harness:
    client = FakeTelegramClient([*default_chats(), forum_chat(), *discussion_chats()])
    client.chats[DEV_ID].files[103] = make_pdf("report")
    return make_harness(client)


@pytest.mark.parametrize(("tool", "args"), READ_TOOL_CALLS)
async def test_read_tools_never_write_or_mark_read(full: Harness, tool: str, args: dict[str, Any]) -> None:
    await full.raw(tool, **args)
    assert full.client.calls
    assert full.client.write_calls() == []
    assert full.client.forbidden_calls() == []


@pytest.mark.parametrize(("tool", "args"), WRITE_TOOL_CALLS)
async def test_write_tool_calls_only_its_own_method(full: Harness, tool: str, args: dict[str, Any]) -> None:
    await full.call(tool, **args)
    assert set(full.client.write_calls()) == ALLOWED_WRITES[tool]
    assert full.client.forbidden_calls() == []


async def test_every_tool_is_classified_and_annotated(full: Harness) -> None:
    tools = {t.name: t for t in await full.mcp.list_tools()}
    assert set(tools) == {name for name, _ in READ_TOOL_CALLS} | set(ALLOWED_WRITES)
    for name, tool in tools.items():
        assert tool.annotations.read_only_hint is (name not in ALLOWED_WRITES)
        assert tool.annotations.open_world_hint is True
    assert tools["send_message"].annotations.idempotent_hint is False
    assert tools["send_message"].annotations.destructive_hint is False
    assert tools["save_draft"].annotations.idempotent_hint is True
    assert tools["save_draft"].annotations.destructive_hint is False
    assert tools["edit_message"].annotations.destructive_hint is True
    assert tools["delete_messages"].annotations.destructive_hint is True


async def test_send_markdown_becomes_entities(full: Harness) -> None:
    data = await full.call("send_message", chat_id=DEV_ID, text="**важно** [тут](https://e.x)")
    sent = full.client.chats[DEV_ID].messages[-1]
    assert sent.message == "важно тут"
    assert [type(e).__name__ for e in sent.entities] == ["MessageEntityBold", "MessageEntityTextUrl"]
    assert data["sent"] == {"id": 106, "date": sent.date.isoformat(), "link": "https://t.me/c/30/106"}
    assert data["chat"]["id"] == DEV_ID


async def test_send_plain_keeps_literal_delimiters(full: Harness) -> None:
    data = await full.call("send_message", chat_id=ALICE_ID, text="**не жирный**", format="plain")
    sent = full.client.chats[ALICE_ID].messages[-1]
    assert (sent.message, sent.entities or []) == ("**не жирный**", [])
    assert data["sent"] == {"id": 6, "date": sent.date.isoformat()}


async def test_send_reply_and_threads(full: Harness) -> None:
    await full.call("send_message", chat_id=ALICE_ID, text="ответ", reply_to=3)
    await full.call("send_message", chat_id=FORUM_ID, text="в тему", thread_id=501)
    await full.call("send_message", chat_id=FORUM_ID, text="в общую", thread_id=1)
    data = await full.call("send_message", chat_id=BLOG_ID, text="коммент", thread_id=801)
    sends = [kw for name, kw in full.client.calls if name == "send_message"]
    assert [(s["peer"], s["reply_to"]) for s in sends] == [
        (ALICE_ID, 3),
        (FORUM_ID, 501),
        (FORUM_ID, None),
        (GROUP_ID, 901),
    ]
    assert (data["chat"]["id"], data["post_id"]) == (GROUP_ID, 801)
    assert data["channel"]["id"] == BLOG_ID


async def test_send_reply_inside_thread_goes_as_is(full: Harness) -> None:
    await full.call("send_message", chat_id=FORUM_ID, text="ответ в теме", thread_id=501, reply_to=502)
    await full.call("send_message", chat_id=BLOG_ID, text="ответ на коммент", thread_id=801, reply_to=902)
    sends = [(kw["peer"], kw["reply_to"]) for name, kw in full.client.calls if name == "send_message"]
    assert sends == [(FORUM_ID, 502), (GROUP_ID, 902)]


@pytest.fixture
def threads(full: Harness) -> Harness:
    full.client.chats[FORUM_ID].messages += [
        make_message(FORUM, 1, action=types.MessageActionChannelCreate(title="Forum")),
        make_message(FORUM, 504, "ответ в теме", sender=ALICE, minutes=6, reply_to=topic_header(501, reply_to=502)),
        make_message(FORUM, 505, "в общей теме", sender=ALICE, minutes=6),
        make_message(FORUM, 506, "ответ в общей теме", sender=ALICE, minutes=6, reply_to=505),
    ]
    nested = types.MessageReplyHeader(reply_to_msg_id=902, reply_to_top_id=901)
    full.client.chats[GROUP_ID].messages += [
        make_message(GROUP, 904, "ответ на коммент", sender=ALICE, minutes=34, reply_to=nested),
        make_message(GROUP, 907, "без ветки", sender=ALICE, minutes=35),
        make_message(GROUP, 908, "другая ветка", sender=ALICE, minutes=36, reply_to=907),
    ]
    full.client.chats[DEV_ID].messages.append(make_message(DEV, 106, "ответ", sender=ALICE, minutes=15, reply_to=101))
    return full


@pytest.mark.parametrize(
    ("chat_id", "thread_id", "reply_to"),
    [
        (FORUM_ID, 501, 501),
        (FORUM_ID, 501, 503),
        (FORUM_ID, 501, 504),
        (FORUM_ID, 1, 1),
        (FORUM_ID, 1, 505),
        (FORUM_ID, 1, 506),
        (BLOG_ID, 801, 901),
        (BLOG_ID, 801, 903),
        (BLOG_ID, 801, 904),
        (DEV_ID, 101, 101),
        (DEV_ID, 101, 106),
    ],
)
async def test_send_reply_from_the_same_thread_is_sent(
    threads: Harness, chat_id: int, thread_id: int, reply_to: int
) -> None:
    await threads.call("send_message", chat_id=chat_id, text="ок", thread_id=thread_id, reply_to=reply_to)
    assert [kw["reply_to"] for name, kw in threads.client.calls if name == "send_message"] == [reply_to]


@pytest.mark.parametrize(
    ("chat_id", "thread_id", "reply_to", "error"),
    [
        (FORUM_ID, 501, 511, "Сообщение 511 не из ветки thread_id=501"),
        (FORUM_ID, 501, 510, "Сообщение 510 не из ветки thread_id=501"),
        (FORUM_ID, 501, 505, "Сообщение 505 не из ветки thread_id=501"),
        (FORUM_ID, 1, 502, "Сообщение 502 не из ветки thread_id=1"),
        (FORUM_ID, 501, 999, "не найдено"),
        (BLOG_ID, 801, 907, "Сообщение 907 не из ветки thread_id=801"),
        (BLOG_ID, 801, 908, "Сообщение 908 не из ветки thread_id=801"),
        (BLOG_ID, 801, 999, "не найдено"),
        (DEV_ID, 101, 103, "Сообщение 103 не из ветки thread_id=101"),
    ],
)
async def test_send_reply_from_another_thread_is_refused(
    threads: Harness, chat_id: int, thread_id: int, reply_to: int, error: str
) -> None:
    with pytest.raises(ToolError, match=error):
        await threads.call("send_message", chat_id=chat_id, text="ок", thread_id=thread_id, reply_to=reply_to)
    assert threads.client.write_calls() == []


async def test_send_comment_links_to_the_channel_post(full: Harness) -> None:
    data = await full.call("send_message", chat_id=BLOG_ID, text="коммент", thread_id=801)
    assert data["sent"]["id"] == 906
    assert data["sent"]["link"] == "https://t.me/c/80/801?comment=906"


async def test_send_into_forum_topic_links_to_topic(full: Harness) -> None:
    topic = await full.call("send_message", chat_id=FORUM_ID, text="в тему", thread_id=501)
    general = await full.call("send_message", chat_id=FORUM_ID, text="в общую", thread_id=1)
    assert topic["sent"]["link"] == "https://t.me/c/50/501/512"
    assert general["sent"]["link"] == "https://t.me/c/50/513"
    assert "post_id" not in topic


async def test_send_without_returned_message_asks_to_check_before_retry(
    full: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = full.client.send_message

    async def unconfirmed(*args: Any, **kwargs: Any) -> None:
        await send(*args, **kwargs)

    monkeypatch.setattr(full.client, "send_message", unconfirmed)
    with pytest.raises(ToolError, match="проверьте get_messages"):
        await full.call("send_message", chat_id=ALICE_ID, text="ок")
    assert full.client.write_calls() == ["send_message"]


async def send_error(harness: Harness) -> str:
    async with asyncio.timeout(5):
        with pytest.raises(ToolError) as caught:
            await harness.call("send_message", chat_id=ALICE_ID, text="ок")
    return str(caught.value).removeprefix("Error executing tool send_message: ")


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ConnectionError(), "Связь с Telegram прервалась"),
        (errors.AuthKeyNotFound(), "Связь с Telegram прервалась"),
        (ValueError("Request was unsuccessful 5 time(s)"), "Сбой на стороне Telegram"),
    ],
    ids=["connection_lost", "auth_key_not_found", "telegram_server_error"],
)
async def test_send_failure_after_request_says_it_may_have_gone(error: Exception, reason: str) -> None:
    client = FakeTelegramClient()
    client.op_errors["send_message"] = error
    assert await send_error(make_harness(client)) == f"{reason}: {MAY_HAVE_GONE}"
    assert client.write_calls() == ["send_message"]


@pytest.mark.parametrize(
    ("timeouts", "reason"),
    [
        ({"request_timeout": 0.05}, "Telegram не ответил за 0.05 с"),
        ({"tool_timeout": 0.05}, "Вызов не уложился в TOOL_TIMEOUT=0.05 с"),
    ],
    ids=["request_timeout", "tool_deadline"],
)
async def test_send_timeout_after_request_says_it_may_still_arrive(timeouts: dict[str, float], reason: str) -> None:
    client = FakeTelegramClient()
    client.hang.add("send_message")
    harness = make_harness(client, **timeouts)
    assert await send_error(harness) == f"{reason}: {MAY_HAVE_GONE}. Оно может появиться и позже"
    assert client.write_calls() == ["send_message"]
    assert client.forbidden_calls() == []


def type_not_found() -> Exception:
    return errors.TypeNotFoundError(0x12345678, b"secret text")


@pytest.mark.parametrize(
    "error",
    [
        type_not_found(),
        asyncio.IncompleteReadError(b"", 4),
        errors.BadMessageError(None, 32),
        errors.SecurityError("Server replied with a wrong session ID"),
        ValueError("Could not find the message"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_send_unexpected_failure_after_request_says_it_may_have_gone(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeTelegramClient()
    client.op_errors["send_message"] = error
    harness = make_harness(client)
    with caplog.at_level("INFO"):
        assert await send_error(harness) == f"Telegram не подтвердил отправку: {MAY_HAVE_GONE}"
    assert client.write_calls() == ["send_message"]
    assert type(error).__name__ in caplog.text
    assert "secret text" not in caplog.text
    assert "replied with a wrong" not in caplog.text


async def test_send_refused_by_telegram_did_not_go() -> None:
    client = FakeTelegramClient()
    client.op_errors["send_message"] = errors.ChatWriteForbiddenError(request=None)
    assert await send_error(make_harness(client)) == "Telegram вернул ошибку ChatWriteForbiddenError"


async def test_unexpected_failure_before_the_send_request_is_an_internal_error() -> None:
    client = FakeTelegramClient()
    client.op_errors["get_input_entity"] = type_not_found()
    harness = make_harness(client)
    with pytest.raises(ToolError, match="Внутренняя ошибка сервера"):
        await harness.call("send_message", chat_id=ALICE_ID, text="[Alice](tg://user?id=10)")
    assert client.write_calls() == []


async def test_edit_unexpected_failure_stays_an_internal_error(full: Harness) -> None:
    full.client.op_errors["edit_message"] = type_not_found()
    with pytest.raises(ToolError, match="Внутренняя ошибка сервера"):
        await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="ок")


async def test_send_in_flight_when_session_is_invalidated_may_have_gone() -> None:
    client = FakeTelegramClient()
    client.hang.add("send_message")
    client.op_errors["iter_dialogs"] = errors.AuthKeyDuplicatedError(request=None)
    harness = make_harness(client)
    sending = asyncio.create_task(send_error(harness))
    while not client.pending:
        await asyncio.sleep(0)
    with pytest.raises(ToolError, match="login.py"):
        await harness.call("list_dialogs")
    assert await sending == (
        "Сессия Telegram недействительна: запустите login.py. "
        "Сообщение могло уйти: после входа проверьте get_messages перед повтором"
    )
    assert client.write_calls() == ["send_message"]


async def test_send_rejected_for_invalid_session_did_not_go() -> None:
    client = FakeTelegramClient()
    client.op_errors["send_message"] = errors.AuthKeyUnregisteredError(request=None)
    harness = make_harness(client)
    assert await send_error(harness) == "Сессия Telegram недействительна: запустите login.py"
    assert client.write_calls() == ["send_message"]


async def test_send_deadline_before_send_keeps_retry_wording() -> None:
    harness = make_harness(tool_timeout=0.05)
    harness.client.hang.add("get_entity")
    assert await send_error(harness) == (
        "Вызов не уложился в TOOL_TIMEOUT=0.05 с: Telegram отвечает медленно, повторите позже"
    )
    assert harness.client.write_calls() == []


@pytest.mark.parametrize(
    ("hangs", "message"),
    [
        (False, "Нет связи с Telegram, повторите позже"),
        (True, "Вызов не уложился в TOOL_TIMEOUT=0.2 с: Telegram отвечает медленно, повторите позже"),
    ],
    ids=["connect_error", "connect_hangs"],
)
async def test_send_reconnect_failure_before_request_keeps_retry_wording(
    monkeypatch: pytest.MonkeyPatch, hangs: bool, message: str
) -> None:
    harness = make_harness(tool_timeout=0.2)
    resolve = harness.gateway.resolve

    async def resolve_then_disconnect(chat_id: int) -> Any:
        entity = await resolve(chat_id)
        harness.client.connected = False
        harness.client.connect_hangs = hangs
        harness.client.connect_error = ConnectionError()
        return entity

    monkeypatch.setattr(harness.gateway, "resolve", resolve_then_disconnect)
    assert await send_error(harness) == message
    assert harness.client.write_calls() == []


async def test_send_refused_by_flood_wait_then_disconnected_is_safe_to_retry() -> None:
    client = FakeTelegramClient()
    client.connected = True
    client.flood["send_message"] = [3]

    async def disconnect(seconds: float) -> None:
        client.connected = False
        client.connect_error = ConnectionError()

    gateway = TelegramGateway(client, allowed_chats=None, flood_wait_max=60, sleep=disconnect)
    with pytest.raises(TelegramUnavailable):
        await gateway.send(ALICE, "ок", [])
    assert client.write_calls() == ["send_message"]


async def test_send_description_warns_against_blind_retry(full: Harness) -> None:
    tools = {t.name: t for t in await full.mcp.list_tools()}
    assert "могло уйти" in tools["send_message"].description
    assert "get_messages" in tools["send_message"].description


@pytest.mark.parametrize("text", ["", "   ", "**  **", "я" * 4097])
async def test_send_rejects_empty_and_too_long_text(full: Harness, text: str) -> None:
    with pytest.raises(ToolError):
        await full.call("send_message", chat_id=ALICE_ID, text=text)
    assert full.client.write_calls() == []


async def test_send_rejects_too_long_text_with_a_hint(full: Harness) -> None:
    with pytest.raises(ToolError, match="разбейте на несколько сообщений"):
        await full.call("send_message", chat_id=ALICE_ID, text="я" * 4097, format="plain")
    assert full.client.calls == []


async def test_send_accepts_exactly_4096_chars(full: Harness) -> None:
    assert (await full.call("send_message", chat_id=ALICE_ID, text="я" * 4096))["sent"]["id"] == 6


async def test_send_limit_counts_text_after_markdown(full: Harness) -> None:
    await full.call("send_message", chat_id=ALICE_ID, text="**" + "я" * 4096 + "**")
    assert len(full.client.chats[ALICE_ID].messages[-1].message) == 4096


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"chat_id": ALICE_ID, "reply_to": 0}, "reply_to"),
        ({"chat_id": ALICE_ID, "reply_to": 2**31}, "reply_to"),
        ({"chat_id": FORUM_ID, "thread_id": -1}, "thread_id"),
        ({"chat_id": ALICE_ID, "thread_id": 5}, "thread_id"),
        ({"chat_id": FAMILY_ID, "thread_id": 5}, "thread_id"),
        ({"chat_id": BLOG_ID, "thread_id": 802}, "обсуждени"),
    ],
)
async def test_send_rejects_bad_reply_or_thread_without_writing(
    full: Harness, args: dict[str, Any], error: str
) -> None:
    with pytest.raises(ToolError, match=error):
        await full.call("send_message", text="текст", **args)
    assert full.client.write_calls() == []


async def test_save_draft_stores_text_without_sending(full: Harness) -> None:
    data = await full.call("save_draft", chat_id=ALICE_ID, text="**черновик**", reply_to=3)
    assert full.client.drafts[ALICE_ID][0] == "черновик"
    assert full.client.drafts[ALICE_ID][2] == 3
    assert data["draft"] == {"text_length": 8, "reply_to": 3}
    assert "send_message" not in full.client.call_names()


async def test_save_draft_with_empty_text_clears(full: Harness) -> None:
    await full.call("save_draft", chat_id=ALICE_ID, text="x")
    assert (await full.call("save_draft", chat_id=ALICE_ID, text=""))["cleared"] is True
    assert ALICE_ID not in full.client.drafts


async def test_save_draft_rejects_too_long_text(full: Harness) -> None:
    with pytest.raises(ToolError, match="4096"):
        await full.call("save_draft", chat_id=ALICE_ID, text="я" * 4097)


async def test_save_draft_markdown_becomes_entities(full: Harness) -> None:
    data = await full.call("save_draft", chat_id=DEV_ID, text="**важно** [тут](https://e.x)")
    text, entities, reply_to = full.client.drafts[DEV_ID]
    assert (text, reply_to) == ("важно тут", None)
    assert [type(e).__name__ for e in entities] == ["MessageEntityBold", "MessageEntityTextUrl"]
    assert data == {"chat": data["chat"], "draft": {"text_length": 9}}
    assert data["chat"]["id"] == DEV_ID


async def test_save_draft_plain_keeps_literal_delimiters(full: Harness) -> None:
    await full.call("save_draft", chat_id=ALICE_ID, text="**не жирный**", format="plain")
    assert full.client.drafts[ALICE_ID] == ("**не жирный**", [], None)
    assert full.client.requests[-1].entities is None


@pytest.mark.parametrize("text", ["", "   ", "**  **"])
async def test_save_draft_blank_text_clears_without_reply(full: Harness, text: str) -> None:
    await full.call("save_draft", chat_id=ALICE_ID, text="старый", reply_to=3)
    data = await full.call("save_draft", chat_id=ALICE_ID, text=text, reply_to=3)
    assert data == {"chat": data["chat"], "cleared": True}
    request = full.client.requests[-1]
    assert (request.message, request.entities, request.reply_to) == ("", None, None)
    assert ALICE_ID not in full.client.drafts


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"text": "я" * 4097, "format": "plain"}, "4096"),
        ({"text": "черновик", "reply_to": 0}, "reply_to"),
        ({"text": "черновик", "reply_to": 2**31}, "reply_to"),
    ],
)
async def test_save_draft_rejects_bad_arguments_without_telegram(
    full: Harness, args: dict[str, Any], error: str
) -> None:
    with pytest.raises(ToolError, match=error):
        await full.call("save_draft", chat_id=ALICE_ID, **args)
    assert full.client.calls == []


@pytest.mark.parametrize(
    ("message", "chat", "reason"),
    [
        (make_message(ALICE, 1, "x", sender=ME, out=True), ALICE, None),
        (make_message(ME, 1, "заметка", sender=ME, out=True), ME, None),
        (make_message(ALICE, 1, "x", sender=ALICE), ALICE, "чужое сообщение"),
        (make_message(ALICE, 1, "x", sender=ME, out=True, fwd_from=FWD), ALICE, "пересланное сообщение"),
        (make_message(DEV, 1, action=types.MessageActionChatAddUser(users=[1])), DEV, "служебное сообщение"),
        (make_message(OWNED, 1, "пост", sender=OWNED), OWNED, None),
        (make_message(ADMIN, 1, "пост другого админа", sender=ADMIN), ADMIN, None),
        (make_message(POSTER, 1, "чужой пост", sender=POSTER), POSTER, "чужое сообщение"),
        (make_message(OWNED, 1, "репост", sender=OWNED, fwd_from=FWD), OWNED, "пересланное сообщение"),
        (make_message(MY_GROUP, 1, "участник", sender=ALICE), MY_GROUP, "чужое сообщение"),
    ],
)
def test_own_message_reason(message: Any, chat: Any, reason: str | None) -> None:
    assert own_message_reason(message, chat) == reason


async def test_edit_own_message_keeps_formatting(full: Harness) -> None:
    data = await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="как **дела**?")
    edited = next(m for m in full.client.chats[ALICE_ID].messages if m.id == 2)
    assert edited.message == "как дела?"
    assert [type(e).__name__ for e in edited.entities] == ["MessageEntityBold"]
    assert data["edited"]["id"] == 2


async def test_edit_plain_keeps_literal_delimiters(full: Harness) -> None:
    await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="**не жирный**", format="plain")
    edited = next(m for m in full.client.chats[ALICE_ID].messages if m.id == 2)
    assert (edited.message, edited.entities or []) == ("**не жирный**", [])


async def test_edit_does_not_add_a_link_preview_the_original_had_no(full: Harness) -> None:
    data = await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="см. https://example.com/")
    edited = next(m for m in full.client.chats[ALICE_ID].messages if m.id == 2)
    assert edited.message == "см. https://example.com/"
    assert edited.media is None
    assert data["edited"]["id"] == 2


async def test_edit_keeps_the_link_preview_of_the_original(full: Harness) -> None:
    preview = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=5, url="https://e.x/a"))
    chat = full.client.chats[ALICE_ID]
    chat.messages.append(make_message(ALICE, 6, "https://e.x/a", sender=ME, minutes=6, out=True, media=preview))
    await full.call("edit_message", chat_id=ALICE_ID, message_id=6, text="https://e.x/b")
    edited = next(m for m in chat.messages if m.id == 6)
    assert isinstance(edited.media, types.MessageMediaWebPage)
    assert edited.media.webpage.url == "https://e.x/b"


async def test_edit_foreign_message_is_refused_before_telegram(full: Harness) -> None:
    with pytest.raises(ToolError, match="нельзя изменить.*чужое"):
        await full.call("edit_message", chat_id=ALICE_ID, message_id=3, text="x")
    assert full.client.write_calls() == []


async def test_edit_missing_message_is_a_clear_error(full: Harness) -> None:
    with pytest.raises(ToolError, match="не найдено"):
        await full.call("edit_message", chat_id=ALICE_ID, message_id=999, text="x")


async def test_edit_time_limit_is_reported_with_telegram_code(full: Harness) -> None:
    full.client.op_errors["edit_message"] = errors.MessageEditTimeExpiredError(request=None)
    with pytest.raises(ToolError, match="MessageEditTimeExpiredError"):
        await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="x")


async def test_edit_checks_and_edits_the_same_message_of_the_same_chat(full: Harness) -> None:
    await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="ок")
    calls = [(name, kw) for name, kw in full.client.calls if name in ("get_messages", "edit_message")]
    assert calls == [
        ("get_messages", {"peer": ALICE_ID, "ids": 2}),
        ("edit_message", {"peer": ALICE_ID, "msg_id": 2, "text": "ок"}),
    ]


async def test_edit_post_in_own_channel() -> None:
    post = make_message(OWNED, 7, "пост", sender=OWNED)
    harness = make_harness(FakeTelegramClient([FakeChat(OWNED, [post])]))
    data = await harness.call("edit_message", chat_id=OWNED_ID, message_id=7, text="новый пост")
    assert post.message == "новый пост"
    assert data["edited"] == {"id": 7, "date": post.date.isoformat(), "link": "https://t.me/c/90/7"}
    assert data["chat"]["id"] == OWNED_ID


async def test_edit_without_returned_message_reports_the_checked_one(
    full: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit = full.client.edit_message

    async def unconfirmed(*args: Any, **kwargs: Any) -> None:
        await edit(*args, **kwargs)

    monkeypatch.setattr(full.client, "edit_message", unconfirmed)
    data = await full.call("edit_message", chat_id=ALICE_ID, message_id=2, text="ок")
    assert data["edited"] == {"id": 2, "date": (BASE + timedelta(minutes=2)).isoformat()}


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"message_id": 2, "text": ""}, "пуст"),
        ({"message_id": 2, "text": "**  **"}, "пуст"),
        ({"message_id": 2, "text": "я" * 4097}, "4096"),
        ({"message_id": 0, "text": "x"}, "message_id"),
    ],
)
async def test_edit_rejects_bad_arguments_without_telegram(full: Harness, args: dict[str, Any], error: str) -> None:
    with pytest.raises(ToolError, match=error):
        await full.call("edit_message", chat_id=ALICE_ID, **args)
    assert full.client.calls == []


MENTIONS = "[Alice](tg://user?id=10), [кто-то](tg://user?id=999), [ник](@nobody) и [сайт](https://e.x)"


def stored(harness: Harness, tool: str) -> tuple[str, list[Any]]:
    if tool == "save_draft":
        text, entities, _ = harness.client.drafts[ALICE_ID]
        return text, entities
    messages = harness.client.chats[ALICE_ID].messages
    message = messages[-1] if tool == "send_message" else next(m for m in messages if m.id == 2)
    return message.message, message.entities


@pytest.mark.parametrize("tool", ["send_message", "save_draft", "edit_message"])
async def test_user_link_becomes_mention_and_unresolved_one_is_dropped(full: Harness, tool: str) -> None:
    extra = {"message_id": 2} if tool == "edit_message" else {}
    await full.call(tool, chat_id=ALICE_ID, text=MENTIONS, **extra)
    text, entities = stored(full, tool)
    assert text == "Alice, кто-то, ник и сайт"
    mention, link = entities
    assert mention == types.InputMessageEntityMentionName(0, 5, types.InputUser(10, 101))
    assert link == types.MessageEntityTextUrl(21, 4, "https://e.x")
    lookups = [kw["peer"] for name, kw in full.client.calls if name == "get_input_entity"]
    assert sorted(lookups, key=str) == sorted([10, 999, "@nobody"], key=str)
    assert full.client.forbidden_calls() == []


@pytest.mark.parametrize("fmt", ["markdown", "plain"])
async def test_edit_refuses_formatting_markdown_would_lose(fmt: str) -> None:
    entities = [
        types.MessageEntitySpoiler(0, 6),
        types.MessageEntityBold(7, 1),
        types.MessageEntityBlockquote(9, 6),
        types.MessageEntitySpoiler(16, 1),
    ]
    secret = make_message(ALICE, 1, "секрет и цитата x", sender=ME, out=True, entities=entities)
    harness = make_harness(FakeTelegramClient([FakeChat(ALICE, [secret])]))
    with pytest.raises(ToolError, match=r"Сообщение 1 нельзя изменить.*\(спойлер, цитата\)"):
        await harness.call("edit_message", chat_id=ALICE_ID, message_id=1, text="секрет и цитата y", format=fmt)
    assert harness.client.write_calls() == []
    assert (secret.message, secret.entities) == ("секрет и цитата x", entities)


WIKI = "https://ru.wikipedia.org/wiki/Python_(язык)"


def own_chat(text: str, entities: list[Any]) -> Harness:
    message = make_message(ALICE, 1, text, sender=ME, out=True, entities=entities)
    return make_harness(FakeTelegramClient([FakeChat(ALICE, [message])]))


async def shown_text(harness: Harness) -> str:
    return (await harness.call("get_messages", chat_id=ALICE_ID))["messages"][0]["text"]


PLAIN_HINT = 'передайте текст с format="plain"'
CLIENT_HINT = "измените его в клиенте Telegram"


@pytest.mark.parametrize(
    ("text", "entities", "hint"),
    [
        ("Правь __init__.py", [], PLAIN_HINT),
        ("https://ex.com/a__b__c", [types.MessageEntityUrl(0, 22)], PLAIN_HINT),
        ("пример: [a](https://e.x)", [], PLAIN_HINT),
        ("[BUG-1] починил", [types.MessageEntityTextUrl(0, 15, "https://e.x")], CLIENT_HINT),
        (
            "статья",
            [types.MessageEntityTextUrl(0, 6, "https://e.x"), types.MessageEntityBold(0, 6)],
            CLIENT_HINT,
        ),
        ("статья", [types.MessageEntityTextUrl(0, 6, "https://e.x/a)b")], CLIENT_HINT),
        ("a**b", [types.MessageEntityCode(0, 1), types.MessageEntityBold(3, 1)], CLIENT_HINT),
    ],
    ids=[
        "literal_underscores",
        "underscores_in_url",
        "literal_link",
        "brackets_in_link_text",
        "bold_inside_link",
        "closing_parenthesis_in_url",
        "literal_asterisks_before_bold",
    ],
)
async def test_edit_refuses_text_that_markdown_reads_differently(text: str, entities: list[Any], hint: str) -> None:
    harness = own_chat(text, entities)
    with pytest.raises(ToolError, match=f"Сообщение 1 нельзя изменить.*{hint}"):
        await harness.call("edit_message", chat_id=ALICE_ID, message_id=1, text=await shown_text(harness))
    assert harness.client.write_calls() == []
    message = harness.client.chats[ALICE_ID].messages[0]
    assert (message.message, message.entities) == (text, entities)


async def test_edit_plain_changes_text_that_markdown_reads_differently() -> None:
    harness = own_chat("Правь __init__.py", [])
    await harness.call("edit_message", chat_id=ALICE_ID, message_id=1, text="Правь __main__.py", format="plain")
    message = harness.client.chats[ALICE_ID].messages[0]
    assert (message.message, message.entities) == ("Правь __main__.py", [])


@pytest.mark.parametrize(
    ("text", "entities"),
    [
        ("статья тут", [types.MessageEntityTextUrl(0, 6, WIKI)]),
        ("статья", [types.MessageEntityTextUrl(0, 6, "https://e.x/a(b")]),
        ("Alice", [types.MessageEntityMentionName(0, 5, ALICE.id)]),
        (
            "@nick #tag $USD /go a@b.cd https://e.x",
            [
                types.MessageEntityMention(0, 5),
                types.MessageEntityHashtag(6, 4),
                types.MessageEntityCashtag(11, 4),
                types.MessageEntityBotCommand(16, 3),
                types.MessageEntityEmail(20, 6),
                types.MessageEntityUrl(27, 11),
            ],
        ),
        ("  жирный \n", [types.MessageEntityBold(1, 9)]),
        ("abcdef", [types.MessageEntityBold(0, 3), types.MessageEntityBold(3, 3)]),
        ("abcdef", [types.MessageEntityItalic(2, 2), types.MessageEntityBold(0, 6)]),
        ("abcdef", [types.MessageEntityBold(0, 6), types.MessageEntityItalic(0, 6)]),
        ("abcdef", [types.MessageEntityBold(0, 4), types.MessageEntityItalic(2, 4)]),
        ("статья", [types.MessageEntityBold(0, 6), types.MessageEntityTextUrl(0, 6, "https://e.x")]),
        ("😀 x = a**b", [types.MessageEntityCode(3, 8), types.MessageEntityBold(0, 2)]),
    ],
    ids=[
        "parentheses_in_url",
        "unbalanced_parenthesis_in_url",
        "mention_by_name",
        "detected_by_telegram",
        "trimmed_whitespace",
        "adjacent",
        "nested_listed_first",
        "same_span",
        "overlapping",
        "bold_around_link",
        "code_after_emoji",
    ],
)
async def test_edit_accepts_text_that_markdown_gives_back(text: str, entities: list[Any]) -> None:
    harness = own_chat(text, entities)
    await harness.call("edit_message", chat_id=ALICE_ID, message_id=1, text=await shown_text(harness))
    assert harness.client.write_calls() == ["edit_message"]
    message = harness.client.chats[ALICE_ID].messages[0]
    assert message.message == text.strip()
    urls = [e.url for e in entities if isinstance(e, types.MessageEntityTextUrl)]
    assert [e.url for e in message.entities if isinstance(e, types.MessageEntityTextUrl)] == urls


@pytest.mark.parametrize("tool", ["send_message", "save_draft", "edit_message"])
@pytest.mark.parametrize(
    "url",
    [WIKI, "https://a/b_(c)", "https://a/(b)/c_(d_(e))?x=(1)", "https://a/b(c"],
    ids=["wiki", "at_the_end", "nested", "unbalanced"],
)
async def test_link_with_parentheses_survives(full: Harness, tool: str, url: str) -> None:
    extra = {"message_id": 2} if tool == "edit_message" else {}
    await full.call(tool, chat_id=ALICE_ID, text=f"([x]({url}) и [y](https://e.x)) (z)", **extra)
    text, entities = stored(full, tool)
    assert text == "(x и y) (z)"
    assert [e.url for e in entities] == [url, "https://e.x"]


async def test_edit_refuses_message_whose_text_was_seen_truncated() -> None:
    bold = types.MessageEntityBold(offset=0, length=98)
    long = make_message(ALICE, 1, "я" * 98, sender=ME, out=True, entities=[bold])
    exact = make_message(ALICE, 2, "я" * 100, sender=ME, out=True)
    harness = make_harness(FakeTelegramClient([FakeChat(ALICE, [long, exact])]), MAX_TEXT_CHARS=100)
    with pytest.raises(ToolError, match="MAX_TEXT_CHARS=100.*обрезанным"):
        await harness.call("edit_message", chat_id=ALICE_ID, message_id=1, text="x")
    assert "edit_message" not in harness.client.call_names()
    assert long.message == "я" * 98
    await harness.call("edit_message", chat_id=ALICE_ID, message_id=2, text="x")
    assert harness.client.write_calls() == ["edit_message"]


async def test_delete_only_own_and_report_skipped_once(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2, 3, 999, 2, 3])
    assert data["deleted"] == [{"id": 2, "date": "2026-12-01T12:02:00+00:00"}]
    assert data["skipped"] == [{"id": 3, "reason": "чужое сообщение"}, {"id": 999, "reason": "не найдено"}]
    assert ("delete_messages", {"peer": ALICE_ID, "ids": [2], "revoke": True}) in full.client.calls
    assert [m.id for m in full.client.chats[ALICE_ID].messages] == [1, 3, 4, 5]


async def test_delete_nothing_own_does_not_call_telegram_delete(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[1, 3])
    assert data["deleted"] == []
    assert [s["id"] for s in data["skipped"]] == [1, 3]
    assert full.client.write_calls() == []


async def test_delete_repeated_foreign_ids_are_fetched_and_skipped_once(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[1, 3, 1, 999, 3])
    assert data["skipped"] == [
        {"id": 1, "reason": "чужое сообщение"},
        {"id": 3, "reason": "чужое сообщение"},
        {"id": 999, "reason": "не найдено"},
    ]
    assert [kw["ids"] for name, kw in full.client.calls if name == "get_messages"] == [[1, 3, 999]]
    assert full.client.write_calls() == []


async def test_delete_for_me_only(full: Harness) -> None:
    await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2], for_everyone=False)
    assert full.client.calls[-1] == ("delete_messages", {"peer": ALICE_ID, "ids": [2], "revoke": False})


async def test_delete_response_has_chat_and_for_everyone(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2], for_everyone=False)
    assert data["chat"]["id"] == ALICE_ID
    assert data["for_everyone"] is False
    assert data["skipped"] == []


async def test_delete_old_own_message_has_no_age_limit() -> None:
    old = make_message(ALICE, 1, "старое", sender=ME, out=True, minutes=-400 * 24 * 60)
    h = make_harness(FakeTelegramClient([FakeChat(ALICE, [old])]))
    data = await h.call("delete_messages", chat_id=ALICE_ID, message_ids=[1])
    assert [d["id"] for d in data["deleted"]] == [1]


async def test_delete_result_has_link_where_telegram_gives_one() -> None:
    h = make_harness(FakeTelegramClient([FakeChat(OWNED, [make_message(OWNED, 1, "пост", sender=OWNED)])]))
    data = await h.call("delete_messages", chat_id=OWNED_ID, message_ids=[1])
    assert data["deleted"] == [{"id": 1, "date": "2026-12-01T12:00:00+00:00", "link": "https://t.me/c/90/1"}]


async def test_delete_reports_messages_telegram_did_not_delete(full: Harness) -> None:
    extra = make_message(ALICE, 6, "ещё моё", sender=ME, out=True, minutes=6)
    full.client.chats[ALICE_ID].messages.append(extra)
    full.client.undeletable = {2}
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2, 6])
    assert [d["id"] for d in data["deleted"]] == [6]
    assert data["skipped"] == [{"id": 2, "reason": "Telegram не удалил"}]
    assert full.client.call_names().count("get_messages") == 2


async def test_delete_skipped_keeps_input_order_across_reasons(full: Harness) -> None:
    extra = make_message(ALICE, 6, "ещё моё", sender=ME, out=True, minutes=6)
    full.client.chats[ALICE_ID].messages.append(extra)
    full.client.undeletable = {2}
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2, 3, 6])
    assert data["skipped"] == [{"id": 2, "reason": "Telegram не удалил"}, {"id": 3, "reason": "чужое сообщение"}]
    assert [d["id"] for d in data["deleted"]] == [6]


async def test_delete_confirmed_by_pts_count_does_not_reread(full: Harness) -> None:
    await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[2])
    assert full.client.call_names().count("get_messages") == 1


async def test_delete_id_from_another_private_chat_is_not_found_and_survives(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=[401])
    assert data["deleted"] == []
    assert data["skipped"] == [{"id": 401, "reason": "не найдено"}]
    assert full.client.write_calls() == []
    assert [m.id for m in full.client.chats[BOT_ID].messages] == [401]


@pytest.mark.parametrize("ids", [[], list(range(1, 102)), [0], [-5], [2, 2**31]])
async def test_delete_validates_ids(full: Harness, ids: list[int]) -> None:
    with pytest.raises(ToolError, match="message_ids"):
        await full.call("delete_messages", chat_id=ALICE_ID, message_ids=ids)
    assert full.client.calls == []


async def test_delete_accepts_exactly_100_ids(full: Harness) -> None:
    data = await full.call("delete_messages", chat_id=ALICE_ID, message_ids=list(range(1, 101)))
    assert [d["id"] for d in data["deleted"]] == [2]
    assert len(data["skipped"]) == 99
