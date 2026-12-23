import json

import pytest
from conftest import HOST, INITIALIZE, MCP_HEADERS, SECRET, http_client, rpc

MCP_PATH = f"/mcp/{SECRET}"
API_KEY = "k" * 40


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/mcp",
        "/mcp/",
        "/mcp/wrong",
        f"/mcp/{SECRET}/",
        f"/mcp/{SECRET}x",
        f"/mcp/{SECRET[:-1]}",
        f"/x/mcp/{SECRET}",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/register",
        "/health",
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "HEAD", "OPTIONS"])
async def test_everything_except_secret_path_is_404(path: str, method: str) -> None:
    async with http_client() as (http, _):
        response = await http.request(method, path, headers=MCP_HEADERS, content=json.dumps(INITIALIZE))
    assert response.status_code == 404
    assert response.content == b""
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "path",
    [
        f"//mcp/{SECRET}",
        f"/mcp//{SECRET}",
        f"/mcp/{SECRET}%2F",
        f"/mcp/{SECRET}%00",
        f"/mcp/{SECRET};x",
        f"/mcp/{SECRET[:-1]}%{ord(SECRET[-1]) + 1:02X}",
        "/mcp/" + "".join(f"%{ord(c):02X}" for c in SECRET[:-1]),
    ],
)
async def test_path_tricks_around_the_secret_are_404(path: str) -> None:
    async with http_client() as (http, _):
        response = await http.post(f"http://{HOST}{path}", headers=MCP_HEADERS, json=INITIALIZE)
    assert response.status_code == 404
    assert response.content == b""


@pytest.mark.parametrize(
    "path",
    [f"/%6Dcp/{SECRET}", "/mcp/" + "".join(f"%{ord(c):02X}" for c in SECRET), f"/mcp/{SECRET}?x=1"],
)
async def test_percent_encoded_equivalent_of_secret_path_is_the_same_url(path: str) -> None:
    async with http_client() as (http, _):
        response = await http.post(f"http://{HOST}{path}", headers=MCP_HEADERS, json=INITIALIZE)
    assert response.status_code == 200


async def test_full_mcp_cycle_on_secret_path() -> None:
    async with http_client() as (http, client):
        init = await http.post(MCP_PATH, headers=MCP_HEADERS, json=INITIALIZE)
        assert init.status_code == 200, init.text
        assert init.json()["result"]["serverInfo"]["name"] == "telegram"

        notified = await http.post(
            MCP_PATH, headers=MCP_HEADERS, json=rpc("notifications/initialized", request_id=None)
        )
        assert notified.status_code in (200, 202)

        listed = await http.post(MCP_PATH, headers=MCP_HEADERS, json=rpc("tools/list", {}, request_id=2))
        assert listed.status_code == 200, listed.text
        tools = listed.json()["result"]["tools"]

        called = await http.post(
            MCP_PATH,
            headers=MCP_HEADERS,
            json=rpc("tools/call", {"name": "list_dialogs", "arguments": {"limit": 3}}, request_id=3),
        )
        assert called.status_code == 200, called.text
        result = called.json()["result"]

    assert {t["name"] for t in tools} == {
        "list_dialogs",
        "get_messages",
        "search_messages",
        "get_unread",
        "get_recent",
        "get_chat_info",
        "list_topics",
        "get_media",
        "get_file_link",
        "send_message",
        "save_draft",
        "edit_message",
        "delete_messages",
    }
    assert len(tools) == 13
    for tool in tools:
        annotations = tool["annotations"]
        writes = {"send_message", "save_draft", "edit_message", "delete_messages"}
        assert annotations["readOnlyHint"] is (tool["name"] not in writes)
        assert annotations["destructiveHint"] is (tool["name"] in {"edit_message", "delete_messages"})
    assert result.get("isError") is not True
    payload = json.loads(result["content"][0]["text"])
    assert payload["count"] == 3
    assert "connect" in client.call_names()
    assert not client.forbidden_calls()


async def test_foreign_host_is_rejected_and_allowed_host_passes() -> None:
    async with http_client() as (http, _):
        foreign = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": "evil.example.org"}, json=INITIALIZE)
        allowed = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": HOST}, json=INITIALIZE)
        local = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": "127.0.0.1:8000"}, json=INITIALIZE)
    assert foreign.status_code == 421
    assert allowed.status_code == 200
    assert local.status_code == 200


async def test_explicit_allowed_hosts_override_domain() -> None:
    async with http_client(MCP_ALLOWED_HOSTS="mcp.example.net") as (http, _):
        domain = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": HOST}, json=INITIALIZE)
        custom = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": "mcp.example.net"}, json=INITIALIZE)
    assert domain.status_code == 421
    assert custom.status_code == 200


async def test_host_names_in_config_are_case_insensitive() -> None:
    async with http_client(DOMAIN=HOST.upper()) as (http, _):
        by_domain = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": HOST}, json=INITIALIZE)
    async with http_client(MCP_ALLOWED_HOSTS="MCP.Example.NET:8443") as (http, _):
        explicit = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Host": "mcp.example.net:8443"}, json=INITIALIZE)
    assert by_domain.status_code == 200
    assert explicit.status_code == 200


async def test_foreign_origin_is_rejected() -> None:
    async with http_client() as (http, _):
        evil = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Origin": "https://evil.example.org"}, json=INITIALIZE)
        claude = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Origin": "https://claude.ai"}, json=INITIALIZE)
    assert evil.status_code == 403
    assert claude.status_code == 200


async def test_api_key_is_optional_defense_in_depth() -> None:
    async with http_client(MCP_API_KEY=API_KEY) as (http, _):
        missing = await http.post(MCP_PATH, headers=MCP_HEADERS, json=INITIALIZE)
        wrong = await http.post(
            MCP_PATH, headers={**MCP_HEADERS, "Authorization": "Bearer " + "x" * 40}, json=INITIALIZE
        )
        basic = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Authorization": f"Basic {API_KEY}"}, json=INITIALIZE)
        good = await http.post(MCP_PATH, headers={**MCP_HEADERS, "Authorization": f"Bearer {API_KEY}"}, json=INITIALIZE)
        wrong_path = await http.post(
            "/mcp/wrong", headers={**MCP_HEADERS, "Authorization": f"Bearer {API_KEY}"}, json=INITIALIZE
        )
    assert missing.status_code == 404
    assert wrong.status_code == 404
    assert basic.status_code == 404
    assert good.status_code == 200
    assert wrong_path.status_code == 404


async def test_without_api_key_authorization_header_is_ignored() -> None:
    async with http_client() as (http, _):
        response = await http.post(
            MCP_PATH, headers={**MCP_HEADERS, "Authorization": "Bearer anything"}, json=INITIALIZE
        )
    assert response.status_code == 200
