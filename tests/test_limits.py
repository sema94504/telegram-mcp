import json
from datetime import timedelta

import pytest
from conftest import (
    ALICE,
    ALICE_ID,
    DEV,
    DEV_ID,
    FAMILY,
    FAMILY_ID,
    INITIALIZE,
    MCP_HEADERS,
    NEWS,
    NEWS_ID,
    SECRET,
    FakeChat,
    FakeTelegramClient,
    http_client,
    make_harness,
    make_message,
)
from telethon import utils

from tg_mcp.limits import Budget, TokenBucket, clamp


def chat_with_long_messages(count: int, length: int) -> FakeChat:
    messages = [
        make_message(DEV, i, f"{i:04d}" + "я" * (length - 4), sender=ALICE, minutes=i) for i in range(1, count + 1)
    ]
    return FakeChat(DEV, messages)


@pytest.mark.parametrize(("requested", "effective"), [(1000, 200), (200, 200), (0, 1), (-5, 1), (7, 7)])
async def test_limit_is_clamped(requested: int, effective: int) -> None:
    harness = make_harness()
    data = await harness.call("list_dialogs", limit=requested)
    assert data["limit"] == effective
    await harness.call("get_messages", chat_id=ALICE_ID, limit=requested)
    history = [kw for name, kw in harness.client.calls if name == "iter_messages"][-1]
    assert history["limit"] == effective + 1
    await harness.call("search_messages", query="x", limit=requested)
    search = [kw for name, kw in harness.client.calls if name == "iter_messages"][-1]
    assert search["limit"] == effective
    unread = await harness.call("get_unread", limit_per_chat=requested)
    assert unread["limit_per_chat"] == effective


def test_clamp_helper() -> None:
    assert clamp(500) == 200
    assert clamp(0) == 1


async def test_long_text_is_truncated() -> None:
    client = FakeTelegramClient([chat_with_long_messages(1, 500)])
    harness = make_harness(client, MAX_TEXT_CHARS=100)
    data = await harness.call("get_messages", chat_id=DEV_ID)
    message = data["messages"][0]
    assert message["text"] == "0001" + "я" * 96 + "…"
    assert message["text_truncated"] is True
    assert message["text_length"] == 500


async def test_response_budget_cuts_list_and_offers_next_page() -> None:
    client = FakeTelegramClient([chat_with_long_messages(50, 1000)])
    harness = make_harness(client, MAX_RESPONSE_CHARS=6000, MAX_TEXT_CHARS=1000)
    raw = await harness.raw("get_messages", chat_id=DEV_ID, limit=50)
    assert len(raw) <= 6000
    data = json.loads(raw)
    assert data["truncated"] is True
    assert data["has_more"] is True
    assert 0 < data["count"] < 50
    assert data["next_offset_id"] == data["messages"][-1]["id"]

    following = await harness.call("get_messages", chat_id=DEV_ID, limit=50, offset_id=data["next_offset_id"])
    assert following["messages"][0]["id"] == data["next_offset_id"] - 1


async def test_first_message_is_returned_even_if_it_does_not_fit_the_budget() -> None:
    messages = [make_message(DEV, i, "\x01" * 1250, sender=ALICE, minutes=i) for i in range(1, 4)]
    harness = make_harness(FakeTelegramClient([FakeChat(DEV, messages)]), MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1250)
    raw = await harness.raw("get_messages", chat_id=DEV_ID)
    assert len(raw) <= 5000
    data = json.loads(raw)
    assert [m["id"] for m in data["messages"]] == [3]
    assert data["messages"][0]["text_truncated"] is True
    assert data["messages"][0]["text_length"] == 1250
    assert 0 < len(data["messages"][0]["text"]) < 1250
    assert data["has_more"] is True
    assert data["next_offset_id"] == 3

    following = await harness.call("get_messages", chat_id=DEV_ID, offset_id=data["next_offset_id"])
    assert [m["id"] for m in following["messages"]] == [2]


async def test_get_unread_lists_chats_that_did_not_fit_the_budget() -> None:
    chats = []
    for index, entity in enumerate((DEV, NEWS, FAMILY)):
        chat = chat_with_long_messages(10, 1000)
        chat.entity = entity
        for message in chat.messages:
            message.peer_id = utils.get_peer(entity)
            message.date += timedelta(hours=index)
        chat.unread_count = 10
        chats.append(chat)
    harness = make_harness(FakeTelegramClient(chats), MAX_RESPONSE_CHARS=6000, MAX_TEXT_CHARS=1000)
    raw = await harness.raw("get_unread")
    assert len(raw) <= 6000
    data = json.loads(raw)
    assert [c["chat"]["id"] for c in data["chats"]] == [FAMILY_ID]
    assert data["skipped_chats"] == [
        {"id": NEWS_ID, "title": "News", "unread_count": 10},
        {"id": DEV_ID, "title": "Dev", "unread_count": 10},
    ]
    assert data["truncated"] is True


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("search_messages", {"query": "я"}),
        ("get_unread", {"limit_per_chat": 200}),
        ("list_dialogs", {}),
    ],
)
async def test_every_tool_respects_response_budget(tool: str, args: dict) -> None:
    chat = chat_with_long_messages(60, 1000)
    chat.unread_count = 60
    client = FakeTelegramClient([chat])
    harness = make_harness(client, MAX_RESPONSE_CHARS=6000, MAX_TEXT_CHARS=1000)
    raw = await harness.raw(tool, **args)
    assert len(raw) <= 6000
    if tool != "list_dialogs":
        assert json.loads(raw)["truncated"] is True


def test_budget_accounts_for_items() -> None:
    budget = Budget(100, reserve=0)
    kept = budget.fit([{"t": "x" * 30}] * 5)
    assert len(kept) == 2
    assert budget.exhausted


def test_token_bucket_refills_over_time() -> None:
    now = [0.0]
    bucket = TokenBucket(2, clock=lambda: now[0])
    assert bucket.acquire() == 0
    assert bucket.acquire() == 0
    wait = bucket.acquire()
    assert wait == pytest.approx(30.0)
    now[0] = 30.0
    assert bucket.acquire() == 0


async def test_rate_limit_returns_429_with_retry_after() -> None:
    path = f"/mcp/{SECRET}"
    async with http_client(RATE_LIMIT_PER_MIN=2) as (http, _):
        statuses = []
        for _ in range(3):
            await http.get("/mcp/wrong")
            response = await http.post(path, headers=MCP_HEADERS, json=INITIALIZE)
            statuses.append(response.status_code)
    assert statuses == [200, 200, 429]
    assert response.headers["retry-after"] == "30"
    assert response.json()["error"] == "rate_limited"


async def test_rate_limit_can_be_disabled() -> None:
    async with http_client(RATE_LIMIT_PER_MIN=0) as (http, _):
        statuses = {
            (await http.post(f"/mcp/{SECRET}", headers=MCP_HEADERS, json=INITIALIZE)).status_code for _ in range(5)
        }
    assert statuses == {200}
