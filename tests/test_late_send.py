import asyncio
import logging
from collections import defaultdict
from typing import Any
from unittest.mock import AsyncMock

import pytest
from conftest import ALICE
from telethon import TelegramClient
from telethon.network import MTProtoSender
from telethon.network.requeststate import RequestState
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tg_mcp.telegram import SendUnconfirmed, TelegramGateway, drop_cancelled_requests


def make_sender() -> MTProtoSender:
    sender = MTProtoSender(None, loggers=defaultdict(lambda: logging.getLogger("telethon")))
    sender._user_connected = True
    sender._connect = AsyncMock()
    return sender


def message_request(text: str) -> functions.messages.SendMessageRequest:
    return functions.messages.SendMessageRequest(peer=types.InputPeerSelf(), message=text, random_id=1)


async def pass_send_loop(sender: MTProtoSender) -> list[RequestState]:
    batch, _ = await sender._send_queue.get()
    sender._pending_state.update({state.msg_id: state for state in batch})
    return batch


def waiting_texts(sender: MTProtoSender) -> list[str]:
    states = [*sender._pending_state.values(), *sender._send_queue._deque]
    return [state.request.message for state in states]


def make_client() -> TelegramClient:
    client = TelegramClient(StringSession(), 1, "hash", receive_updates=False, flood_sleep_threshold=0)
    client._sender._user_connected = True
    return client


@pytest.mark.parametrize("sent", [False, True], ids=["queued", "pending"])
async def test_cancelled_request_is_not_sent_again_after_reconnect(sent: bool) -> None:
    sender = make_sender()
    abandoned = sender.send(message_request("брошенное"))
    alive = sender.send(message_request("живое"))
    if sent:
        assert len(await pass_send_loop(sender)) == 2
    abandoned.cancel()
    drop_cancelled_requests(type("Client", (), {"_sender": sender}))
    assert waiting_texts(sender) == ["живое"]
    await sender._reconnect(None)
    resent = await pass_send_loop(sender)
    assert [state.request.message for state in resent] == ["живое"]
    assert not alive.done()


@pytest.mark.parametrize(
    "sender",
    [None, type("Renamed", (), {})(), type("NoQueue", (), {"_pending_state": {}, "_send_queue": object()})()],
    ids=["no_sender", "no_attributes", "no_deque"],
)
def test_drop_cancelled_requests_without_private_attributes_does_nothing(sender: Any) -> None:
    drop_cancelled_requests(type("Client", (), {"_sender": sender}))
    drop_cancelled_requests(object())


@pytest.mark.parametrize("sent", [False, True], ids=["queued", "pending"])
@pytest.mark.parametrize(
    ("request_timeout", "tool_timeout", "reason"),
    [
        (0.05, 30, "Telegram не ответил за 0.05 с"),
        (30, 0.05, "Вызов не уложился в TOOL_TIMEOUT=0.05 с"),
    ],
    ids=["request_timeout", "tool_deadline"],
)
async def test_timed_out_send_leaves_nothing_to_deliver_later(
    request_timeout: float, tool_timeout: float, reason: str, sent: bool
) -> None:
    client = make_client()
    gateway = TelegramGateway(client, allowed_chats=None, flood_wait_max=0, request_timeout=request_timeout)
    send_loop = asyncio.create_task(pass_send_loop(client._sender))
    if not sent:
        send_loop.cancel()
    with pytest.raises(SendUnconfirmed) as caught:
        async with gateway.tool_call(tool_timeout):
            await gateway.send(ALICE, "ок", [])
    assert send_loop.cancelled() is not sent
    assert not client._sender._pending_state
    assert not client._sender._send_queue._deque
    assert str(caught.value) == (
        f"{reason}: сообщение могло уйти, проверьте get_messages перед повтором. Оно может появиться и позже"
    )
