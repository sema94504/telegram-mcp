import asyncio
import io
import json
import logging
import urllib.error
import urllib.request

import pytest
from conftest import BOT_TOKEN, make_settings

from tg_mcp.alerts import Alerter, build_alerter

TOKEN = BOT_TOKEN


async def test_alert_posts_to_bot_api() -> None:
    sent: list[tuple[str, dict]] = []

    async def post(url: str, body: bytes) -> None:
        sent.append((url, json.loads(body)))

    await Alerter(TOKEN, 42, post=post).session_invalid("AuthKeyUnregisteredError")
    assert sent[0][0] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert sent[0][1]["chat_id"] == 42
    assert "login.py" in sent[0][1]["text"] and "AuthKeyUnregisteredError" in sent[0][1]["text"]


async def test_alert_text_and_body() -> None:
    sent: list[dict] = []

    async def post(url: str, body: bytes) -> None:
        sent.append(json.loads(body))

    await Alerter(TOKEN, -1001234567890, post=post).session_invalid("SessionRevokedError")
    assert sent == [
        {
            "chat_id": -1001234567890,
            "text": "tg-mcp: сессия Telegram недействительна (SessionRevokedError). Сервер работает в деградированном "
            "режиме: запустите login.py, обновите TG_SESSION и перезапустите контейнер.",
        }
    ]


async def test_alert_success_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="tg_mcp.alerts")

    async def post(url: str, body: bytes) -> None:
        return None

    await Alerter(TOKEN, 42, post=post).session_invalid("x")
    assert "alert sent" in caplog.text
    assert "alert failed" not in caplog.text


async def test_alert_failure_is_logged_without_token(caplog: pytest.LogCaptureFixture) -> None:
    async def post(url: str, body: bytes) -> None:
        raise OSError(f"cannot reach {url}")

    await Alerter(TOKEN, 42, post=post).session_invalid("x")
    assert "alert failed: OSError" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("status", [401, 403])
async def test_alert_http_failure_logs_status(caplog: pytest.LogCaptureFixture, status: int) -> None:
    async def post(url: str, body: bytes) -> None:
        raise urllib.error.HTTPError(url, status, f"rejected {url}", None, None)

    await Alerter(TOKEN, 42, post=post).session_invalid("x")
    assert f"alert failed: HTTPError status={status}" in caplog.text
    assert TOKEN not in caplog.text


async def test_hanging_alert_gives_up_after_timeout(caplog: pytest.LogCaptureFixture) -> None:
    async def post(url: str, body: bytes) -> None:
        await asyncio.Event().wait()

    await asyncio.wait_for(Alerter(TOKEN, 42, post=post, timeout=0.01).session_invalid("x"), 1)
    assert "alert failed: TimeoutError" in caplog.text


def test_build_alerter_is_optional() -> None:
    assert build_alerter(make_settings()) is None
    assert isinstance(build_alerter(make_settings(ALERT_BOT_TOKEN=TOKEN, ALERT_CHAT_ID="42")), Alerter)


async def test_default_post_sends_json_over_urllib(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[urllib.request.Request, float]] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        calls.append((request, timeout))
        return io.BytesIO(b'{"ok":true}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    await Alerter(TOKEN, 42, timeout=3.5).session_invalid("AuthKeyDuplicatedError")
    [(request, timeout)] = calls
    assert request.full_url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert request.data is not None
    body = json.loads(request.data)
    assert body["chat_id"] == 42
    assert "AuthKeyDuplicatedError" in body["text"]
    assert timeout == 3.5
