import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    ALICE,
    ALICE_ID,
    BLOG,
    BLOG_ID,
    BOT,
    DEV_ID,
    FORUM,
    FORUM_ID,
    GROUP,
    GROUP_ID,
    PHOTO,
    PUBLIC,
    PUBLIC_ID,
    VOICE,
    FakeChat,
    FakeTelegramClient,
    Harness,
    default_chats,
    discussion_chats,
    forum_chat,
    forum_topic,
    make_harness,
    make_message,
    topic_header,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, utils
from telethon.tl import functions, types

STRANGER = types.User(id=77, first_name="Bob", access_hash=107)


@pytest.fixture
def forum() -> Harness:
    return make_harness(FakeTelegramClient([*default_chats(), forum_chat()]))


@pytest.fixture
def blog() -> Harness:
    return make_harness(FakeTelegramClient([*default_chats(), *discussion_chats()]))


def message_ids(data: dict) -> list[int]:
    return [m["id"] for m in data["messages"]]


class ForumSwitchedOffClient(FakeTelegramClient):
    async def __call__(self, request: Any) -> Any:
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            self._record(type(request).__name__)
            raise errors.ChannelForumMissingError(request=None)
        return await super().__call__(request)


async def test_list_topics_fields(forum: Harness) -> None:
    data = await forum.call("list_topics", chat_id=FORUM_ID)
    by_id = {t["id"]: t for t in data["topics"]}
    assert by_id[501] == {
        "id": 501,
        "title": "Релизы",
        "unread_count": 2,
        "last_message_date": "2026-12-01T12:03:00+00:00",
        "closed": False,
    }
    assert by_id[510]["closed"] is True
    assert forum.client.forbidden_calls() == []


async def test_list_topics_query(forum: Harness) -> None:
    assert [t["id"] for t in (await forum.call("list_topics", chat_id=FORUM_ID, query="рел"))["topics"]] == [501]


async def test_list_topics_rejects_non_forum(forum: Harness) -> None:
    with pytest.raises(ToolError, match="форум"):
        await forum.call("list_topics", chat_id=DEV_ID)


async def test_list_topics_rejects_private_chat_without_asking_telegram(forum: Harness) -> None:
    with pytest.raises(ToolError, match=f"Чат {ALICE_ID} не является форумом"):
        await forum.call("list_topics", chat_id=ALICE_ID)
    assert "GetForumTopicsRequest" not in forum.client.call_names()


async def test_list_topics_reports_forum_switched_off_by_telegram() -> None:
    harness = make_harness(ForumSwitchedOffClient([forum_chat()]))
    with pytest.raises(ToolError, match=f"Чат {FORUM_ID} не является форумом"):
        await harness.call("list_topics", chat_id=FORUM_ID)
    assert "GetForumTopicsRequest" in harness.client.call_names()


async def test_list_topics_skips_deleted_topics_and_clamps_limit() -> None:
    chat = forum_chat()
    chat.topics.append(types.ForumTopicDeleted(id=520))
    harness = make_harness(FakeTelegramClient([chat]))
    data = await harness.call("list_topics", chat_id=FORUM_ID, limit=500)
    assert [t["id"] for t in data["topics"]] == [501, 510]
    assert data["limit"] == 100
    assert data["truncated"] is False


async def test_list_topics_respects_response_budget() -> None:
    chat = forum_chat()
    chat.topics = [forum_topic(1000 + i, f"{i:03d}" + "я" * 197, 503) for i in range(100)]
    harness = make_harness(FakeTelegramClient([chat]), MAX_RESPONSE_CHARS=5000, MAX_TEXT_CHARS=1000)
    raw = await harness.raw("list_topics", chat_id=FORUM_ID, limit=100)
    assert len(raw) <= 5000
    data = json.loads(raw)
    assert data["truncated"] is True
    assert 0 < data["count"] < 100


async def test_list_topics_reports_total_and_marks_more_topics_as_truncated(forum: Harness) -> None:
    first = await forum.call("list_topics", chat_id=FORUM_ID, limit=1)
    assert ([t["id"] for t in first["topics"]], first["count"], first["total"], first["truncated"]) == (
        [501],
        1,
        2,
        True,
    )
    every = await forum.call("list_topics", chat_id=FORUM_ID)
    assert (every["count"], every["total"], every["truncated"]) == (2, 2, False)
    found = await forum.call("list_topics", chat_id=FORUM_ID, query="рел")
    assert (found["count"], found["total"], found["truncated"]) == (1, 1, False)


async def test_get_messages_thread_id_returns_only_topic(forum: Harness) -> None:
    data = await forum.call("get_messages", chat_id=FORUM_ID, thread_id=501)
    assert [m["id"] for m in data["messages"]] == [503, 502]
    assert data["thread_id"] == 501
    assert data["messages"][0]["link"] == "https://t.me/c/50/501/503"
    assert forum.client.forbidden_calls() == []


async def test_get_messages_thread_id_with_around_id_stays_in_topic(forum: Harness) -> None:
    data = await forum.call("get_messages", chat_id=FORUM_ID, thread_id=501, around_id=502, limit=3)
    assert message_ids(data) == [503, 502]
    assert data["around_found"] is True
    history = [kw for name, kw in forum.client.calls if name == "iter_messages"]
    assert history and all(kw["reply_to"] == 501 for kw in history)


async def test_topic_message_reply_to_is_only_a_real_reply() -> None:
    chat = forum_chat()
    answer = make_message(FORUM, 504, "ответ", sender=ALICE, minutes=6, reply_to=topic_header(501, reply_to=502))
    chat.messages.append(answer)
    harness = make_harness(FakeTelegramClient([chat]))
    data = await harness.call("get_messages", chat_id=FORUM_ID, thread_id=501)
    assert [(m["id"], m["reply_to"], m["topic_id"]) for m in data["messages"]] == [
        (504, 502, 501),
        (503, None, 501),
        (502, None, 501),
    ]


async def test_search_inside_topic_uses_search_request(forum: Harness) -> None:
    data = await forum.call("search_messages", query="релиз 1.1", chat_id=FORUM_ID, thread_id=501)
    assert [m["id"] for m in data["messages"]] == [503]
    assert data["messages"][0]["sender"] == {"id": 11, "name": "Helper", "username": "helper_bot", "bot": True}
    assert data["messages"][0]["link"] == "https://t.me/c/50/501/503"
    assert data["thread_id"] == 501
    assert "SearchRequest" in forum.client.call_names()
    assert forum.client.forbidden_calls() == []


async def test_search_inside_topic_by_sender(forum: Harness) -> None:
    data = await forum.call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501, from_user=10)
    assert [(m["id"], m["sender"]["name"]) for m in data["messages"]] == [(502, "Alice Smith")]
    assert forum.client.call_names().count("SearchRequest") == 1
    assert ("get_input_entity", {"peer": 10}) in forum.client.calls


async def test_search_inside_topic_respects_dates(forum: Harness) -> None:
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    assert message_ids(await forum.call("search_messages", **topic, max_date="2026-12-01T12:03:00+00:00")) == [502]
    assert message_ids(await forum.call("search_messages", **topic, min_date="2026-12-01T12:03:00+00:00")) == [503]
    assert forum.client.call_names().count("SearchRequest") == 2
    second_after = datetime(2026, 12, 1, 12, 3, 1, tzinfo=UTC)
    assert [(r.min_date, r.max_date) for r in forum.client.requests] == [(None, second_after), (None, None)]


def releases_topic() -> FakeChat:
    chat = forum_chat()
    chat.messages.append(
        make_message(FORUM, 506, "релиз 2.0", sender=ALICE, minutes=4 * 24 * 60, reply_to=topic_header(501))
    )
    return chat


@pytest.mark.parametrize("min_date", ["2026-12-01T12:02:00+00:00", "2026-12-01T12:01:59+00:00"])
async def test_search_inside_topic_min_date_keeps_the_oldest_matches(min_date: str) -> None:
    harness = make_harness(FakeTelegramClient([releases_topic()]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    data = await harness.call("search_messages", **topic, min_date=min_date)
    assert message_ids(data) == [506, 503, 502]
    assert data["truncated"] is False


@pytest.mark.parametrize("chat_id", [FORUM_ID, BLOG_ID])
async def test_search_inside_thread_message_at_max_date_takes_no_result_slot(chat_id: int) -> None:
    harness = make_harness(FakeTelegramClient([releases_topic(), *discussion_chats()]))
    group = harness.client.chats[GROUP_ID]
    group.messages.append(make_message(GROUP, 906, "третий коммент", sender=ALICE, minutes=40, reply_to=901))
    thread_id, newest = (501, 506) if chat_id == FORUM_ID else (801, 906)
    date = next(m.date for c in harness.client.chats.values() for m in c.messages if m.id == newest)
    data = await harness.call(
        "search_messages", chat_id=chat_id, thread_id=thread_id, limit=2, max_date=date.isoformat()
    )
    assert message_ids(data) == ([503, 502] if chat_id == FORUM_ID else [903, 902])
    assert data["truncated"] is False
    assert "scan_note" not in data


def boundary_topic() -> FakeChat:
    chat = forum_chat()
    album = {"sender": ALICE, "minutes": 10, "media": PHOTO, "grouped_id": 9, "reply_to": topic_header(501)}
    chat.messages += [
        make_message(
            FORUM, 512, "релиз 1.2", sender=ALICE, minutes=9, seconds=59, media=PHOTO, reply_to=topic_header(501)
        ),
        make_message(FORUM, 513, "релиз 1.3", **album),
        make_message(FORUM, 514, "", **album),
        make_message(FORUM, 515, "релиз 1.4", sender=ALICE, minutes=10, seconds=1, reply_to=topic_header(501)),
    ]
    return chat


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"query": "релиз"}, [512, 503]),
        ({}, [512, 503]),
        ({"media_type": "photo"}, [512]),
        ({"media_type": "photo", "from_user": 10}, [512]),
    ],
    ids=["query", "no_query", "media_filter", "sender_fallback"],
)
async def test_search_inside_topic_max_date_excludes_its_own_second_and_keeps_the_one_before(
    args: dict[str, Any], expected: list[int]
) -> None:
    harness = make_harness(FakeTelegramClient([boundary_topic()]))
    topic = {"chat_id": FORUM_ID, "thread_id": 501, "limit": 2}
    data = await harness.call("search_messages", **topic, **args, max_date="2026-12-01T12:10:00+00:00")
    assert message_ids(data) == expected
    assert data["truncated"] is False
    assert "scan_note" not in data


async def test_search_inside_topic_max_date_with_fraction_keeps_its_own_second() -> None:
    harness = make_harness(FakeTelegramClient([boundary_topic()]))
    topic = {"chat_id": FORUM_ID, "thread_id": 501, "limit": 2}
    data = await harness.call("search_messages", **topic, query="релиз", max_date="2026-12-01T12:10:00.500+00:00")
    assert message_ids(data) == [513, 512]
    assert data["truncated"] is False


async def test_search_inside_topic_messages_past_max_date_beyond_the_scan_limit_mark_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = make_harness(FakeTelegramClient([boundary_topic()]))
    monkeypatch.setattr("tg_mcp.telegram.THREAD_SEARCH_LIMIT", 1)
    topic = {"chat_id": FORUM_ID, "thread_id": 501, "limit": 1}
    data = await harness.call("search_messages", **topic, max_date="2026-12-01T12:10:00+00:00")
    assert data["messages"] == []
    assert data["truncated"] is True
    assert "scan_note" in data


def search_limits(client: FakeTelegramClient) -> list[int]:
    return [r.limit for r in client.requests if isinstance(r, functions.messages.SearchRequest)]


@pytest.mark.parametrize(("limit", "expected"), [(1, [503]), (3, [503, 502])])
async def test_search_inside_topic_album_at_max_date_costs_one_follow_up_request(
    limit: int, expected: list[int]
) -> None:
    chat = forum_chat()
    album = {"sender": ALICE, "minutes": 10, "media": PHOTO, "grouped_id": 9, "reply_to": topic_header(501)}
    chat.messages += [make_message(FORUM, 520 + i, **album) for i in range(10)]
    harness = make_harness(FakeTelegramClient([chat]))
    topic = {"chat_id": FORUM_ID, "thread_id": 501, "limit": limit}
    data = await harness.call("search_messages", **topic, max_date="2026-12-01T12:10:00+00:00")
    assert message_ids(data) == expected
    assert data["truncated"] is False
    assert "scan_note" not in data
    assert search_limits(harness.client) == [limit, 20]


async def test_search_inside_topic_burst_at_max_date_is_fetched_in_pages_of_20() -> None:
    chat = forum_chat()
    chat.messages += [
        make_message(FORUM, 600 + i, f"сообщение {i}", sender=ALICE, minutes=10, reply_to=topic_header(501))
        for i in range(120)
    ]
    harness = make_harness(FakeTelegramClient([chat]))
    topic = {"chat_id": FORUM_ID, "thread_id": 501, "limit": 1}
    data = await harness.call("search_messages", **topic, max_date="2026-12-01T12:10:00+00:00")
    assert data["messages"] == []
    assert data["truncated"] is True
    assert "scan_note" in data
    assert search_limits(harness.client) == [1, 20, 20, 20, 20, 20]


async def test_search_inside_topic_follow_up_page_returns_at_most_100_and_marks_the_rest_truncated() -> None:
    chat = forum_chat()
    chat.messages += [
        make_message(FORUM, 600 + i, f"релиз 2.{i}", sender=ALICE, minutes=10 + i, reply_to=topic_header(501))
        for i in range(99)
    ]
    chat.messages.append(make_message(FORUM, 700, "релиз 3.0", sender=ALICE, minutes=200, reply_to=topic_header(501)))
    harness = make_harness(FakeTelegramClient([chat]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501, "limit": 200}
    data = await harness.call("search_messages", **topic, max_date="2026-12-01T15:20:00+00:00")
    assert data["count"] == 100
    assert message_ids(data)[-2:] == [600, 503]
    assert data["truncated"] is True
    assert "scan_note" in data
    assert search_limits(harness.client) == [100, 20]


def long_topic(count: int, **fields: Any) -> FakeTelegramClient:
    chat = forum_chat()
    chat.messages += [
        make_message(FORUM, 600 + i, f"релиз 2.{i}", minutes=10 + i, reply_to=topic_header(501), **fields)
        for i in range(count)
    ]
    return FakeTelegramClient([chat])


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(50, [*range(629, 599, -1), 503, 502]), (32, [*range(629, 599, -1), 503, 502]), (25, [*range(629, 604, -1)])],
)
async def test_search_inside_topic_goes_on_after_a_short_page(limit: int, expected: list[int]) -> None:
    client = long_topic(30, sender=ALICE)
    client.search_page_cap = 7
    harness = make_harness(client)
    data = await harness.call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501, limit=limit)
    assert message_ids(data) == expected
    assert data["truncated"] is False
    assert "scan_note" not in data
    assert len(search_limits(client)) == -(-len(expected) // 7)


async def test_search_inside_topic_local_sender_scan_goes_on_after_a_short_page() -> None:
    client = long_topic(30, sender=ALICE)
    client.chats[FORUM_ID].messages.append(
        make_message(FORUM, 504, "релиз от Боба", sender=STRANGER, minutes=6, reply_to=topic_header(501))
    )
    client.search_page_cap = 20
    harness = make_harness(client)
    data = await harness.call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501, from_user=77)
    assert message_ids(data) == [504]
    assert data["truncated"] is False


async def test_search_inside_topic_costs_one_more_request_when_count_ignores_max_date() -> None:
    harness = make_harness(FakeTelegramClient([releases_topic()]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    data = await harness.call("search_messages", **topic, max_date="2026-12-01T12:10:00+00:00")
    assert message_ids(data) == [503, 502]
    assert data["truncated"] is False
    assert len(search_limits(harness.client)) == 2


async def test_search_inside_topic_answer_without_count_is_complete() -> None:
    client = long_topic(3, sender=ALICE)
    search = client._search

    def complete(request: Any) -> Any:
        result = search(request)
        del result.count
        return result

    client._search = complete
    data = await make_harness(client).call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501)
    assert message_ids(data) == [602, 601, 600, 503, 502]
    assert data["truncated"] is False
    assert len(search_limits(client)) == 1


async def test_search_inside_topic_stops_when_telegram_repeats_a_page() -> None:
    client = long_topic(30, sender=ALICE)
    client.search_page_cap = 7
    search = client._search

    def repeated(request: Any) -> Any:
        request.offset_id = 0
        return search(request)

    client._search = repeated
    data = await make_harness(client).call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501)
    assert message_ids(data) == [*range(629, 622, -1)]
    assert data["truncated"] is True
    assert "scan_note" in data
    assert len(search_limits(client)) == 2


async def test_search_inside_topic_older_messages_on_a_full_page_do_not_mark_truncated() -> None:
    harness = make_harness(FakeTelegramClient([releases_topic()]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    data = await harness.call("search_messages", **topic, limit=3, min_date="2026-12-01T12:03:00+00:00")
    assert message_ids(data) == [506, 503]
    assert data["truncated"] is False
    assert "scan_note" not in data


async def test_thread_sender_scan_that_reaches_min_date_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = forum_chat()
    chat.messages += [
        make_message(FORUM, 518, "", sender=BOT, minutes=12, media=VOICE, reply_to=topic_header(501)),
        make_message(FORUM, 519, "", sender=BOT, minutes=15, media=VOICE, reply_to=topic_header(501)),
        make_message(FORUM, 520, "", sender=BOT, minutes=20, media=VOICE, reply_to=topic_header(501)),
        make_message(FORUM, 521, "", sender=ALICE, minutes=21, media=VOICE, reply_to=topic_header(501)),
    ]
    harness = make_harness(FakeTelegramClient([chat]))
    monkeypatch.setattr("tg_mcp.telegram.THREAD_SEARCH_LIMIT", 3)
    voice = {"chat_id": FORUM_ID, "thread_id": 501, "media_type": "voice", "from_user": 11}
    data = await harness.call("search_messages", **voice, min_date="2026-12-01T12:20:00+00:00")
    assert message_ids(data) == [520]
    assert data["truncated"] is False
    capped = await harness.call("search_messages", **voice, min_date="2026-12-01T12:10:00+00:00")
    assert message_ids(capped) == [520, 519]
    assert capped["truncated"] is True


async def test_search_inside_topic_without_query_returns_whole_topic(forum: Harness) -> None:
    data = await forum.call("search_messages", chat_id=FORUM_ID, thread_id=501)
    assert message_ids(data) == [503, 502]
    assert data["thread_id"] == 501
    assert [(r.q, r.top_msg_id) for r in forum.client.requests] == [("", 501)]


async def test_search_inside_topic_marks_full_page_below_limit_as_truncated() -> None:
    chat = forum_chat()
    chat.messages += [
        make_message(FORUM, 600 + i, f"релиз 2.{i}", sender=ALICE, minutes=10 + i, reply_to=topic_header(501))
        for i in range(99)
    ]
    harness = make_harness(FakeTelegramClient([chat]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    data = await harness.call("search_messages", **topic, limit=200)
    assert data["count"] == 100
    assert data["truncated"] is True
    assert "scan_note" in data
    exact = await harness.call("search_messages", **topic, limit=100)
    assert exact["count"] == 100
    assert exact["truncated"] is False
    assert "scan_note" not in exact


async def test_search_inside_topic_filters_unknown_sender_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = forum_chat()
    chat.messages.append(
        make_message(FORUM, 504, "релиз от Боба", sender=STRANGER, minutes=6, reply_to=topic_header(501))
    )
    harness = make_harness(FakeTelegramClient([chat]))
    topic = {"query": "релиз", "chat_id": FORUM_ID, "thread_id": 501}
    data = await harness.call("search_messages", **topic, from_user=77)
    assert [(m["id"], m["sender"]["name"]) for m in data["messages"]] == [(504, "Bob")]
    assert data["truncated"] is False
    assert "scan_note" not in data

    monkeypatch.setattr("tg_mcp.telegram.THREAD_SEARCH_LIMIT", 1)
    capped = await harness.call("search_messages", **topic, from_user=10)
    assert capped["messages"] == []
    assert capped["truncated"] is True
    assert "scan_note" in capped
    assert harness.client.forbidden_calls() == []


@pytest.mark.parametrize(
    "error",
    [
        errors.InputFilterInvalidError(request=None),
        errors.RpcCallFailError(request=None),
        ValueError("Request was unsuccessful 5 time(s)"),
    ],
    ids=["input_filter_invalid", "rpc_call_fail", "telethon_retries_exhausted"],
)
async def test_search_inside_thread_with_sender_and_media_falls_back_when_telegram_rejects_it(error: Exception) -> None:
    chat = forum_chat()
    chat.messages.append(make_message(FORUM, 505, "", sender=BOT, minutes=7, media=VOICE, reply_to=topic_header(501)))
    harness = make_harness(FakeTelegramClient([*default_chats(), chat]))
    harness.client.filter_from_error = error
    data = await harness.call("search_messages", chat_id=FORUM_ID, thread_id=501, media_type="voice", from_user=11)
    assert message_ids(data) == [505]
    assert data["truncated"] is False
    assert harness.client.call_names().count("SearchRequest") == 2


async def test_search_in_comments_with_sender_and_media_falls_back_like_live_telegram(blog: Harness) -> None:
    group = blog.client.chats[GROUP_ID]
    group.messages.append(make_message(GROUP, 906, "", sender=BOT, minutes=34, media=VOICE, reply_to=901))
    data = await blog.call("search_messages", chat_id=BLOG_ID, thread_id=801, media_type="voice", from_user=11)
    assert message_ids(data) == [906]
    assert [r.from_id is not None for r in blog.client.requests if isinstance(r, functions.messages.SearchRequest)] == [
        True,
        False,
    ]


async def test_thread_id_argument_errors(forum: Harness) -> None:
    with pytest.raises(ToolError, match="chat_id"):
        await forum.call("search_messages", query="x", thread_id=501)
    with pytest.raises(ToolError, match="thread_id"):
        await forum.call("get_messages", chat_id=ALICE_ID, thread_id=1)


async def test_thread_id_must_be_positive(forum: Harness) -> None:
    with pytest.raises(ToolError, match="thread_id"):
        await forum.call("get_messages", chat_id=FORUM_ID, thread_id=0)
    with pytest.raises(ToolError, match="thread_id"):
        await forum.call("search_messages", query="x", chat_id=FORUM_ID, thread_id=-1)
    assert forum.client.calls == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_messages", {"chat_id": FORUM_ID, "thread_id": 2**31}),
        ("search_messages", {"query": "x", "chat_id": FORUM_ID, "thread_id": 2**40}),
    ],
)
async def test_thread_id_above_int32_is_rejected_without_asking_telegram(forum: Harness, tool: str, args: dict) -> None:
    with pytest.raises(ToolError, match="thread_id"):
        await forum.call(tool, **args)
    assert forum.client.calls == []


async def test_largest_thread_id_reaches_telegram(forum: Harness) -> None:
    data = await forum.call("get_messages", chat_id=FORUM_ID, thread_id=2**31 - 1)
    assert data["messages"] == []
    assert data["thread_id"] == 2**31 - 1


async def test_search_inside_topic_retries_without_sender_only_when_sender_is_unresolved(forum: Harness) -> None:
    def broken(request: Any) -> Any:
        raise ValueError("broken answer")

    forum.client._search = broken
    with pytest.raises(ToolError, match="Внутренняя ошибка"):
        await forum.call("search_messages", query="релиз", chat_id=FORUM_ID, thread_id=501, from_user=10)
    assert forum.client.call_names().count("SearchRequest") == 1


async def test_thread_id_on_channel_returns_comments_from_discussion_group(blog: Harness) -> None:
    data = await blog.call("get_messages", chat_id=BLOG_ID, thread_id=801)
    assert data["chat"]["id"] == GROUP_ID
    assert [m["id"] for m in data["messages"]] == [903, 902]
    assert (data["channel"]["id"], data["post_id"]) == (BLOG_ID, 801)
    assert "thread_id" not in data
    assert blog.client.forbidden_calls() == []


async def test_comment_links_point_to_the_channel_post(blog: Harness) -> None:
    read = await blog.call("get_messages", chat_id=BLOG_ID, thread_id=801)
    assert [m["link"] for m in read["messages"]] == [
        "https://t.me/c/80/801?comment=903",
        "https://t.me/c/80/801?comment=902",
    ]
    around = await blog.call("get_messages", chat_id=BLOG_ID, thread_id=801, around_id=902, limit=2)
    assert {m["link"] for m in around["messages"]} == {m["link"] for m in read["messages"]}
    found = await blog.call("search_messages", query="второй", chat_id=BLOG_ID, thread_id=801)
    assert [m["link"] for m in found["messages"]] == ["https://t.me/c/80/801?comment=903"]


async def test_comment_links_of_a_public_channel_use_its_username() -> None:
    harness = make_harness(FakeTelegramClient([*default_chats(), *discussion_chats(PUBLIC)]))
    read = await harness.call("get_messages", chat_id=PUBLIC_ID, thread_id=801)
    assert read["messages"][0]["link"] == "https://t.me/publicchan/801?comment=903"
    found = await harness.call("search_messages", chat_id=PUBLIC_ID, thread_id=801, from_user=10)
    assert [m["link"] for m in found["messages"]] == ["https://t.me/publicchan/801?comment=902"]


async def test_discussion_group_read_directly_keeps_its_own_links(blog: Harness) -> None:
    data = await blog.call("get_messages", chat_id=GROUP_ID, limit=1)
    assert data["messages"][0]["link"] == "https://t.me/c/70/903"


async def test_discussion_root_is_message_with_smallest_id(blog: Harness) -> None:
    ref = await blog.gateway.thread(await blog.gateway.resolve(BLOG_ID), 801)
    assert (utils.get_peer_id(ref.entity), ref.top_id, ref.post_id) == (GROUP_ID, 901, 801)


async def test_post_shows_comments_count(blog: Harness) -> None:
    posts = {m["id"]: m for m in (await blog.call("get_messages", chat_id=BLOG_ID))["messages"]}
    assert posts[801]["comments_count"] == 2
    assert "comments_count" not in posts[802]


async def test_post_without_discussion_is_a_clear_error(blog: Harness) -> None:
    with pytest.raises(ToolError, match="нет обсуждения"):
        await blog.call("get_messages", chat_id=BLOG_ID, thread_id=802)


async def test_search_in_comments(blog: Harness) -> None:
    data = await blog.call("search_messages", query="второй", chat_id=BLOG_ID, thread_id=801)
    assert ([m["id"] for m in data["messages"]], data["chat"]["id"]) == ([903], GROUP_ID)


@pytest.mark.parametrize(
    "answer",
    [
        SimpleNamespace(messages=[], chats=[GROUP]),
        SimpleNamespace(messages=[make_message(GROUP, 901, "пост", sender=BLOG)], chats=[BLOG]),
    ],
    ids=["no_messages", "no_matching_chat"],
)
async def test_incomplete_discussion_answer_is_a_clear_error(blog: Harness, answer: Any) -> None:
    blog.client._discussion = lambda request: answer
    with pytest.raises(ToolError, match="У поста 801 нет обсуждения"):
        await blog.call("get_messages", chat_id=BLOG_ID, thread_id=801)
    assert "iter_messages" not in blog.client.call_names()
