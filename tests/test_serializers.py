from typing import Any

import pytest
from conftest import (
    ALICE,
    BASE,
    BLOG,
    DEV,
    FAMILY,
    FORUM,
    GROUP,
    NEWS,
    PUBLIC,
    PUBLIC_ID,
    make_message,
    topic_header,
)
from telethon import types
from telethon.extensions import markdown
from telethon.tl.types import MessageEntityBold, MessageEntityTextUrl

from tg_mcp.limits import to_json
from tg_mcp.serializers import (
    cut_markdown,
    lost_formatting,
    message_link,
    message_to_dict,
    shrink_message,
    write_result,
)
from tg_mcp.telegram import ThreadRef


def test_text_keeps_hidden_links_and_formatting() -> None:
    entities = [MessageEntityTextUrl(4, 5, "https://e.x/r"), MessageEntityBold(12, 3)]
    msg = make_message(DEV, 1, "см. отчёт и код", entities=entities)
    assert message_to_dict(msg, 4000)["text"] == "см. [отчёт](https://e.x/r) и **код**"


def test_entity_offsets_after_emoji_are_utf16() -> None:
    msg = make_message(DEV, 1, "😀 ссылка", entities=[MessageEntityTextUrl(3, 6, "https://e.x")])
    assert message_to_dict(msg, 4000)["text"] == "😀 [ссылка](https://e.x)"


def test_single_underscore_and_asterisk_are_untouched() -> None:
    assert message_to_dict(make_message(DEV, 1, "snake_case a*b"), 4000)["text"] == "snake_case a*b"


def test_truncation_counts_rendered_text_and_does_not_split_link() -> None:
    msg = make_message(DEV, 1, "a" * 90 + " ссылка", entities=[MessageEntityTextUrl(91, 6, "https://example.com/long")])
    item = message_to_dict(msg, 100)
    assert item["text"] == "a" * 90 + " …"
    assert item["text_truncated"] is True
    assert item["text_length"] == len("a" * 90 + " [ссылка](https://example.com/long)")


@pytest.mark.parametrize(
    ("text", "max_chars", "expected"),
    [
        ("ab [cd](https://e/x) tail", 5, "ab "),
        ("ab [cd](https://e/x) tail", 20, "ab [cd](https://e/x)"),
        ("see [line1\nline2](https://e/x) tail", 10, "see "),
        ("ab [cd](https://e/x_(y)) tail", 23, "ab "),
        ("ab [cd](https://e/x_(y)) tail", 24, "ab [cd](https://e/x_(y))"),
        ("ab [cd](https://e/x(y) tail", 12, "ab "),
        ("ab [cd](не ссылка) tail", 12, "ab [cd](не с"),
    ],
)
def test_cut_markdown_cuts_before_split_link(text: str, max_chars: int, expected: str) -> None:
    assert cut_markdown(text, max_chars) == expected


@pytest.mark.parametrize("budget", range(120, 260, 7))
def test_shrink_message_does_not_split_link(budget: int) -> None:
    link = "[a](https://example.com/x)"
    item = {"id": 1, "date": None, "text": f"{link} " * 50}
    shrunk = shrink_message(item, budget)
    text = shrunk["text"].removesuffix("…")
    assert item["text"].startswith(text)
    assert set(text.replace(link, "")) <= {" "}
    assert len(to_json(shrunk)) + 1 <= budget


def test_shrink_message_minimal_fallback_keeps_around_mark() -> None:
    item = {"id": 3, "date": None, "sender": {"name": "я" * 500}, "text": "x" * 100, "around": True}
    assert shrink_message(item, 10) == {
        "id": 3,
        "date": None,
        "text": "",
        "text_truncated": True,
        "text_length": 100,
        "around": True,
    }


def test_service_message_text_is_empty_string() -> None:
    msg = make_message(DEV, 1, action=types.MessageActionChatAddUser(users=[1]))
    assert message_to_dict(msg, 4000)["text"] == ""


@pytest.mark.parametrize(
    ("chat", "kwargs", "expected"),
    [
        (PUBLIC, {}, "https://t.me/publicchan/7"),
        (DEV, {}, "https://t.me/c/30/7"),
        (FORUM, {"reply_to": topic_header(501)}, "https://t.me/c/50/501/7"),
        (FORUM, {}, "https://t.me/c/50/7"),
        (ALICE, {}, None),
        (FAMILY, {}, None),
    ],
)
def test_message_link(chat: Any, kwargs: dict[str, Any], expected: str | None) -> None:
    msg = make_message(chat, 7, "x", **kwargs)
    assert message_link(msg, chat) == expected
    assert message_to_dict(msg, 4000).get("link") == expected


@pytest.mark.parametrize(
    ("channel", "post"),
    [(PUBLIC, "https://t.me/publicchan/801"), (BLOG, "https://t.me/c/80/801")],
)
def test_comment_links_are_built_from_the_channel_post(channel: Any, post: str) -> None:
    thread = ThreadRef(GROUP, 901, channel=channel, post_id=801)
    comment = make_message(GROUP, 903, "x", reply_to=901)
    assert message_link(comment, GROUP, thread) == f"{post}?comment=903"
    assert message_to_dict(comment, 4000, chat=GROUP, thread=thread)["link"] == f"{post}?comment=903"
    assert write_result(comment, GROUP, thread)["link"] == f"{post}?comment=903"
    assert message_link(make_message(GROUP, 901, "пост"), GROUP, thread) == post


def test_forum_thread_links_are_unchanged() -> None:
    thread = ThreadRef(FORUM, 501)
    message = make_message(FORUM, 7, "x", reply_to=topic_header(501))
    assert message_link(message, FORUM, thread) == "https://t.me/c/50/501/7"


def test_link_uses_active_collectible_username() -> None:
    chat = types.Channel(
        id=61,
        title="C",
        photo=types.ChatPhotoEmpty(),
        date=BASE,
        broadcast=True,
        usernames=[types.Username(username="col", active=True)],
    )
    assert message_link(make_message(chat, 3, "x"), chat) == "https://t.me/col/3"


def test_plain_message_has_no_optional_fields() -> None:
    item = message_to_dict(make_message(ALICE, 1, "привет", sender=ALICE), 4000)
    assert set(item) == {"id", "date", "sender", "text", "reply_to"}


def test_message_details() -> None:
    msg = make_message(
        NEWS,
        9,
        "пост",
        fwd_from=types.MessageFwdHeader(date=BASE, from_id=types.PeerChannel(60), from_name="Автор"),
        reactions=types.MessageReactions(
            results=[
                types.ReactionCount(reaction=types.ReactionEmoji(emoticon="👍"), count=3),
                types.ReactionCount(reaction=types.ReactionCustomEmoji(document_id=1), count=1),
            ]
        ),
        views=120,
        edit_date=BASE,
        pinned=True,
        post_author="Редактор",
        replies=types.MessageReplies(replies=2, replies_pts=0, comments=True),
    )
    item = message_to_dict(msg, 4000)
    assert item["forwarded_from"] == {"id": PUBLIC_ID, "name": "Автор", "date": "2026-12-01T12:00:00+00:00"}
    assert item["reactions"] == [{"emoji": "👍", "count": 3}, {"emoji": "custom", "count": 1}]
    assert (item["views"], item["pinned"], item["post_author"], item["comments_count"]) == (120, True, "Редактор", 2)
    assert item["edit_date"] == "2026-12-01T12:00:00+00:00"
    assert "forwarded" not in item


def test_outgoing_private_message_without_from_id_has_out_flag_and_no_sender() -> None:
    msg = make_message(ALICE, 2, "мой", out=True)
    assert msg.sender_id is None
    item = message_to_dict(msg, 4000)
    assert (item["sender"], item["out"]) == (None, True)


def test_topic_id_in_forum() -> None:
    assert message_to_dict(make_message(FORUM, 7, "x", reply_to=topic_header(501, reply_to=6)), 4000)["topic_id"] == 501
    assert message_to_dict(make_message(FORUM, 8, "x"), 4000)["topic_id"] == 1


ROUND_TRIP = [
    types.MessageEntityBold(0, 3),
    types.MessageEntityItalic(0, 3),
    types.MessageEntityStrike(0, 3),
    types.MessageEntityCode(0, 3),
    types.MessageEntityPre(0, 3, ""),
    types.MessageEntityTextUrl(0, 3, "https://e.x"),
]
AUTO_DETECTED = [
    types.MessageEntityUrl(0, 3),
    types.MessageEntityMention(0, 3),
    types.MessageEntityHashtag(0, 3),
    types.MessageEntityCashtag(0, 3),
    types.MessageEntityBotCommand(0, 3),
    types.MessageEntityEmail(0, 3),
    types.MessageEntityPhone(0, 3),
    types.MessageEntityBankCard(0, 3),
]


@pytest.mark.parametrize("entity", ROUND_TRIP, ids=lambda e: type(e).__name__)
def test_markdown_round_trip_keeps_entity_type(entity: Any) -> None:
    _, parsed = markdown.parse(markdown.unparse("abc def", [entity]))
    assert [type(e) for e in parsed] == [type(entity)]


@pytest.mark.parametrize(
    ("entities", "lost"),
    [
        ([*ROUND_TRIP, types.MessageEntityMentionName(0, 3, 10), *AUTO_DETECTED], []),
        (
            [types.MessageEntitySpoiler(0, 1), types.MessageEntityBlockquote(2, 1), types.MessageEntitySpoiler(4, 1)],
            ["спойлер", "цитата"],
        ),
        (
            [types.MessageEntityUnderline(0, 1), types.MessageEntityCustomEmoji(2, 1, document_id=5)],
            ["подчёркивание", "кастомные эмодзи"],
        ),
        ([types.MessageEntityPre(0, 3, "python")], ["язык блока кода"]),
        ([types.MessageEntityTonAddress(0, 3)], ["TonAddress"]),
    ],
)
def test_lost_formatting_names_what_markdown_cannot_carry(entities: list[Any], lost: list[str]) -> None:
    assert lost_formatting(make_message(DEV, 1, "a b c d e f", entities=entities)) == lost
    assert lost_formatting(make_message(DEV, 1, "без разметки")) == []
