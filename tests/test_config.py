import pytest
from conftest import BOT_TOKEN, HOST, FakeTelegramClient, make_env, make_settings

from tg_mcp.app import build_app
from tg_mcp.auth import AuthMode
from tg_mcp.config import ConfigError, load_settings
from tg_mcp.telegram import TelegramGateway


def test_defaults() -> None:
    settings = make_settings()
    assert settings.api_id == 12345
    assert settings.allowed_chats is None
    assert settings.rate_limit_per_min == 60
    assert settings.max_text_chars == 10_000
    assert settings.max_response_chars == 100_000
    assert settings.flood_wait_max == 30
    assert settings.tool_timeout == 200
    assert settings.auth_mode is AuthMode.SECRET_PATH
    assert settings.port == 8000
    assert settings.allowed_hosts[0] == HOST
    assert "localhost:*" in settings.allowed_hosts
    assert f"https://{HOST}" in settings.allowed_origins
    assert settings.api_key is None
    assert settings.media_max_bytes == 20 * 1024 * 1024
    assert settings.media_image_max_bytes == 100_000
    assert settings.alert_bot_token is None
    assert settings.alert_chat_id is None


@pytest.mark.parametrize("name", ["TG_API_ID", "TG_API_HASH", "TG_SESSION", "MCP_SECRET_PATH"])
def test_required_variables(name: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_settings(make_env(**{name: None}))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"TG_API_ID": "abc"}, "TG_API_ID"),
        ({"MCP_SECRET_PATH": "short"}, "не короче 32"),
        ({"MCP_SECRET_PATH": "a" * 32 + "/x"}, "латиницу"),
        ({"MCP_SECRET_PATH": "a" * 32 + "?x"}, "латиницу"),
        ({"LOG_LEVEL": "LOUD"}, "LOG_LEVEL"),
        ({"ALLOWED_CHATS": "123,abc"}, "ALLOWED_CHATS"),
        ({"ALLOWED_CHATS": ","}, "ALLOWED_CHATS"),
        ({"ALLOWED_CHATS": " ; , "}, "ALLOWED_CHATS"),
        ({"TOOL_TIMEOUT": "0"}, "TOOL_TIMEOUT"),
        ({"MCP_API_KEY": "short"}, "MCP_API_KEY"),
        ({"AUTH_MODE": "magic"}, "AUTH_MODE"),
        ({"RATE_LIMIT_PER_MIN": "-1"}, "RATE_LIMIT_PER_MIN"),
        ({"MAX_RESPONSE_CHARS": "100"}, "MAX_RESPONSE_CHARS"),
        ({"MAX_TEXT_CHARS": "50000"}, "MAX_TEXT_CHARS"),
        ({"FLOOD_WAIT_MAX": "1000"}, "FLOOD_WAIT_MAX"),
        ({"PORT": "0"}, "PORT"),
        ({"MEDIA_MAX_BYTES": "0"}, "MEDIA_MAX_BYTES"),
        ({"MEDIA_MAX_BYTES": "abc"}, "MEDIA_MAX_BYTES"),
        ({"MEDIA_MAX_BYTES": str(200 * 1024 * 1024 + 1)}, "MEDIA_MAX_BYTES"),
        ({"MEDIA_IMAGE_MAX_BYTES": "0"}, "MEDIA_IMAGE_MAX_BYTES"),
        ({"ALERT_BOT_TOKEN": BOT_TOKEN}, "ALERT_BOT_TOKEN и ALERT_CHAT_ID задаются вместе"),
        ({"ALERT_CHAT_ID": "42"}, "ALERT_BOT_TOKEN и ALERT_CHAT_ID задаются вместе"),
        ({"ALERT_BOT_TOKEN": "abc", "ALERT_CHAT_ID": "42"}, "ALERT_BOT_TOKEN: ожидается токен бота от @BotFather"),
        ({"ALERT_BOT_TOKEN": "123456:" + "A" * 29, "ALERT_CHAT_ID": "42"}, "@BotFather"),
        ({"ALERT_BOT_TOKEN": "bot123456:" + "A" * 35, "ALERT_CHAT_ID": "42"}, "@BotFather"),
        ({"ALERT_BOT_TOKEN": "123456:" + "A" * 34 + "/", "ALERT_CHAT_ID": "42"}, "@BotFather"),
        ({"ALERT_BOT_TOKEN": BOT_TOKEN, "ALERT_CHAT_ID": "me"}, "ALERT_CHAT_ID должно быть целым"),
        ({"ALERT_BOT_TOKEN": BOT_TOKEN, "ALERT_CHAT_ID": "4.2"}, "ALERT_CHAT_ID должно быть целым"),
    ],
)
def test_invalid_values(overrides: dict, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_settings(make_env(**overrides))


def test_alert_bot_settings() -> None:
    settings = make_settings(ALERT_BOT_TOKEN=f" {BOT_TOKEN} ", ALERT_CHAT_ID=" -1001234567890 ")
    assert settings.alert_bot_token == BOT_TOKEN
    assert settings.alert_chat_id == -1001234567890
    assert BOT_TOKEN in settings.secrets()
    assert make_settings(ALERT_BOT_TOKEN=" ", ALERT_CHAT_ID="").alert_bot_token is None


def test_allowed_chats_parsing() -> None:
    settings = make_settings(ALLOWED_CHATS=" -1001234567890, 42;-20  7 ")
    assert settings.allowed_chats == frozenset({-1001234567890, 42, -20, 7})
    assert make_settings(ALLOWED_CHATS="  ").allowed_chats is None


def test_log_level_is_case_insensitive() -> None:
    assert make_settings(LOG_LEVEL="debug").log_level == "DEBUG"


def test_explicit_allowed_hosts() -> None:
    settings = make_settings(MCP_ALLOWED_HOSTS="a.example.com, b.example.com:8443")
    assert settings.allowed_hosts == ("a.example.com", "b.example.com:8443")


def test_host_names_are_lowercased() -> None:
    assert make_settings(DOMAIN="TG.Example.COM").allowed_hosts[0] == "tg.example.com"
    explicit = make_settings(MCP_ALLOWED_HOSTS="Tg.Polen.Keenetic.PRO, 192.168.1.60:38086")
    assert explicit.allowed_hosts == ("tg.polen.keenetic.pro", "192.168.1.60:38086")
    assert "https://tg.polen.keenetic.pro" in explicit.allowed_origins


def test_without_domain_only_local_hosts() -> None:
    settings = make_settings(DOMAIN=None)
    assert all("localhost" in h or "127.0.0.1" in h or "::1" in h for h in settings.allowed_hosts)


def test_oauth_mode_is_reserved_for_v2() -> None:
    settings = make_settings(AUTH_MODE="oauth")
    gateway = TelegramGateway(FakeTelegramClient(), allowed_chats=None, flood_wait_max=30)
    with pytest.raises(NotImplementedError, match="v2"):
        build_app(settings, gateway)
