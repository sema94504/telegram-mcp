from typing import Any

import pytest
import uvicorn
from conftest import INITIALIZE, MCP_HEADERS, SECRET, FakeTelegramClient, http_client, make_env, rpc
from telethon import errors

from tg_mcp import __main__ as entry
from tg_mcp.config import Settings, load_settings
from tg_mcp.telegram import StartupError, TelegramGateway, create_client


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
    assert alerts == ["AuthKeyUnregisteredError"]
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


def gateway_with_alerts(client: FakeTelegramClient) -> tuple[TelegramGateway, list[str]]:
    alerts: list[str] = []

    async def on_invalid(reason: str) -> None:
        alerts.append(reason)

    gateway = TelegramGateway(
        client, allowed_chats=None, flood_wait_max=30, startup_timeout=0.5, on_session_invalid=on_invalid
    )
    return gateway, alerts


@pytest.mark.parametrize(
    "error",
    [errors.AuthKeyUnregisteredError(request=None), errors.SessionPasswordNeededError(request=None)],
    ids=["session_error", "other_401"],
)
async def test_auth_error_on_session_check_starts_degraded_with_its_name(error: errors.RPCError) -> None:
    client = FakeTelegramClient()
    client.op_errors["GetStateRequest"] = error
    gateway, alerts = gateway_with_alerts(client)
    await gateway.start()
    name = type(error).__name__
    assert (alerts, gateway.session_error) == ([name], name)
    assert client.call_names() == ["connect", "GetStateRequest", "disconnect"]


@pytest.mark.parametrize(
    ("error", "on_connect"),
    [
        (errors.FloodWaitError(request=None, capture=30), False),
        (errors.ApiIdInvalidError(request=None), False),
        (errors.AuthKeyNotFound(), False),
        (errors.AuthKeyNotFound(), True),
    ],
    ids=["flood_wait", "non_auth_rpc_error", "auth_key_not_found", "auth_key_not_found_on_connect"],
)
async def test_transient_or_non_auth_error_fails_startup_without_degrading(error: Exception, on_connect: bool) -> None:
    client = FakeTelegramClient()
    if on_connect:
        client.connect_error = error
    else:
        client.op_errors["GetStateRequest"] = error
    gateway, alerts = gateway_with_alerts(client)
    with pytest.raises(StartupError, match=type(error).__name__):
        await gateway.start()
    assert (alerts, gateway.session_error) == ([], None)
    assert client.call_names()[-1] == "disconnect"


async def test_flood_wait_on_session_check_stops_the_server_for_a_restart() -> None:
    client, alerts = FakeTelegramClient(), []
    client.flood["GetStateRequest"] = [30]

    async def on_invalid(reason: str) -> None:
        alerts.append(reason)

    with pytest.raises(RuntimeError, match="FloodWaitError"):
        async with http_client(client, on_session_invalid=on_invalid):
            pass
    assert alerts == []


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
        assert client.call_names()[:3] == ["connect", "GetStateRequest", "get_dialogs"]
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


def test_a_running_download_does_not_hold_the_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    options: dict[str, Any] = {}
    monkeypatch.setattr(entry, "load_settings", lambda: load_settings(make_env()))
    monkeypatch.setattr(entry, "setup_logging", lambda *args: None)
    monkeypatch.setattr(entry, "create_client", lambda settings: FakeTelegramClient())
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: options.update(kwargs))
    assert entry.main() == 0
    assert 0 < options["timeout_graceful_shutdown"] < 10
