import pytest
from conftest import FakeTelegramClient, http_client

from tg_mcp.config import Settings
from tg_mcp.telegram import StartupError, create_client


async def test_unauthorized_session_fails_startup_without_login() -> None:
    client = FakeTelegramClient(authorized=False)
    with pytest.raises(RuntimeError, match="login.py"):
        async with http_client(client):
            pass
    assert client.forbidden_calls() == []
    assert "disconnect" in client.call_names()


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
