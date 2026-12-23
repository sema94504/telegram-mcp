import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from conftest import (
    ALICE_ID,
    DEV_ID,
    FORUM_ID,
    FakeTelegramClient,
    default_chats,
    forum_chat,
    http_client,
    make_harness,
    make_pdf,
)
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors

from tg_mcp import telegram
from tg_mcp.telegram import SESSION_ERRORS, SessionInvalid

LOGIN = "Сессия Telegram недействительна: запустите login.py"


def recorder() -> tuple[list[str], Callable[[str], Awaitable[None]]]:
    alerts: list[str] = []

    async def on_invalid(reason: str) -> None:
        await asyncio.sleep(0)
        alerts.append(reason)

    return alerts, on_invalid


async def test_session_revoked_during_work_switches_to_degraded() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.op_errors["iter_messages"] = errors.AuthKeyUnregisteredError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("get_messages", chat_id=ALICE_ID)
    calls_before = len(h.client.calls)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert [name for name, _ in h.client.calls[calls_before:]] == []
    assert alerts == ["AuthKeyUnregisteredError"]
    assert h.gateway.session_error == "AuthKeyUnregisteredError"


async def test_session_error_on_reconnect_switches_to_degraded() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.connected = False
    h.client.connect_error = errors.AuthKeyDuplicatedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert alerts == ["AuthKeyDuplicatedError"]
    assert h.client.call_names().count("connect") == 1
    assert "iter_dialogs" not in h.client.call_names()


async def test_network_error_on_reconnect_is_still_unavailable_not_degraded() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.connected = False
    h.client.connect_error = OSError("down")
    with pytest.raises(ToolError) as excinfo:
        await h.call("list_dialogs")
    assert "login.py" not in str(excinfo.value)
    assert (alerts, h.gateway.session_error) == ([], None)


@pytest.mark.parametrize("on_reconnect", [False, True], ids=["request", "reconnect"])
async def test_auth_key_not_found_is_retryable_not_degraded(on_reconnect: bool) -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    if on_reconnect:
        h.client.connected = False
        h.client.connect_error = errors.AuthKeyNotFound()
    else:
        h.client.op_errors["iter_dialogs"] = errors.AuthKeyNotFound()
    with pytest.raises(ToolError) as excinfo:
        await h.call("list_dialogs")
    assert str(excinfo.value).endswith(": Нет связи с Telegram, повторите позже")
    assert (alerts, h.gateway.session_error) == ([], None)


async def test_revoked_session_fails_multi_chat_tool_as_a_whole() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.peer_errors[DEV_ID] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("get_unread")
    assert alerts == ["SessionRevokedError"]


@pytest.mark.parametrize(
    ("tool", "args", "env"),
    [
        ("get_recent", {"since": "2026-12-01"}, {}),
        ("search_messages", {"query": "deploy"}, {"ALLOWED_CHATS": f"{ALICE_ID},{DEV_ID}"}),
    ],
    ids=["get_recent", "search_allowed_chats"],
)
async def test_revoked_session_fails_other_multi_chat_tools_as_a_whole(
    tool: str, args: dict[str, Any], env: dict[str, str]
) -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid, **env)
    h.client.peer_errors[DEV_ID] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call(tool, **args)
    assert alerts == ["SessionRevokedError"]


async def test_revoked_session_found_while_asking_for_own_id_is_reported() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.op_errors["GetUsersRequest"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("search_messages", query="deploy", chat_id=DEV_ID, from_user="me")
    assert alerts == ["SessionRevokedError"]
    assert h.gateway.session_error == "SessionRevokedError"


async def test_own_id_is_asked_once() -> None:
    h = make_harness()
    assert [await h.gateway.self_id(), await h.gateway.self_id()] == [1, 1]
    assert h.client.call_names() == ["GetUsersRequest"]


async def test_concurrent_calls_send_one_alert() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.op_errors["iter_messages"] = errors.AuthKeyDuplicatedError(request=None)
    results = await asyncio.gather(
        h.raw("get_messages", chat_id=ALICE_ID), h.raw("get_messages", chat_id=DEV_ID), return_exceptions=True
    )
    assert all(isinstance(r, ToolError) for r in results)
    assert len(alerts) == 1


async def test_call_in_flight_when_session_is_marked_invalid_gets_the_same_error() -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.hang_peers.add(DEV_ID)
    h.client.op_errors["iter_dialogs"] = errors.AuthKeyUnregisteredError(request=None)
    in_flight = asyncio.create_task(h.raw("get_messages", chat_id=DEV_ID))
    while not h.client.pending:
        await asyncio.sleep(0)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    with pytest.raises(ToolError, match="login.py"):
        await asyncio.wait_for(in_flight, 1)
    assert alerts == ["AuthKeyUnregisteredError"]


class DroppedAfterInvalidation(FakeTelegramClient):
    def __init__(self) -> None:
        super().__init__()
        self.invalidated = asyncio.Event()

    async def get_entity(self, peer: int) -> Any:
        self._record("get_entity", peer=peer)
        await self.invalidated.wait()
        raise ConnectionError("Cannot send requests while disconnected")


async def test_connection_dropped_by_invalidation_is_reported_as_invalid_session() -> None:
    client = DroppedAfterInvalidation()
    h = make_harness(client)
    client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    in_flight = asyncio.create_task(h.gateway.resolve(DEV_ID))
    while "get_entity" not in client.call_names():
        await asyncio.sleep(0)
    with pytest.raises(SessionInvalid):
        await h.gateway.dialogs(10)
    client.invalidated.set()
    with pytest.raises(SessionInvalid):
        await asyncio.wait_for(in_flight, 1)


async def test_real_cancellation_is_not_turned_into_an_error() -> None:
    h = make_harness()
    h.client.hang_peers.add(DEV_ID)
    h.client.op_errors["iter_dialogs"] = errors.AuthKeyUnregisteredError(request=None)
    in_flight = asyncio.create_task(h.gateway.resolve(DEV_ID))
    while not h.client.pending:
        await asyncio.sleep(0)
    with pytest.raises(SessionInvalid):
        await h.gateway.dialogs(10)
    in_flight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await in_flight


async def test_without_alerter_only_logs(caplog: pytest.LogCaptureFixture) -> None:
    h = make_harness()
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert "telegram session invalid: SessionRevokedError" in caplog.text


async def test_failing_alert_does_not_break_the_error_message(caplog: pytest.LogCaptureFixture) -> None:
    async def broken(reason: str) -> None:
        raise RuntimeError("boom")

    h = make_harness(on_session_invalid=broken)
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert "RuntimeError" in caplog.text
    assert "boom" not in caplog.text


async def test_alert_is_not_cancelled_with_the_call() -> None:
    started, release, done, alerts = asyncio.Event(), asyncio.Event(), asyncio.Event(), []

    async def slow(reason: str) -> None:
        started.set()
        await release.wait()
        alerts.append(reason)
        done.set()

    h = make_harness(on_session_invalid=slow)
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    call = asyncio.create_task(h.raw("list_dialogs"))
    await asyncio.wait_for(started.wait(), 1)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    release.set()
    await asyncio.wait_for(done.wait(), 1)
    assert alerts == ["SessionRevokedError"]
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert alerts == ["SessionRevokedError"]


async def test_slow_alert_does_not_turn_the_error_into_a_timeout() -> None:
    release = asyncio.Event()

    async def slow(reason: str) -> None:
        await release.wait()

    h = make_harness(on_session_invalid=slow, tool_timeout=1)
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    release.set()


async def test_stop_cancels_a_hanging_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram, "ALERT_WAIT", 0.01)
    monkeypatch.setattr(telegram, "STOP_ALERT_WAIT", 0.01)
    finished = asyncio.Event()

    async def hanging(reason: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    h = make_harness(on_session_invalid=hanging)
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    assert not finished.is_set()
    await h.gateway.stop()
    assert finished.is_set()


async def test_stop_lets_an_alert_in_flight_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram, "ALERT_WAIT", 0.01)
    sent: list[str] = []

    async def slow(reason: str) -> None:
        await asyncio.sleep(0.05)
        sent.append(reason)

    h = make_harness(on_session_invalid=slow)
    h.client.op_errors["iter_dialogs"] = errors.SessionRevokedError(request=None)
    with pytest.raises(ToolError, match="login.py"):
        await h.call("list_dialogs")
    await h.gateway.stop()
    assert sent == ["SessionRevokedError"]


async def test_hanging_alert_does_not_block_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram, "ALERT_WAIT", 0.01)
    release, done = asyncio.Event(), asyncio.Event()

    async def hanging(reason: str) -> None:
        await release.wait()
        done.set()

    async with http_client(FakeTelegramClient(authorized=False), on_session_invalid=hanging):
        assert not done.is_set()
        release.set()
        await asyncio.wait_for(done.wait(), 1)


def tool_client() -> FakeTelegramClient:
    client = FakeTelegramClient([*default_chats(), forum_chat()])
    client.chats[DEV_ID].files[103] = make_pdf("report")
    return client


@pytest.mark.parametrize(
    ("tool", "args", "op"),
    [
        ("get_chat_info", {"chat_id": DEV_ID}, "get_participants"),
        ("list_topics", {"chat_id": FORUM_ID}, "GetForumTopicsRequest"),
        ("search_messages", {"query": "deploy"}, "iter_messages"),
        ("get_media", {"chat_id": DEV_ID, "message_id": 103}, "download_media"),
        ("get_media", {"chat_id": DEV_ID, "message_id": 102}, "TranscribeAudioRequest"),
        ("get_file_link", {"chat_id": DEV_ID, "message_id": 103}, "get_messages"),
        ("send_message", {"chat_id": ALICE_ID, "text": "ок"}, "send_message"),
        ("save_draft", {"chat_id": ALICE_ID, "text": "ок"}, "SaveDraftRequest"),
        ("edit_message", {"chat_id": ALICE_ID, "message_id": 2, "text": "ок"}, "edit_message"),
        ("delete_messages", {"chat_id": ALICE_ID, "message_ids": [2]}, "delete_messages"),
    ],
    ids=[
        "read_chat_info",
        "read_topics",
        "read_search",
        "media_download",
        "media_transcription",
        "file_link",
        "write_send",
        "write_draft",
        "write_edit",
        "write_delete",
    ],
)
async def test_every_tool_family_reports_invalid_session(tool: str, args: dict[str, Any], op: str) -> None:
    alerts, on_invalid = recorder()
    h = make_harness(tool_client(), on_session_invalid=on_invalid)
    h.client.op_errors[op] = errors.AuthKeyUnregisteredError(request=None)
    with pytest.raises(ToolError) as excinfo:
        await h.call(tool, **args)
    assert str(excinfo.value).endswith(f": {LOGIN}")
    assert alerts == ["AuthKeyUnregisteredError"]


@pytest.mark.parametrize("error", SESSION_ERRORS, ids=lambda cls: cls.__name__)
async def test_each_session_error_switches_to_degraded(error: type[errors.RPCError]) -> None:
    alerts, on_invalid = recorder()
    h = make_harness(on_session_invalid=on_invalid)
    h.client.op_errors["get_entity"] = error(request=None)
    with pytest.raises(SessionInvalid, match="login.py"):
        await h.gateway.resolve(ALICE_ID)
    h.client.calls.clear()
    with pytest.raises(SessionInvalid):
        await h.gateway.dialogs(10)
    assert h.client.calls == []
    assert (alerts, h.gateway.session_error) == ([error.__name__], error.__name__)
