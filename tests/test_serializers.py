import pytest
from conftest import DEV, make_message
from telethon import types
from telethon.tl.types import MessageEntityBold, MessageEntityTextUrl

from tg_mcp.limits import to_json
from tg_mcp.serializers import cut_markdown, message_to_dict, shrink_message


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


def test_service_message_text_is_empty_string() -> None:
    msg = make_message(DEV, 1, action=types.MessageActionChatAddUser(users=[1]))
    assert message_to_dict(msg, 4000)["text"] == ""
