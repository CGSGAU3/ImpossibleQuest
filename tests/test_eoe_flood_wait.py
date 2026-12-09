"""Offline tests of the live driver's RPC retry policy; no Telegram connections."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
import asyncio

import pytest

pytest.importorskip("telethon", reason="Optional dependency from requirements-eoe.txt")
from telethon import TelegramClient
from telethon.errors import (
    DataInvalidError, FloodPremiumWaitError, FloodTestPhoneWaitError, FloodWaitError, PeerFloodError,
    SlowModeWaitError,
)
from telethon.sessions import StringSession
from telethon.tl import functions, types

from eoe.support import CallbackDataInvalid, Journal, Player
from eoe.telegram_client import FloodWaitClient


@pytest.fixture
def request_rpc():
    return functions.messages.SendMessageRequest(
        peer=types.InputPeerUser(1, 2), message="/start", random_id=123456,
    )


@pytest.fixture
def base_rpc(monkeypatch):
    invoke = AsyncMock()

    async def dispatch(self, request, ordered=False, flood_sleep_threshold=None):
        return await invoke(request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)

    monkeypatch.setattr(TelegramClient, "__call__", dispatch)
    return invoke


@pytest.fixture
def sleep(monkeypatch):
    pause = AsyncMock()
    monkeypatch.setattr("eoe.telegram_client.asyncio.sleep", pause)
    return pause


def new_client(notice=None):
    return FloodWaitClient(StringSession(), 123456, "a" * 32,
                           request_retries=2, on_flood_wait=notice)


@pytest.mark.parametrize("error_type", [
    FloodWaitError, FloodPremiumWaitError, SlowModeWaitError, FloodTestPhoneWaitError,
])
async def test_long_cooldown_retries_the_same_rpc_without_recreating_random_id(
    request_rpc, base_rpc, sleep, error_type,
):
    result = object()
    base_rpc.side_effect = [error_type(request_rpc, capture=171), result]
    notice = Mock()
    client = new_client(notice)

    assert await client(request_rpc, ordered=True) is result

    sleep.assert_awaited_once_with(171)
    notice.assert_called_once_with(171, "SendMessageRequest")
    assert base_rpc.await_count == 2
    assert all(entry.args[0] is request_rpc for entry in base_rpc.await_args_list)
    assert request_rpc.random_id == 123456
    assert base_rpc.await_args.kwargs == {"ordered": True, "flood_sleep_threshold": 0}
    assert client.flood_sleep_threshold == 0


@pytest.mark.parametrize("rpc", [
    functions.messages.GetMessagesRequest(id=[types.InputMessageID(100)]),
    functions.messages.GetBotCallbackAnswerRequest(
        peer=types.InputPeerUser(1, 2), msg_id=100, data=b"token:choice:0",
    ),
], ids=["read-message", "callback"])
async def test_reading_and_callback_requests_also_wait(rpc, base_rpc, sleep):
    result = object()
    base_rpc.side_effect = [FloodWaitError(rpc, capture=166), result]
    assert await new_client()(rpc) is result
    sleep.assert_awaited_once_with(166)
    assert all(entry.args[0] is rpc for entry in base_rpc.await_args_list)


async def test_repeated_flood_waits_do_not_exhaust_the_normal_request_retry_budget(
    request_rpc, base_rpc, sleep,
):
    delays = [171, 166, 161, 5, 0]
    base_rpc.side_effect = [
        *(FloodWaitError(request_rpc, capture=seconds) for seconds in delays), "accepted",
    ]
    assert await new_client()(request_rpc) == "accepted"
    assert sleep.await_args_list == [call(171), call(166), call(161), call(5), call(1)]
    assert base_rpc.await_count == len(delays) + 1
    assert all(entry.args[0] is request_rpc for entry in base_rpc.await_args_list)


@pytest.mark.parametrize("error", [
    RuntimeError("unrelated connection failure"),
    PeerFloodError(request=None),
])
async def test_other_errors_are_not_hidden_or_retried(request_rpc, base_rpc, sleep, error):
    base_rpc.side_effect = error
    with pytest.raises(type(error)):
        await new_client()(request_rpc)
    base_rpc.assert_awaited_once()
    sleep.assert_not_awaited()


async def test_cancelling_a_cooldown_stops_immediately(request_rpc, base_rpc, sleep):
    base_rpc.side_effect = FloodWaitError(request_rpc, capture=171)
    sleep.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await new_client()(request_rpc)
    base_rpc.assert_awaited_once()


async def test_default_notice_does_not_print_the_request_body(
    request_rpc, base_rpc, sleep, caplog,
):
    request_rpc.message = "private request body"
    base_rpc.side_effect = [FloodWaitError(request_rpc, capture=171), "accepted"]
    assert await new_client()(request_rpc) == "accepted"
    assert "171" in caplog.text and "SendMessageRequest" in caplog.text
    assert "private request body" not in caplog.text


async def test_command_response_timeout_starts_after_flood_wait(
    request_rpc, base_rpc, sleep, tmp_path, monkeypatch,
):
    order = []
    client = new_client()
    player = Player(client, None, "player1", Journal(tmp_path / "driver.log", []),
                    action_interval=0)

    async def invoke(request, **kwargs):
        order.append("rpc")
        if order == ["rpc"]:
            raise FloodWaitError(request, capture=171)
        await player.observe(SimpleNamespace(message=SimpleNamespace(
            id=102, raw_text="bot reply", buttons=[],
        )))
        return SimpleNamespace(id=101)

    async def pause(seconds):
        order.append(("sleep", seconds))

    async def send_message(peer, text):
        return await client(request_rpc)

    original_wait = player.wait

    async def wait(predicate, **kwargs):
        order.append(("response-timeout", kwargs.get("timeout", 35)))
        return await original_wait(predicate, **kwargs)

    base_rpc.side_effect = invoke
    sleep.side_effect = pause
    monkeypatch.setattr(client, "send_message", send_message)
    monkeypatch.setattr(player, "wait", wait)

    assert (await player.command("/start")).raw_text == "bot reply"
    assert order == ["rpc", ("sleep", 171), "rpc", ("response-timeout", 35)]


async def test_callback_maps_data_invalid_without_blind_rpc_retries(base_rpc, sleep, tmp_path):
    client = new_client()
    player = Player(client, types.InputPeerUser(1, 2), "player1",
                    Journal(tmp_path / "driver.log", []), action_interval=0)
    base_rpc.side_effect = DataInvalidError(request=None)

    with pytest.raises(CallbackDataInvalid, match="DATA_INVALID"):
        await player.callback(SimpleNamespace(id=101), b"expired:game:K")

    base_rpc.assert_awaited_once()
    sleep.assert_not_awaited()
    request = base_rpc.await_args.args[0]
    assert isinstance(request, functions.messages.GetBotCallbackAnswerRequest)
    assert request.msg_id == 101 and request.data == b"expired:game:K"
