"""Telegram client used only by the opt-in live system tests."""

import asyncio
import logging

from telethon import TelegramClient
from telethon.errors import (
    FloodPremiumWaitError, FloodTestPhoneWaitError, FloodWaitError, SlowModeWaitError,
)


log = logging.getLogger(__name__)
FLOOD_ERRORS = (FloodWaitError, FloodPremiumWaitError, SlowModeWaitError, FloodTestPhoneWaitError)


class FloodWaitClient(TelegramClient):
    """Wait for Telegram's cooldown and retry the rejected RPC, not the scenario."""

    def __init__(self, *args, on_flood_wait=None, **kwargs):
        # One waiting policy for both short and long cooldowns. Otherwise the
        # built-in short waits also consume Telethon's request_retries budget.
        kwargs["flood_sleep_threshold"] = 0
        super().__init__(*args, **kwargs)
        self._on_flood_wait = on_flood_wait

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        while True:
            try:
                # Reuse the same TLRequest (including SendMessageRequest.random_id).
                # Never recreate a high-level send_message call after a rejection.
                return await super().__call__(
                    request, ordered=ordered, flood_sleep_threshold=0,
                )
            except FLOOD_ERRORS as error:
                seconds = max(1, error.seconds)
                name = type(request).__name__
                if self._on_flood_wait is not None:
                    self._on_flood_wait(seconds, name)
                else:
                    log.warning("Telegram FloodWait: waiting %s s before retrying %s", seconds, name)
                # Cancellation must propagate so that cancelling CI still stops
                # the clients and bot. Other RPC/network errors are not retried here.
                await asyncio.sleep(seconds)
