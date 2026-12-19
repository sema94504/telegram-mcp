from typing import Any

import pytest
from conftest import (
    ALICE_ID,
    ALLOWED_WRITES,
    BLOG_ID,
    DEV_ID,
    FAMILY_ID,
    FORUM_ID,
    GROUP_ID,
    FakeTelegramClient,
    Harness,
    default_chats,
    discussion_chats,
    forum_chat,
    make_harness,
    make_pdf,
)
from mcp.server.mcpserver.exceptions import ToolError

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
]
WRITE_TOOL_CALLS = [
    ("send_message", {"chat_id": ALICE_ID, "text": "ок"}),
    ("save_draft", {"chat_id": ALICE_ID, "text": "ок"}),
]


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
