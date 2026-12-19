import pytest
from conftest import INITIALIZE, MCP_HEADERS, SECRET, FakeTelegramClient, http_client, rpc
from telethon import errors

from tg_mcp.config import Settings
from tg_mcp.telegram import StartupError, create_client


async def test_unauthorized_session_starts_degraded_and_alerts_once() -> None:
    client, alerts = FakeTelegramClient(authorized=False), []

    async def on_invalid(reason: str) -> None:
        alerts.append(reason)

    async with http_client(client, on_session_invalid=on_invalid) as (http, _):
        await http.post(f"/mcp/{SECRET}", headers=MCP_HEADERS, json=INITIALIZE)
        call = rpc("tools/call", {"name": "list_dialogs", "arguments": {}}, request_id=2)
        body = (await http.post(f"/mcp/{SECRET}", headers=MCP_HEADERS, json=call)).json()
    assert body["result"]["isError"] is True
    assert "login.py" in body["result"]["content"][0]["text"]
    assert alerts == ["not_authorized"]
    assert client.forbidden_calls() == []
    assert "disconnect" in client.call_names()
    assert "iter_dialogs" not in client.call_names()


async def test_duplicated_auth_key_on_connect_starts_degraded() -> None:
    client, alerts = FakeTelegramClient(), []
    client.connect_error = errors.AuthKeyDuplicatedError(request=None)

    async def on_invalid(reason: str) -> None:
        alerts.append(reason)

    async with http_client(client, on_session_invalid=on_invalid):
        pass
    assert alerts == ["AuthKeyDuplicatedError"]


async def test_connection_error_fails_startup_with_clear_message() -> None:
    client = FakeTelegramClient()
    client.connect_error = ConnectionError("Connection to Telegram failed 3 time(s)")
    with pytest.raises(RuntimeError, match="Нет связи с Telegram"):
        async with http_client(client):
            pass


async def test_hanging_connect_times_out() -> None:
    client = FakeTelegramClient()
    client.connect_hangs = True
    with pytest.raises(RuntimeError, match="Нет ответа от Telegram"):
        async with http_client(client):
            pass


async def test_warmup_failure_is_not_fatal() -> None:
    client = FakeTelegramClient()
    client.flood["get_dialogs"] = [10_000]
    async with http_client(client):
        pass
    assert "get_dialogs" in client.call_names()


async def test_startup_warms_entity_cache_and_disconnects_on_shutdown() -> None:
    client = FakeTelegramClient()
    async with http_client(client):
        assert client.call_names()[:3] == ["connect", "is_user_authorized", "get_dialogs"]
    assert client.call_names()[-1] == "disconnect"


def test_broken_session_string_is_reported() -> None:
    settings = Settings(api_id=1, api_hash="h", session="not-a-session", secret_path="s" * 32)
    with pytest.raises(StartupError, match="login.py"):
        create_client(settings)


def test_client_is_configured_for_read_only_use() -> None:
    settings = Settings(api_id=1, api_hash="h", session="", secret_path="s" * 32)
    client = create_client(settings)
    assert client.flood_sleep_threshold == 0
    assert client.is_connected() is False
