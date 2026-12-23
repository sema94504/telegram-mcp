import asyncio
from typing import Any

import pytest
from conftest import (
    ALICE_ID,
    BLOG_ID,
    DEV_ID,
    FAMILY_ID,
    GROUP_ID,
    NEWS_ID,
    FakeTelegramClient,
    Harness,
    default_chats,
    discussion_chats,
    make_harness,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors

from tg_mcp.limits import encode_cursor

ALLOWED = f"{ALICE_ID},{DEV_ID}"


@pytest.fixture
def limited() -> Harness:
    return make_harness(ALLOWED_CHATS=ALLOWED)


async def test_list_dialogs_shows_only_allowed(limited: Harness) -> None:
    data = await limited.call("list_dialogs")
    assert {d["id"] for d in data["dialogs"]} == {ALICE_ID, DEV_ID}
    unread = await limited.call("list_dialogs", unread_only=True)
    assert {d["id"] for d in unread["dialogs"]} == {ALICE_ID, DEV_ID}


async def test_list_dialogs_query_and_cursor_stay_within_allowed(limited: Harness) -> None:
    assert (await limited.call("list_dialogs", query="news"))["dialogs"] == []
    first = await limited.call("list_dialogs", limit=1)
    second = await limited.call("list_dialogs", limit=1, cursor=first["next_cursor"])
    assert [d["id"] for d in first["dialogs"] + second["dialogs"]] == [DEV_ID, ALICE_ID]
    assert second["next_cursor"] is None
    calls = len(limited.client.calls)
    with pytest.raises(ToolError, match="cursor"):
        await limited.call("list_dialogs", cursor=encode_cursor(NEWS_ID))
    assert len(limited.client.calls) == calls


@pytest.mark.parametrize(
    ("tool", "extra_args"),
    [
        ("get_messages", {}),
        ("get_chat_info", {}),
        ("list_topics", {}),
        ("get_media", {"message_id": 1}),
        ("get_file_link", {"message_id": 1}),
        ("send_message", {"text": "привет"}),
        ("save_draft", {"text": "привет"}),
        ("edit_message", {"message_id": 1, "text": "привет"}),
        ("delete_messages", {"message_ids": [1]}),
    ],
)
async def test_chat_tools_refuse_foreign_chat_without_touching_telegram(
    limited: Harness, tool: str, extra_args: dict[str, Any]
) -> None:
    with pytest.raises(ToolError, match="ALLOWED_CHATS"):
        await limited.call(tool, chat_id=NEWS_ID, **extra_args)
    assert limited.client.calls == []


async def test_chat_tools_work_for_allowed_chat(limited: Harness) -> None:
    messages = await limited.call("get_messages", chat_id=DEV_ID, limit=1)
    assert messages["chat"]["id"] == DEV_ID
    info = await limited.call("get_chat_info", chat_id=ALICE_ID)
    assert info["chat"]["id"] == ALICE_ID


async def test_search_in_foreign_chat_is_refused(limited: Harness) -> None:
    with pytest.raises(ToolError, match="ALLOWED_CHATS"):
        await limited.call("search_messages", query="news", chat_id=NEWS_ID)


async def test_search_without_chat_searches_each_allowed_chat_not_globally(limited: Harness) -> None:
    data = await limited.call("search_messages", query="deploy")
    assert data["scope"] == "allowed_chats"
    assert {m["chat"]["id"] for m in data["messages"]} == {DEV_ID}
    searched = [kw["peer"] for name, kw in limited.client.calls if name == "iter_messages"]
    assert sorted(searched) == sorted([ALICE_ID, DEV_ID])
    assert None not in searched


async def test_search_filters_apply_to_each_allowed_chat() -> None:
    harness = make_harness(ALLOWED_CHATS=f"{ALICE_ID},{DEV_ID}")
    data = await harness.call("search_messages", from_user="me")
    assert data["scope"] == "allowed_chats"
    assert [m["id"] for m in data["messages"]] == [2]


async def test_search_reports_allowed_chats_that_are_not_found() -> None:
    harness = make_harness(ALLOWED_CHATS=f"{DEV_ID},777")
    data = await harness.call("search_messages", query="deploy")
    assert data["chats_not_found"] == [777]
    assert [m["id"] for m in data["messages"]] == [101]


async def test_get_unread_only_allowed(limited: Harness) -> None:
    data = await limited.call("get_unread")
    assert {c["chat"]["id"] for c in data["chats"]} == {ALICE_ID, DEV_ID}
    fetched = {kw["peer"] for name, kw in limited.client.calls if name == "iter_messages"}
    assert NEWS_ID not in fetched


async def test_get_recent_only_allowed(limited: Harness) -> None:
    data = await limited.call("get_recent", since="2026-12-01T12:10:00+00:00")
    assert [c["chat"]["id"] for c in data["chats"]] == [DEV_ID]
    fetched = {kw["peer"] for name, kw in limited.client.calls if name == "iter_messages"}
    assert fetched == {DEV_ID}


async def test_get_recent_refuses_foreign_chat_ids_without_touching_telegram(limited: Harness) -> None:
    with pytest.raises(ToolError, match="ALLOWED_CHATS"):
        await limited.call("get_recent", since="2026-12-01", chat_ids=[DEV_ID, NEWS_ID])
    assert limited.client.calls == []


async def test_entity_resolving_to_foreign_peer_is_refused() -> None:
    client = FakeTelegramClient()
    client.chats[ALICE_ID].entity = client.chats[FAMILY_ID].entity
    harness = make_harness(client, ALLOWED_CHATS=str(ALICE_ID))
    with pytest.raises(ToolError, match="ALLOWED_CHATS"):
        await harness.call("get_messages", chat_id=ALICE_ID)


async def test_search_lists_chats_not_searched_after_flood_wait() -> None:
    harness = make_harness(ALLOWED_CHATS=f"{ALICE_ID},{DEV_ID},{NEWS_ID}")
    harness.client.flood["iter_messages"] = [None, 3600]
    data = await harness.call("search_messages", query="deploy")
    assert [m["id"] for m in data["messages"]] == [302]
    assert data["not_searched_chat_ids"] == [DEV_ID, ALICE_ID]
    assert data["truncated"] is True
    assert data["retry_after"] == 3600


async def test_search_lists_chats_not_searched_before_tool_timeout() -> None:
    harness = make_harness(tool_timeout=0.3, ALLOWED_CHATS=f"{ALICE_ID},{DEV_ID},{NEWS_ID}")
    harness.client.hang_peers.add(DEV_ID)
    async with asyncio.timeout(5):
        data = await harness.call("search_messages", query="deploy")
    assert [m["id"] for m in data["messages"]] == [302]
    assert data["not_searched_chat_ids"] == [DEV_ID, ALICE_ID]
    assert "TOOL_TIMEOUT" in data["interrupted"]


async def test_search_over_allowed_chats_without_problems_has_no_extra_fields(limited: Harness) -> None:
    data = await limited.call("search_messages", query="deploy")
    assert "not_searched_chat_ids" not in data
    assert data["truncated"] is False


async def test_search_skips_allowed_chat_with_telegram_error_and_goes_on() -> None:
    harness = make_harness(ALLOWED_CHATS=f"{ALICE_ID},{DEV_ID},{NEWS_ID}")
    harness.client.peer_errors[DEV_ID] = errors.ChannelPrivateError(request=None)
    data = await harness.call("search_messages", query="deploy")
    assert [m["id"] for m in data["messages"]] == [302]
    assert data["not_searched_chat_ids"] == [DEV_ID]
    assert data["chat_errors"] == [{"id": DEV_ID, "error": "ChannelPrivateError"}]
    assert data["truncated"] is True
    assert "interrupted" not in data
    searched = [kw["peer"] for name, kw in harness.client.calls if name == "iter_messages"]
    assert searched == [NEWS_ID, ALICE_ID]


async def test_comments_require_discussion_group_in_allowlist() -> None:
    client = FakeTelegramClient([*default_chats(), *discussion_chats()])
    only_channel = make_harness(client, ALLOWED_CHATS=str(BLOG_ID))
    with pytest.raises(ToolError, match=rf"{GROUP_ID}.*ALLOWED_CHATS"):
        await only_channel.call("get_messages", chat_id=BLOG_ID, thread_id=801)
    with pytest.raises(ToolError, match=rf"{GROUP_ID}.*ALLOWED_CHATS"):
        await only_channel.call("search_messages", query="коммент", chat_id=BLOG_ID, thread_id=801)
    with pytest.raises(ToolError, match=rf"{GROUP_ID}.*ALLOWED_CHATS"):
        await only_channel.call("send_message", chat_id=BLOG_ID, thread_id=801, text="коммент")
    assert "iter_messages" not in client.call_names()
    assert "SearchRequest" not in client.call_names()
    assert client.write_calls() == []
    both = make_harness(
        FakeTelegramClient([*default_chats(), *discussion_chats()]), ALLOWED_CHATS=f"{BLOG_ID},{GROUP_ID}"
    )
    assert (await both.call("get_messages", chat_id=BLOG_ID, thread_id=801))["count"] == 2
