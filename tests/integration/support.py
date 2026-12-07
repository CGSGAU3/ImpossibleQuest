"""Real application stack with an offline Telegram API and controlled time."""

import asyncio
import json
import random
from datetime import datetime, timezone
from itertools import count

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, SetMyCommands
from aiogram.types import Message, Update

from quest_bot.application import Application
from quest_bot.content import load_content
from quest_bot.models import Rules
from quest_bot.sessions import SessionManager
from quest_bot.storage import Store
from quest_bot.story import StoryEngine
from quest_bot.telegram_interface import build_dispatcher


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class PredictableRandom(random.Random):
    attack = 1

    def __init__(self, seed):
        super().__init__(seed)
        self.attack_calls = []

    def randint(self, low, high):
        self.attack_calls.append((low, high))
        return self.attack


class TelegramStub(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.deliveries = []
        self.messages = {}
        self.keyboards = {}
        self.fail_delivery = False
        self.ids = count(1)

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Downloading Telegram content is not part of this test")
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (AnswerCallbackQuery, SetMyCommands)):
            return True
        if not isinstance(method, (SendMessage, EditMessageText)):
            raise AssertionError(f"Unexpected Telegram API request: {type(method).__name__}")
        if self.fail_delivery:
            raise TelegramNetworkError(method, "simulated Telegram outage")
        message = Message(
            message_id=getattr(method, "message_id", None) or next(self.ids),
            date=datetime.fromtimestamp(1000, timezone.utc),
            chat={"id": method.chat_id, "type": "private"},
            text=method.text,
            reply_markup=method.reply_markup,
            entities=method.entities if isinstance(method.entities, list) else None,
        )
        self.messages[method.chat_id] = message
        if message.reply_markup is not None:
            self.keyboards[method.chat_id] = message
        self.deliveries.append(method)
        return message


class IntegrationBot:
    def __init__(self, path):
        self.path = path
        self.url = f"sqlite+aiosqlite:///{path.as_posix()}"
        self.quest_path = None
        self.rules = Rules()
        self.clock = Clock()
        self.updates = count(1)

    async def open(self):
        self.store = Store(self.url, clock=self.clock)
        await self.store.init()
        self.story = StoryEngine(load_content(self.quest_path), PredictableRandom(42), self.clock, self.rules)
        self.sessions = SessionManager(self.store, self.story)
        self.app = Application(self.sessions)
        self.api = TelegramStub()
        self.bot = Bot("123456:integration_test_token_not_a_real_credential", session=self.api)
        self.dp = build_dispatcher(self.app)
        self.dp["bot"] = self.bot
        # Timer tasks stay alive but never depend on wall-clock sleep. A test can
        # release one iteration, or call timers.update() at an exact boundary.
        self.timer_waiting = asyncio.Event()
        self.timer_release = asyncio.Event()
        self.timers.sleep = self.wait_for_timer

    @property
    def timers(self):
        return self.dp["game_timers"]

    async def wait_for_timer(self, seconds):
        self.timer_waiting.set()
        await self.timer_release.wait()
        self.timer_release.clear()

    async def close(self):
        try:
            await self.dp.emit_shutdown()
        finally:
            try:
                await self.bot.session.close()
            finally:
                await self.store.close()

    async def reopen(self):
        await self.close()
        await self.open()

    async def use_content(self, content):
        self.quest_path = self.path.with_suffix(".json")
        self.quest_path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        await self.reopen()

    def last(self, uid=1):
        return self.api.messages[uid]

    def buttons(self, uid=1):
        # Replies to /save and /endings do not remove an earlier scene keyboard.
        message = self.api.keyboards[uid]
        return [button for row in message.reply_markup.inline_keyboard for button in row]

    def message_update(self, text, uid=1):
        number = next(self.updates)
        return Update.model_validate({"update_id": number, "message": {
            "message_id": number, "date": 1000,
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": "Integration"},
            "text": text,
        }})

    async def command(self, text, uid=1):
        await self.dp.feed_update(self.bot, self.message_update(text, uid))

    async def callback(self, payload, uid=1, owner=None):
        number = next(self.updates)
        message = self.api.keyboards[uid if owner is None else owner]
        update = Update.model_validate({"update_id": number, "callback_query": {
            "id": str(number), "chat_instance": "integration",
            "from": {"id": uid, "is_bot": False, "first_name": "Integration"},
            "data": payload,
            "message": message.model_dump(mode="json", exclude_none=True),
        }})
        await self.dp.feed_update(self.bot, update)

    async def click(self, index=0, *, label=None, uid=1):
        buttons = self.buttons(uid)
        button = buttons[index] if label is None else next(b for b in buttons if b.text == label)
        await self.callback(button.callback_data, uid)

    async def seed(self, scene, *, uid=1, flags=None, endings=()):
        """Arrange a valid saved session; all scenario actions use the dispatcher."""
        await self.sessions.get(uid)
        state = self.story.new()
        state.scene = scene
        state.flags = dict(flags or {})
        self.story.arrive(state)
        self.sessions.endings[uid].update(endings)
        return await self.sessions.put(uid, state)
