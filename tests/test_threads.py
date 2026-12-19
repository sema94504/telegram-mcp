import json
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
    VOICE,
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


async def test_search_inside_topic_with_sender_and_media_falls_back_on_rpc_call_fail() -> None:
    chat = forum_chat()
    chat.messages.append(make_message(FORUM, 505, "", sender=BOT, minutes=7, media=VOICE, reply_to=topic_header(501)))
    harness = make_harness(FakeTelegramClient([*default_chats(), chat]))
    harness.client.filter_from_fails = True
    data = await harness.call("search_messages", chat_id=FORUM_ID, thread_id=501, media_type="voice", from_user=11)
    assert message_ids(data) == [505]
    assert harness.client.call_names().count("SearchRequest") == 2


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


async def test_thread_id_on_channel_returns_comments_from_discussion_group(blog: Harness) -> None:
    data = await blog.call("get_messages", chat_id=BLOG_ID, thread_id=801)
    assert data["chat"]["id"] == GROUP_ID
    assert [m["id"] for m in data["messages"]] == [903, 902]
    assert (data["channel"]["id"], data["post_id"]) == (BLOG_ID, 801)
    assert "thread_id" not in data
    assert blog.client.forbidden_calls() == []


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
