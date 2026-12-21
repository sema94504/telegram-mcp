from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import (
    ALICE,
    ALICE_ID,
    BOT_ID,
    DEV,
    DEV_ID,
    FAMILY_ID,
    FORUM,
    FORUM_ID,
    ME,
    NEWS_ID,
    PHOTO,
    FakeChat,
    FakeTelegramClient,
    Harness,
    default_chats,
    forum_chat,
    make_harness,
    make_message,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors
from telethon.tl import functions, types

from tg_mcp.limits import encode_cursor
from tg_mcp.telegram import LAST_DATE, MEDIA_FILTERS


def ids(data: dict) -> list[int]:
    return [d["id"] for d in data["dialogs"]]


def message_ids(data: dict) -> list[int]:
    return [m["id"] for m in data["messages"]]


async def test_list_dialogs_fields(harness: Harness) -> None:
    data = await harness.call("list_dialogs")
    by_id = {d["id"]: d for d in data["dialogs"]}
    assert set(by_id) == {ALICE_ID, BOT_ID, FAMILY_ID, DEV_ID, NEWS_ID}
    assert by_id[ALICE_ID] == {
        "id": ALICE_ID,
        "title": "Alice Smith",
        "type": "user",
        "username": "alice",
        "unread_count": 2,
        "last_message_date": "2026-12-01T12:05:00+00:00",
    }
    assert by_id[BOT_ID]["type"] == "bot"
    assert by_id[FAMILY_ID]["type"] == "group"
    assert by_id[DEV_ID]["type"] == "supergroup"
    assert by_id[NEWS_ID]["type"] == "channel"
    assert data["dialogs"][0]["id"] == NEWS_ID
    assert data["truncated"] is False


async def test_list_dialogs_unread_only_and_limit(harness: Harness) -> None:
    unread = await harness.call("list_dialogs", unread_only=True)
    assert {d["id"] for d in unread["dialogs"]} == {ALICE_ID, DEV_ID, NEWS_ID}
    limited = await harness.call("list_dialogs", limit=2)
    assert limited["count"] == 2
    assert harness.client.calls[-1] == ("iter_dialogs", {"limit": 3})


async def test_list_dialogs_query_matches_title_and_username(harness: Harness) -> None:
    assert ids(await harness.call("list_dialogs", query="ali")) == [ALICE_ID]
    assert ids(await harness.call("list_dialogs", query="@HELPER_bot")) == [BOT_ID]
    assert ids(await harness.call("list_dialogs", query="нет такого")) == []
    assert harness.client.forbidden_calls() == []


async def test_list_dialogs_query_ignores_space_after_at(harness: Harness) -> None:
    assert ids(await harness.call("list_dialogs", query="@ ali")) == [ALICE_ID]


async def test_list_dialogs_query_scans_all_dialogs_not_first_limit(harness: Harness) -> None:
    assert ids(await harness.call("list_dialogs", query="helper", limit=1)) == [BOT_ID]
    assert harness.client.calls[-1] == ("iter_dialogs", {"limit": None})


async def test_list_dialogs_blank_query_lists_everything_and_long_query_is_rejected(harness: Harness) -> None:
    assert len(ids(await harness.call("list_dialogs", query="  ", limit=2))) == 2
    assert harness.client.calls[-1] == ("iter_dialogs", {"limit": 3})
    with pytest.raises(ToolError, match="длиннее"):
        await harness.call("list_dialogs", query="x" * 300)


async def test_list_dialogs_cursor_pages_without_overlap(harness: Harness) -> None:
    first = await harness.call("list_dialogs", limit=2)
    second = await harness.call("list_dialogs", limit=2, cursor=first["next_cursor"])
    third = await harness.call("list_dialogs", limit=2, cursor=second["next_cursor"])
    assert ids(first) + ids(second) + ids(third) == [NEWS_ID, DEV_ID, FAMILY_ID, ALICE_ID, BOT_ID]
    assert third["next_cursor"] is None


@pytest.mark.parametrize("cursor", ["мусор", encode_cursor(999)])
async def test_list_dialogs_rejects_bad_or_stale_cursor(harness: Harness, cursor: str) -> None:
    with pytest.raises(ToolError, match="cursor"):
        await harness.call("list_dialogs", cursor=cursor)


async def test_get_messages_fields_and_media(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID)
    assert data["chat"] == {"id": ALICE_ID, "title": "Alice Smith", "type": "user", "username": "alice"}
    assert [m["id"] for m in data["messages"]] == [5, 4, 3, 2, 1]
    newest = data["messages"][0]
    assert newest == {
        "id": 5,
        "date": "2026-12-01T12:05:00+00:00",
        "sender": {"id": ALICE_ID, "name": "Alice Smith", "username": "alice"},
        "text": "смотри фото",
        "reply_to": 4,
    }
    assert data["messages"][1]["media"] == {"type": "photo"}
    assert data["messages"][3]["out"] is True
    assert data["has_more"] is False
    assert data["next_offset_id"] is None


async def test_get_messages_describes_documents_without_downloading(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=DEV_ID)
    by_id = {m["id"]: m for m in data["messages"]}
    assert by_id[102]["media"] == {"type": "voice", "mime_type": "audio/ogg", "size": 1024, "duration": 7}
    assert by_id[103]["media"] == {
        "type": "document",
        "mime_type": "application/pdf",
        "size": 2048,
        "file_name": "report.pdf",
    }
    assert by_id[104]["media"]["type"] == "sticker"
    assert by_id[105]["service"] == "chat_add_user"
    family = await harness.call("get_messages", chat_id=FAMILY_ID)
    assert family["messages"][0]["media"] == {"type": "geo"}
    assert not any("download" in name for name in harness.client.call_names())


async def test_get_messages_pagination_with_offset_id(harness: Harness) -> None:
    first = await harness.call("get_messages", chat_id=ALICE_ID, limit=2)
    assert [m["id"] for m in first["messages"]] == [5, 4]
    assert first["has_more"] is True
    assert first["next_offset_id"] == 4

    second = await harness.call("get_messages", chat_id=ALICE_ID, limit=2, offset_id=first["next_offset_id"])
    assert [m["id"] for m in second["messages"]] == [3, 2]
    assert second["next_offset_id"] == 2

    last = await harness.call("get_messages", chat_id=ALICE_ID, limit=2, offset_id=second["next_offset_id"])
    assert [m["id"] for m in last["messages"]] == [1]
    assert last["has_more"] is False
    assert last["next_offset_id"] is None


async def test_get_messages_since_stops_at_date(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, since="2026-12-01T12:03:00+00:00")
    assert [m["id"] for m in data["messages"]] == [5, 4, 3]
    assert data["has_more"] is False

    naive = await harness.call("get_messages", chat_id=ALICE_ID, since="2026-12-01T12:04:00")
    assert [m["id"] for m in naive["messages"]] == [5, 4]

    moscow = await harness.call("get_messages", chat_id=ALICE_ID, since="2026-12-01T15:04:00+03:00", limit=1)
    assert [m["id"] for m in moscow["messages"]] == [5]
    assert moscow["has_more"] is True


async def test_get_messages_rejects_bad_since(harness: Harness) -> None:
    with pytest.raises(ToolError, match="ISO 8601"):
        await harness.call("get_messages", chat_id=ALICE_ID, since="вчера")


async def test_get_messages_around_id_returns_neighbours_and_marks_anchor(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, around_id=3, limit=3)
    assert [m["id"] for m in data["messages"]] == [4, 3, 2]
    assert [m["id"] for m in data["messages"] if m.get("around")] == [3]
    assert data["around_found"] is True
    assert (data["has_more"], data["next_offset_id"]) == (True, 2)


async def test_get_messages_around_missing_message_returns_neighbours() -> None:
    chat = FakeChat(ALICE, [make_message(ALICE, i, f"m{i}", sender=ALICE, minutes=i) for i in (1, 2, 4, 5)])
    data = await make_harness(FakeTelegramClient([chat])).call("get_messages", chat_id=ALICE_ID, around_id=3, limit=4)
    assert [m["id"] for m in data["messages"]] == [5, 4, 2, 1]
    assert data["around_found"] is False
    assert data["has_more"] is False


@pytest.mark.parametrize("extra", [{"offset_id": 5}, {"since": "2026-12-01"}])
async def test_get_messages_around_id_excludes_other_positioning(harness: Harness, extra: dict) -> None:
    with pytest.raises(ToolError, match="around_id"):
        await harness.call("get_messages", chat_id=ALICE_ID, around_id=3, **extra)


async def test_get_messages_around_id_requests_both_directions_in_one_call(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, around_id=3, limit=3)
    assert data["around_id"] == 3
    history = [kw for name, kw in harness.client.calls if name == "iter_messages"]
    assert history == [
        {"peer": ALICE_ID, "limit": 1, "offset_id": 3, "min_id": 0, "search": None, "reverse": True},
        {"peer": ALICE_ID, "limit": 3, "offset_id": 4, "min_id": 0, "search": None},
    ]
    assert harness.client.forbidden_calls() == []


async def test_get_messages_around_id_with_limit_one_returns_only_anchor(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, around_id=3, limit=1)
    assert [(m["id"], m.get("around")) for m in data["messages"]] == [(3, True)]
    history = [kw for name, kw in harness.client.calls if name == "iter_messages"]
    assert history == [{"peer": ALICE_ID, "limit": 2, "offset_id": 4, "min_id": 0, "search": None}]


async def test_get_messages_around_newest_fills_from_older_side(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, around_id=5, limit=4)
    assert [m["id"] for m in data["messages"]] == [5, 4, 3, 2]
    assert (data["has_more"], data["next_offset_id"]) == (True, 2)


async def test_get_messages_around_oldest_fills_from_newer_side(harness: Harness) -> None:
    data = await harness.call("get_messages", chat_id=ALICE_ID, around_id=1, limit=4)
    assert [m["id"] for m in data["messages"]] == [4, 3, 2, 1]
    assert [m["id"] for m in data["messages"] if m.get("around")] == [1]
    assert (data["has_more"], data["next_offset_id"]) == (False, None)


async def test_get_messages_rejects_non_positive_around_id(harness: Harness) -> None:
    with pytest.raises(ToolError, match="around_id"):
        await harness.call("get_messages", chat_id=ALICE_ID, around_id=0)
    assert "iter_messages" not in harness.client.call_names()


async def test_search_global(harness: Harness) -> None:
    data = await harness.call("search_messages", query="deploy")
    assert data["scope"] == "global"
    assert [(m["chat"]["id"], m["id"]) for m in data["messages"]] == [(NEWS_ID, 302), (DEV_ID, 101)]
    search = {"peer": None, "limit": 50, "offset_id": 0, "min_id": 0, "search": "deploy", "wait_time": 0}
    assert ("iter_messages", search) in harness.client.calls


async def test_search_in_chat(harness: Harness) -> None:
    data = await harness.call("search_messages", query="deploy", chat_id=DEV_ID, limit=5)
    assert data["scope"] == "chat"
    assert data["chat"]["id"] == DEV_ID
    assert [m["id"] for m in data["messages"]] == [101]
    assert "chat" not in data["messages"][0]


async def test_search_validates_query(harness: Harness) -> None:
    with pytest.raises(ToolError, match="пуст"):
        await harness.call("search_messages", query="   ")
    with pytest.raises(ToolError, match="длиннее"):
        await harness.call("search_messages", query="x" * 300)


async def test_search_my_messages_in_chat_without_query(harness: Harness) -> None:
    assert message_ids(await harness.call("search_messages", chat_id=ALICE_ID, from_user="me")) == [2]


async def test_search_by_media_type(harness: Harness) -> None:
    assert message_ids(await harness.call("search_messages", chat_id=DEV_ID, media_type="voice")) == [102]


async def test_search_date_range_is_inclusive_from_and_exclusive_to(harness: Harness) -> None:
    data = await harness.call(
        "search_messages", chat_id=DEV_ID, min_date="2026-12-01T12:11:00+00:00", max_date="2026-12-01T12:13:00+00:00"
    )
    assert message_ids(data) == [103, 102]
    searches = [kw for name, kw in harness.client.calls if name == "iter_messages"]
    assert [kw["offset_date"] for kw in searches] == [datetime(2026, 12, 1, 12, 13, 1, tzinfo=UTC)]


def boundary_photos() -> FakeTelegramClient:
    client = FakeTelegramClient()
    album = {"sender": ALICE, "minutes": 40, "media": PHOTO, "grouped_id": 7}
    client.chats[DEV_ID].messages += [
        make_message(DEV, 110, "фото один", sender=ALICE, minutes=38, media=PHOTO),
        make_message(DEV, 111, "фото два", sender=ALICE, minutes=39, seconds=59, media=PHOTO),
        make_message(DEV, 112, "фото три", **album),
        make_message(DEV, 113, "", **album),
        make_message(DEV, 114, "фото четыре", sender=ALICE, minutes=40, seconds=1, media=PHOTO),
    ]
    return client


@pytest.mark.parametrize(
    "args",
    [
        {"chat_id": DEV_ID},
        {"chat_id": DEV_ID, "media_type": "photo"},
        {"chat_id": DEV_ID, "from_user": 10},
        {"chat_id": DEV_ID, "query": "фото"},
        {"query": "фото"},
        {"query": "фото", "from_user": 10},
    ],
    ids=["history", "media_filter", "sender", "query", "global", "global_sender"],
)
async def test_search_message_at_max_date_is_excluded_and_takes_no_result_slot(args: dict[str, Any]) -> None:
    harness = make_harness(boundary_photos())
    data = await harness.call("search_messages", **args, limit=2, max_date="2026-12-01T12:40:00+00:00")
    assert message_ids(data) == [111, 110]
    assert data["truncated"] is False
    assert "scan_note" not in data


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"chat_id": DEV_ID}, [113, 112]),
        ({"chat_id": DEV_ID, "media_type": "photo"}, [113, 112]),
        ({"chat_id": DEV_ID, "query": "фото"}, [112, 111]),
        ({"query": "фото"}, [112, 111]),
    ],
    ids=["history", "media_filter", "query", "global"],
)
async def test_search_max_date_with_fraction_keeps_its_own_second(args: dict[str, Any], expected: list[int]) -> None:
    harness = make_harness(boundary_photos())
    data = await harness.call("search_messages", **args, limit=2, max_date="2026-12-01T12:40:00.500+00:00")
    assert message_ids(data) == expected
    assert data["truncated"] is False


@pytest.mark.parametrize("args", [{}, {"from_user": 10}], ids=["history", "sender_by_telegram"])
async def test_search_messages_past_max_date_beyond_the_scan_cap_mark_truncated(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    harness = make_harness(boundary_photos())
    monkeypatch.setattr("tg_mcp.telegram.GLOBAL_SCAN_LIMIT", 2)
    data = await harness.call("search_messages", chat_id=DEV_ID, **args, limit=2, max_date="2026-12-01T12:40:00+00:00")
    assert data["messages"] == []
    assert data["truncated"] is True
    assert "max_date" in data["scan_note"]
    assert "отправител" not in data["scan_note"]


@pytest.mark.parametrize("max_date", ["2038-01-19T03:14:07+00:00", "2038-01-19T03:14:06.500+00:00"])
async def test_search_max_date_sent_to_telegram_stays_in_its_date_range(max_date: str) -> None:
    harness = make_harness(FakeTelegramClient([*default_chats(), forum_chat()]))
    await harness.call("search_messages", chat_id=DEV_ID, max_date=max_date)
    await harness.call("search_messages", chat_id=FORUM_ID, thread_id=501, max_date=max_date)
    searches = [kw["offset_date"] for name, kw in harness.client.calls if name == "iter_messages"]
    threads = [r.max_date for r in harness.client.requests if isinstance(r, functions.messages.SearchRequest)]
    assert searches == threads == [LAST_DATE]


async def test_search_requires_query_or_filter(harness: Harness) -> None:
    with pytest.raises(ToolError, match="query"):
        await harness.call("search_messages")
    with pytest.raises(ToolError, match="chat_id"):
        await harness.call("search_messages", from_user="me")
    with pytest.raises(ToolError, match="from_user"):
        await harness.call("search_messages", query="x", from_user="alice")


async def test_global_search_filters_sender_locally(harness: Harness) -> None:
    data = await harness.call("search_messages", query="deploy", from_user=10)
    assert message_ids(data) == [101]
    assert data["truncated"] is False


async def test_global_search_from_user_reports_scan_cap(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.telegram.GLOBAL_SCAN_LIMIT", 1)
    data = await harness.call("search_messages", query="deploy", from_user=10)
    assert data["messages"] == []
    assert data["truncated"] is True
    assert "с фильтром отправителя" in data["scan_note"]


async def test_search_me_in_private_chat_walks_history_without_search_request(harness: Harness) -> None:
    assert message_ids(await harness.call("search_messages", chat_id=ALICE_ID, from_user="me")) == [2]
    kwargs = [kw for name, kw in harness.client.calls if name == "iter_messages"][-1]
    assert kwargs.get("search") is None
    assert "from_user" not in kwargs and "filter" not in kwargs


async def test_search_me_finds_outgoing_private_message_without_from_id() -> None:
    bare = make_message(ALICE, 2, "мой", out=True, minutes=2)
    chat = FakeChat(ALICE, [make_message(ALICE, 1, "её", sender=ALICE, minutes=1), bare])
    h = make_harness(FakeTelegramClient([chat]))
    assert bare.sender_id is None
    assert message_ids(await h.call("search_messages", chat_id=ALICE_ID, from_user="me")) == [2]
    assert message_ids(await h.call("search_messages", chat_id=ALICE_ID, from_user="me", query="мой")) == [2]
    assert message_ids(await h.call("search_messages", chat_id=ALICE_ID, from_user=10)) == [1]


async def test_private_chat_sender_scan_reports_cap(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.telegram.GLOBAL_SCAN_LIMIT", 1)
    data = await harness.call("search_messages", chat_id=ALICE_ID, from_user="me")
    assert data["messages"] == []
    assert data["truncated"] is True
    assert "с фильтром отправителя" in data["scan_note"]


async def test_sender_with_media_filter_in_group_works_although_telegram_rejects_the_pair(harness: Harness) -> None:
    data = await harness.call("search_messages", chat_id=DEV_ID, media_type="voice", from_user=11)
    assert message_ids(data) == [102]
    assert data["truncated"] is False
    searches = [kw for name, kw in harness.client.calls if name == "iter_messages"]
    assert ["from_user" in kw for kw in searches] == [True, False]


@pytest.mark.parametrize(
    "error",
    [
        errors.InputFilterInvalidError(request=None),
        errors.RpcCallFailError(request=None),
        ValueError("Request was unsuccessful 5 time(s)"),
    ],
    ids=["input_filter_invalid", "rpc_call_fail", "telethon_retries_exhausted"],
)
async def test_sender_with_media_filter_falls_back_to_local_filter_when_telegram_rejects_it(
    harness: Harness, error: Exception
) -> None:
    harness.client.filter_from_error = error
    voice = {"chat_id": DEV_ID, "media_type": "voice"}
    assert message_ids(await harness.call("search_messages", **voice, from_user=11)) == [102]
    assert message_ids(await harness.call("search_messages", **voice, from_user=10)) == []
    searches = [kw for name, kw in harness.client.calls if name == "iter_messages"]
    assert ["from_user" in kw for kw in searches] == [True, False, True, False]


async def test_unresolved_sender_in_group_is_filtered_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    stranger = types.User(id=77, first_name="Bob", access_hash=107)
    client = FakeTelegramClient()
    client.chats[DEV_ID].messages.append(make_message(DEV, 106, "от Боба", sender=stranger, minutes=5))
    harness = make_harness(client)
    data = await harness.call("search_messages", chat_id=DEV_ID, from_user=77)
    assert message_ids(data) == [106]
    assert data["truncated"] is False
    searches = [kw for name, kw in client.calls if name == "iter_messages"]
    assert [kw.get("from_user") for kw in searches] == [77, None]
    monkeypatch.setattr("tg_mcp.telegram.GLOBAL_SCAN_LIMIT", 1)
    capped = await harness.call("search_messages", chat_id=DEV_ID, from_user=77)
    assert capped["messages"] == []
    assert capped["truncated"] is True
    assert "с фильтром отправителя" in capped["scan_note"]
    assert client.forbidden_calls() == []


@pytest.mark.parametrize(
    ("tool", "args", "name"),
    [
        ("get_messages", {"chat_id": ALICE_ID, "offset_id": 2**31}, "offset_id"),
        ("get_messages", {"chat_id": ALICE_ID, "around_id": 2**31}, "around_id"),
        ("search_messages", {"chat_id": DEV_ID, "from_user": 2**63}, "from_user"),
        ("search_messages", {"chat_id": DEV_ID, "from_user": str(2**63)}, "from_user"),
    ],
)
async def test_oversized_ids_are_rejected_without_asking_telegram(
    harness: Harness, tool: str, args: dict, name: str
) -> None:
    with pytest.raises(ToolError, match=name):
        await harness.call(tool, **args)
    assert harness.client.calls == []


async def test_largest_ids_are_accepted(harness: Harness) -> None:
    assert message_ids(await harness.call("get_messages", chat_id=ALICE_ID, offset_id=2**31 - 1)) == [5, 4, 3, 2, 1]
    assert message_ids(await harness.call("get_messages", chat_id=ALICE_ID, around_id=2**31 - 1, limit=2)) == [5, 4]
    assert message_ids(await harness.call("search_messages", query="deploy", from_user=2**63 - 1)) == []


async def test_search_rejects_min_date_after_max_date(harness: Harness) -> None:
    with pytest.raises(ToolError, match="min_date"):
        await harness.call("search_messages", chat_id=DEV_ID, min_date="2026-12-02", max_date="2026-12-01")
    assert harness.client.calls == []


@pytest.mark.parametrize(
    ("tool", "args", "name"),
    [
        ("search_messages", {"chat_id": DEV_ID, "max_date": "9999-01-01"}, "max_date"),
        ("search_messages", {"chat_id": DEV_ID, "max_date": "2038-01-19T03:14:08+00:00"}, "max_date"),
        ("search_messages", {"chat_id": DEV_ID, "min_date": "1901-12-13T20:45:51+00:00"}, "min_date"),
        ("get_messages", {"chat_id": ALICE_ID, "since": "2039-01-01"}, "since"),
        ("get_recent", {"since": "0001-01-01"}, "since"),
    ],
)
async def test_dates_outside_telegram_range_are_rejected(harness: Harness, tool: str, args: dict, name: str) -> None:
    with pytest.raises(ToolError, match=f"{name}: .*1901-12-13"):
        await harness.call(tool, **args)
    assert harness.client.calls == []


async def test_dates_at_telegram_range_bounds_are_accepted(harness: Harness) -> None:
    data = await harness.call(
        "search_messages",
        chat_id=DEV_ID,
        min_date="1901-12-13T20:45:52+00:00",
        max_date="2038-01-19T06:14:07+03:00",
    )
    assert message_ids(data) == [105, 104, 103, 102, 101]


class RateOrderedClient(FakeTelegramClient):
    async def iter_messages(self, entity: Any, limit: int | None = None, **kwargs: Any) -> AsyncIterator[Any]:
        found = [m async for m in super().iter_messages(entity, limit, **kwargs)]
        for message in sorted(found, key=lambda m: m.date) if entity is None else found:
            yield message


async def test_global_search_min_date_skips_older_results_without_stopping(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = make_harness(RateOrderedClient())
    data = await harness.call("search_messages", query="deploy", min_date="2026-12-01T12:15:00+00:00")
    assert [(m["chat"]["id"], m["id"]) for m in data["messages"]] == [(NEWS_ID, 302)]
    monkeypatch.setattr("tg_mcp.telegram.GLOBAL_SCAN_LIMIT", 1)
    capped = await harness.call("search_messages", query="deploy", from_user=10, min_date="2026-12-01T12:15:00+00:00")
    assert capped["messages"] == []
    assert capped["truncated"] is True
    assert "с фильтром отправителя" in capped["scan_note"]


def test_media_filters_cover_design_list() -> None:
    assert set(MEDIA_FILTERS) == {"photo", "video", "photo_video", "document", "voice", "round", "music", "gif", "url"}
    assert MEDIA_FILTERS["round"] is types.InputMessagesFilterRoundVideo


async def test_get_unread_returns_only_unread(harness: Harness) -> None:
    data = await harness.call("get_unread")
    chats = {c["chat"]["id"]: c for c in data["chats"]}
    assert set(chats) == {ALICE_ID, DEV_ID, NEWS_ID}
    assert [m["id"] for m in chats[ALICE_ID]["messages"]] == [5, 4]
    assert [m["id"] for m in chats[DEV_ID]["messages"]] == [105]
    assert [m["id"] for m in chats[NEWS_ID]["messages"]] == [303, 302, 301]
    assert data["chats_with_unread"] == 3
    assert data["truncated"] is False


async def test_get_unread_limit_per_chat(harness: Harness) -> None:
    data = await harness.call("get_unread", limit_per_chat=1)
    assert all(len(c["messages"]) == 1 for c in data["chats"])
    news_call = [kw for name, kw in harness.client.calls if name == "iter_messages" and kw["peer"] == NEWS_ID]
    assert news_call == [{"peer": NEWS_ID, "limit": 1, "offset_id": 0, "min_id": 300, "search": None}]


async def test_get_chat_info_supergroup(harness: Harness) -> None:
    data = await harness.call("get_chat_info", chat_id=DEV_ID)
    assert data["chat"]["type"] == "supergroup"
    assert data["description"] == "Dev chat"
    assert data["participants_count"] == 3
    assert [p["id"] for p in data["participants"]] == [10, 11, 1]
    assert data["participants"][1]["bot"] is True
    assert data["participants_truncated"] is False
    assert ("get_participants", {"peer": DEV_ID, "limit": 200}) in harness.client.calls


async def test_get_chat_info_channel_without_admin_rights(harness: Harness) -> None:
    data = await harness.call("get_chat_info", chat_id=NEWS_ID)
    assert data["description"] == "News channel"
    assert "participants" not in data
    assert "ChatAdminRequiredError" in data["participants_note"]


async def test_get_chat_info_group_and_user(harness: Harness) -> None:
    group = await harness.call("get_chat_info", chat_id=FAMILY_ID)
    assert group["description"] == "Family chat"
    assert group["participants_count"] == 2
    user = await harness.call("get_chat_info", chat_id=ALICE_ID)
    assert user["description"] == "Alice bio"
    assert "participants" not in user


async def test_unknown_chat_is_a_clear_error(harness: Harness) -> None:
    with pytest.raises(ToolError, match="не найден"):
        await harness.call("get_messages", chat_id=999999)


async def test_cold_entity_cache_is_warmed_once() -> None:
    client = FakeTelegramClient()
    client.cached = set()
    harness = make_harness(client)
    data = await harness.call("get_messages", chat_id=ALICE_ID, limit=1)
    assert data["messages"][0]["sender"]["id"] == ALICE.id
    names = client.call_names()
    assert names.count("get_dialogs") == 1
    assert names.count("get_entity") == 2


async def test_reconnects_when_disconnected(harness: Harness) -> None:
    harness.client.connected = False
    await harness.call("list_dialogs", limit=1)
    assert harness.client.call_names()[0] == "connect"


async def test_fake_records_forbidden_calls() -> None:
    client = FakeTelegramClient()
    await client.send_read_acknowledge(ALICE)
    await client.start()
    assert client.forbidden_calls() == ["send_read_acknowledge", "start"]


async def test_unknown_basic_group_is_a_clear_error(harness: Harness) -> None:
    with pytest.raises(ToolError, match="не найден"):
        await harness.call("get_messages", chat_id=-555)
    with pytest.raises(ToolError, match="не найден"):
        await harness.call("get_chat_info", chat_id=-555)


async def test_get_unread_skips_own_outgoing_messages() -> None:
    messages = [
        make_message(ALICE, 1, "старое", sender=ALICE, minutes=1),
        make_message(ALICE, 2, "прочитано", sender=ALICE, minutes=2),
        make_message(ALICE, 3, "раз", sender=ALICE, minutes=3),
        make_message(ALICE, 4, "два", sender=ALICE, minutes=4),
        make_message(ALICE, 5, "мой ответ", sender=ME, minutes=5, out=True),
        make_message(ALICE, 6, "три", sender=ALICE, minutes=6),
    ]
    client = FakeTelegramClient([FakeChat(ALICE, messages, unread_count=3, read_inbox_max_id=2)])
    harness = make_harness(client)
    everything = await harness.call("get_unread")
    assert [m["id"] for m in everything["chats"][0]["messages"]] == [6, 4, 3]
    limited = await harness.call("get_unread", limit_per_chat=2)
    assert [m["id"] for m in limited["chats"][0]["messages"]] == [6, 4]


async def test_get_unread_lists_chats_over_the_cap(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.tools.MAX_UNREAD_CHATS", 2)
    data = await harness.call("get_unread")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID, DEV_ID]
    assert data["skipped_chats"] == [{"id": ALICE_ID, "title": "Alice Smith", "unread_count": 2}]
    assert data["truncated"] is True


async def test_get_unread_without_skipped_chats_has_no_skipped_list(harness: Harness) -> None:
    data = await harness.call("get_unread")
    assert "skipped_chats" not in data
    assert "interrupted" not in data


async def test_get_unread_skips_chat_with_telegram_error_and_goes_on(harness: Harness) -> None:
    harness.client.peer_errors[DEV_ID] = errors.ChannelPrivateError(request=None)
    data = await harness.call("get_unread")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID, ALICE_ID]
    assert data["skipped_chats"] == [{"id": DEV_ID, "title": "Dev", "unread_count": 1, "error": "ChannelPrivateError"}]
    assert data["truncated"] is True
    assert "interrupted" not in data


async def test_get_recent_returns_messages_since_regardless_of_read_state(harness: Harness) -> None:
    data = await harness.call("get_recent", since="2026-12-01T12:10:00+00:00")
    by_chat = {c["chat"]["id"]: [m["id"] for m in c["messages"]] for c in data["chats"]}
    assert by_chat == {NEWS_ID: [303, 302, 301], DEV_ID: [105, 104, 103, 102, 101]}
    assert data["truncated"] is False
    assert data["chats_active"] == 2
    assert data["chats_returned"] == 2
    assert data["limit_per_chat"] == 20
    assert data["since"] == "2026-12-01T12:10:00+00:00"
    assert all("truncated" not in c for c in data["chats"])
    assert "skipped_chats" not in data
    assert "chats_not_found" not in data
    assert harness.client.forbidden_calls() == []


async def test_get_recent_chat_ids_and_limit_per_chat(harness: Harness) -> None:
    data = await harness.call(
        "get_recent", since="2026-12-01T12:10:00+00:00", chat_ids=[DEV_ID, ALICE_ID], limit_per_chat=2
    )
    assert [c["chat"]["id"] for c in data["chats"]] == [DEV_ID]
    assert [m["id"] for m in data["chats"][0]["messages"]] == [105, 104]
    assert data["chats"][0]["truncated"] is True
    assert data["chats_not_found"] == [ALICE_ID]


@pytest.mark.parametrize("since", ["вчера", "", "  "])
async def test_get_recent_validates_since(harness: Harness, since: str) -> None:
    with pytest.raises(ToolError, match="since"):
        await harness.call("get_recent", since=since)
    assert harness.client.calls == []


async def test_get_recent_without_timezone_is_utc_and_empty_chat_ids_means_all(harness: Harness) -> None:
    data = await harness.call("get_recent", since="2026-12-01T12:10:00", chat_ids=[])
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID, DEV_ID]
    assert data["since"] == "2026-12-01T12:10:00+00:00"


async def test_get_recent_rejects_too_many_chat_ids(harness: Harness) -> None:
    with pytest.raises(ToolError, match="chat_ids"):
        await harness.call("get_recent", since="2026-12-01", chat_ids=list(range(1, 202)))
    assert harness.client.calls == []


async def test_get_recent_lists_chats_over_the_cap(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_mcp.tools.MAX_UNREAD_CHATS", 1)
    data = await harness.call("get_recent", since="2026-12-01T12:00:00+00:00")
    assert data["chats_returned"] == 1
    assert data["truncated"] is True
    assert {"id", "title", "last_message_date"} <= set(data["skipped_chats"][0])
    assert [c["id"] for c in data["skipped_chats"]] == [DEV_ID, FAMILY_ID, ALICE_ID, BOT_ID]


async def test_get_recent_skips_chat_with_telegram_error_and_goes_on(harness: Harness) -> None:
    harness.client.peer_errors[DEV_ID] = errors.ChannelPrivateError(request=None)
    data = await harness.call("get_recent", since="2026-12-01T12:05:00+00:00")
    assert [c["chat"]["id"] for c in data["chats"]] == [NEWS_ID, FAMILY_ID, ALICE_ID]
    assert data["skipped_chats"] == [
        {
            "id": DEV_ID,
            "title": "Dev",
            "last_message_date": "2026-12-01T12:14:00+00:00",
            "error": "ChannelPrivateError",
        }
    ]
    assert data["truncated"] is True
    assert "interrupted" not in data


async def test_message_fields_use_resolved_chat_when_message_has_no_chat() -> None:
    message = make_message(FORUM, 7, "в форуме", sender=ALICE)
    message._chat = None
    harness = make_harness(FakeTelegramClient([FakeChat(FORUM, [message], unread_count=1)]))
    history = await harness.call("get_messages", chat_id=FORUM_ID)
    found = await harness.call("search_messages", query="форуме", chat_id=FORUM_ID)
    unread = await harness.call("get_unread")
    for item in (history["messages"][0], found["messages"][0], unread["chats"][0]["messages"][0]):
        assert (item.get("link"), item.get("topic_id")) == ("https://t.me/c/50/7", 1)
