import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import ALICE, ALICE_ID, DEV_ID, FAMILY_ID, NEWS_ID, FakeTelegramClient, make_harness
from mcp.server.mcpserver.exceptions import ToolError

from tg_mcp.telegram import RequestTimeout, TelegramGateway

SINCE = "2026-12-01T12:05:00+00:00"


async def test_short_flood_wait_sleeps_and_retries_once() -> None:
    harness = make_harness()
    harness.client.flood["iter_messages"] = [5]
    data = await harness.call("get_messages", chat_id=ALICE_ID, limit=2)
    assert [m["id"] for m in data["messages"]] == [5, 4]
    assert harness.sleep.calls == [5]
    assert harness.client.call_names().count("iter_messages") == 2


async def test_long_flood_wait_returns_clear_error_without_sleeping() -> None:
    harness = make_harness()
    harness.client.flood["iter_dialogs"] = [3600]
    with pytest.raises(ToolError, match="повторите через 3600 с"):
        await harness.call("list_dialogs")
    assert harness.sleep.calls == []


async def test_repeated_flood_wait_gives_up_after_one_retry() -> None:
    harness = make_harness()
    harness.client.flood["iter_messages"] = [3, 4]
    with pytest.raises(ToolError, match="FloodWait.*через 4 с"):
        await harness.call("search_messages", query="deploy", chat_id=DEV_ID)
    assert harness.sleep.calls == [3]


async def test_flood_wait_threshold_comes_from_settings() -> None:
    harness = make_harness(FLOOD_WAIT_MAX=2)
    harness.client.flood["get_entity"] = [3]
    with pytest.raises(ToolError, match="через 3 с"):
        await harness.call("get_chat_info", chat_id=DEV_ID)
    assert harness.sleep.calls == []


async def test_flood_wait_on_full_info_request_is_handled() -> None:
    harness = make_harness()
    harness.client.flood["GetFullChannelRequest"] = [1]
    data = await harness.call("get_chat_info", chat_id=DEV_ID)
    assert data["description"] == "Dev chat"
    assert harness.sleep.calls == [1]


async def test_flood_wait_budget_is_shared_by_one_tool_call() -> None:
    harness = make_harness(FLOOD_WAIT_MAX=30)
    harness.client.flood["get_entity"] = [20]
    harness.client.flood["GetFullChannelRequest"] = [20]
    with pytest.raises(ToolError, match="повторите через 20 с"):
        await harness.call("get_chat_info", chat_id=DEV_ID)
    assert harness.sleep.calls == [20]

    harness.client.flood["get_entity"] = [20]
    data = await harness.call("get_chat_info", chat_id=DEV_ID)
    assert data["description"] == "Dev chat"
    assert harness.sleep.calls == [20, 20]


async def test_flood_wait_longer_than_time_left_is_not_awaited() -> None:
    harness = make_harness(FLOOD_WAIT_MAX=30, TOOL_TIMEOUT=10)
    harness.client.flood["iter_messages"] = [20]
    with pytest.raises(ToolError, match="повторите через 20 с"):
        await harness.call("get_messages", chat_id=ALICE_ID)
    assert harness.sleep.calls == []


async def test_flood_wait_sleep_does_not_hold_the_semaphore() -> None:
    client = FakeTelegramClient()
    client.connected = True
    client.flood["iter_messages"] = [5]
    concurrent: list[int] = []

    async def sleep(seconds: float) -> None:
        dialogs, _ = await asyncio.wait_for(gateway.dialogs(1), 1)
        concurrent.append(len(dialogs))

    gateway = TelegramGateway(client, allowed_chats=None, flood_wait_max=30, max_concurrency=1, sleep=sleep)
    messages, _ = await gateway.history(ALICE, 2)
    assert [m.id for m in messages] == [5, 4]
    assert concurrent == [1]


async def test_tool_timeout_returns_clear_error() -> None:
    harness = make_harness(tool_timeout=0.2)
    harness.client.hang.add("iter_dialogs")
    async with asyncio.timeout(5):
        with pytest.raises(ToolError, match="TOOL_TIMEOUT"):
            await harness.call("list_dialogs")


async def test_single_telegram_request_has_its_own_timeout() -> None:
    harness = make_harness(request_timeout=0.1)
    harness.client.hang.add("get_entity")
    async with asyncio.timeout(5):
        with pytest.raises(ToolError, match="не ответил за"):
            await harness.call("get_messages", chat_id=ALICE_ID)


async def test_get_unread_returns_partial_result_when_flood_budget_is_spent() -> None:
    harness = make_harness(FLOOD_WAIT_MAX=30)
    harness.client.flood["iter_messages"] = [20, None, 20]
    data = await harness.call("get_unread")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert data["skipped_chats"] == [
        {"id": DEV_ID, "title": "Dev", "unread_count": 1},
        {"id": ALICE_ID, "title": "Alice Smith", "unread_count": 2},
    ]
    assert data["truncated"] is True
    assert data["retry_after"] == 20
    assert "FloodWait" in data["interrupted"]
    assert harness.sleep.calls == [20]


async def test_get_unread_returns_partial_result_before_tool_timeout() -> None:
    harness = make_harness(tool_timeout=0.3)
    harness.client.hang_peers.add(DEV_ID)
    async with asyncio.timeout(5):
        data = await harness.call("get_unread")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert [c["id"] for c in data["skipped_chats"]] == [DEV_ID, ALICE_ID]
    assert data["truncated"] is True
    assert "TOOL_TIMEOUT" in data["interrupted"]


async def test_get_recent_returns_partial_result_when_flood_budget_is_spent() -> None:
    harness = make_harness(FLOOD_WAIT_MAX=30)
    harness.client.flood["iter_messages"] = [20, None, 20]
    data = await harness.call("get_recent", since=SINCE)
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert data["skipped_chats"] == [
        {"id": DEV_ID, "title": "Dev", "last_message_date": "2026-12-01T12:14:00+00:00"},
        {"id": FAMILY_ID, "title": "Family", "last_message_date": "2026-12-01T12:07:00+00:00"},
        {"id": ALICE_ID, "title": "Alice Smith", "last_message_date": "2026-12-01T12:05:00+00:00"},
    ]
    assert data["truncated"] is True
    assert data["retry_after"] == 20
    assert "FloodWait" in data["interrupted"]
    assert harness.sleep.calls == [20]


async def test_get_recent_returns_partial_result_before_tool_timeout() -> None:
    harness = make_harness(tool_timeout=0.3)
    harness.client.hang_peers.add(DEV_ID)
    async with asyncio.timeout(5):
        data = await harness.call("get_recent", since=SINCE)
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert [c["id"] for c in data["skipped_chats"]] == [DEV_ID, FAMILY_ID, ALICE_ID]
    assert data["truncated"] is True
    assert "TOOL_TIMEOUT" in data["interrupted"]


async def test_walking_all_dialogs_gets_a_longer_timeout_than_one_request() -> None:
    client = FakeTelegramClient()
    client.connected = True
    original = client.iter_dialogs

    async def slow_iter_dialogs(limit: int | None = None) -> AsyncIterator[Any]:
        await asyncio.sleep(0.15)
        async for dialog in original(limit=limit):
            yield dialog

    client.iter_dialogs = slow_iter_dialogs
    client.hang.add("iter_messages")
    gateway = TelegramGateway(client, allowed_chats=None, flood_wait_max=30, request_timeout=0.1)
    assert len(await gateway.unread_dialogs()) == 3
    with pytest.raises(RequestTimeout):
        await gateway.history(ALICE, 1)


@pytest.mark.parametrize(
    "error", [ConnectionError("Connection to Telegram failed 3 time(s)"), OSError(101, "Network is unreachable")]
)
async def test_lost_connection_is_reported_as_telegram_unavailable(
    error: OSError, caplog: pytest.LogCaptureFixture
) -> None:
    harness = make_harness()
    harness.client.peer_errors[ALICE_ID] = error
    with caplog.at_level(logging.WARNING, logger="tg_mcp"), pytest.raises(ToolError, match="Нет связи с Telegram"):
        await harness.call("get_messages", chat_id=ALICE_ID)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize("op", ["get_entity", "iter_messages"])
async def test_telegram_server_failure_is_retryable_not_internal_or_not_found(
    op: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = make_harness()
    harness.client.op_errors[op] = ValueError("Request was unsuccessful 5 time(s)")
    with caplog.at_level(logging.WARNING, logger="tg_mcp"), pytest.raises(ToolError) as caught:
        await harness.call("get_messages", chat_id=ALICE_ID)
    assert str(caught.value).removeprefix("Error executing tool get_messages: ") == (
        "Сбой на стороне Telegram: запрос не выполнен, повторите позже"
    )
    assert "get_dialogs" not in harness.client.call_names()
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


SERVER_FAILURE = "Сбой на стороне Telegram: запрос не выполнен, повторите позже"


@pytest.mark.parametrize(
    ("tool", "args", "returned"),
    [
        ("get_unread", {}, [NEWS_ID, ALICE_ID]),
        ("get_recent", {"since": SINCE}, [NEWS_ID, FAMILY_ID, ALICE_ID]),
    ],
)
async def test_chat_with_telegram_server_failure_is_skipped_and_others_are_returned(
    tool: str, args: dict[str, str], returned: list[int]
) -> None:
    harness = make_harness()
    harness.client.peer_errors[DEV_ID] = ValueError("Request was unsuccessful 5 time(s)")
    data = await harness.call(tool, **args)
    assert [c["chat"]["id"] for c in data["chats"]] == returned
    assert [(c["id"], c["error"]) for c in data["skipped_chats"]] == [(DEV_ID, SERVER_FAILURE)]
    assert data["truncated"] is True
    assert "interrupted" not in data


async def test_search_over_allowed_chats_goes_on_after_telegram_server_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = make_harness(ALLOWED_CHATS=f"{ALICE_ID},{DEV_ID},{NEWS_ID}")
    harness.client.peer_errors[DEV_ID] = ValueError("Request was unsuccessful 5 time(s)")
    with caplog.at_level(logging.WARNING, logger="tg_mcp"):
        data = await harness.call("search_messages", query="deploy")
    assert [m["id"] for m in data["messages"]] == [302]
    assert data["not_searched_chat_ids"] == [DEV_ID]
    assert data["chat_errors"] == [{"id": DEV_ID, "error": SERVER_FAILURE}]
    assert data["truncated"] is True
    assert "interrupted" not in data
    searched = [kw["peer"] for name, kw in harness.client.calls if name == "iter_messages"]
    assert searched == [NEWS_ID, ALICE_ID]
    assert f"tool=search_messages chat_id={DEV_ID} error=TelegramServerError: skipping chat" in caplog.messages


async def test_get_unread_returns_partial_result_when_connection_is_lost() -> None:
    harness = make_harness()
    harness.client.peer_errors[DEV_ID] = ConnectionError("Connection to Telegram failed 3 time(s)")
    data = await harness.call("get_unread")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert [c["id"] for c in data["skipped_chats"]] == [DEV_ID, ALICE_ID]
    assert data["truncated"] is True
    assert "Нет связи с Telegram" in data["interrupted"]


async def test_get_recent_returns_partial_result_when_connection_is_lost() -> None:
    harness = make_harness()
    harness.client.peer_errors[DEV_ID] = ConnectionError("Connection to Telegram failed 3 time(s)")
    data = await harness.call("get_recent", since=SINCE)
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID]
    assert [c["id"] for c in data["skipped_chats"]] == [DEV_ID, FAMILY_ID, ALICE_ID]
    assert data["truncated"] is True
    assert "Нет связи с Telegram" in data["interrupted"]


async def test_concurrent_calls_share_the_semaphore_and_survive_a_failed_reconnect() -> None:
    client = FakeTelegramClient()
    active = peak = 0
    original_get_entity = client.get_entity
    original_connect = client.connect

    async def slow_get_entity(peer: int) -> Any:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return await original_get_entity(peer)
        finally:
            active -= 1

    async def connect_failing_once() -> None:
        try:
            await original_connect()
        finally:
            client.connect_error = None

    client.get_entity = slow_get_entity
    client.connect = connect_failing_once
    harness = make_harness(client)
    client.connected = False
    client.connect_error = ConnectionRefusedError(111, "Connection refused")
    calls = [harness.call("get_messages", chat_id=ALICE_ID, limit=1) for _ in range(6)]
    async with asyncio.timeout(5):
        results = await asyncio.gather(*calls, return_exceptions=True)
    failures = [str(r) for r in results if isinstance(r, BaseException)]
    assert len(failures) == 1
    assert "Нет связи с Telegram" in failures[0]
    assert [r["messages"][0]["id"] for r in results if isinstance(r, dict)] == [5] * 5
    assert peak == 2
    assert client.call_names().count("connect") == 2
