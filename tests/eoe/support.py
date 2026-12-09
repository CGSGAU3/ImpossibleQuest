"""Black-box Telegram driver and lifecycle of the real bot subprocess.

No application components, database models, fake clocks or seeded RNG are used.
"""

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
CONTENT = json.loads((ROOT / "quest_bot" / "quest.json").read_text(encoding="utf-8"))
REQUIRED_SECRETS = (
    "TG_API_ID", "TG_API_HASH", "TG_SESSION_1", "TG_SESSION_2", "SYSTEM_TEST_BOT_TOKEN",
)


@dataclass(frozen=True)
class Credentials:
    api_id: int = field(repr=False)
    api_hash: str = field(repr=False)
    sessions: tuple[str, str] = field(repr=False)
    bot_token: str = field(repr=False)

    @classmethod
    def read(cls, env, secrets_file=None):
        values = {name: env.get(name, "").strip() for name in REQUIRED_SECRETS}
        if secrets_file:
            try:
                data = json.loads(Path(secrets_file).read_text(encoding="utf-8-sig"))
                values.update({
                    "TG_API_ID": str(data["api_id"]),
                    "TG_API_HASH": data["api_hash"],
                    "TG_SESSION_1": data["accounts"]["1"]["session_string"],
                    "TG_SESSION_2": data["accounts"]["2"]["session_string"],
                })
            except (OSError, ValueError, KeyError, TypeError):
                raise ValueError("Cannot read the local Telegram sessions JSON") from None
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError("Telegram secret values must be strings")
        missing = [key for key, value in values.items() if not value]
        if missing:
            raise ValueError("Missing system-test secrets: " + ", ".join(missing))
        try:
            api_id = int(values["TG_API_ID"])
        except (ValueError, TypeError):
            raise ValueError("TG_API_ID must be a positive integer") from None
        if api_id <= 0:
            raise ValueError("TG_API_ID must be a positive integer")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", values["TG_API_HASH"]):
            raise ValueError("TG_API_HASH must have 32 hexadecimal characters")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", values["SYSTEM_TEST_BOT_TOKEN"]):
            raise ValueError("SYSTEM_TEST_BOT_TOKEN has an invalid format")
        if values["TG_SESSION_1"] == values["TG_SESSION_2"]:
            raise ValueError("Two different user sessions are required")
        return cls(api_id, values["TG_API_HASH"],
                   (values["TG_SESSION_1"], values["TG_SESSION_2"]),
                   values["SYSTEM_TEST_BOT_TOKEN"])

    def secret_values(self):
        return (str(self.api_id), self.api_hash, *self.sessions, self.bot_token)


class Journal:
    """Only sanitised diagnostic text is written into the artifact directory."""

    def __init__(self, path, secrets):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.secrets = tuple(sorted(filter(None, secrets), key=len, reverse=True))

    def redact(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return re.sub(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{20,}\b", "[BOT_TOKEN]", text)

    def write(self, text):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(self.redact(text.rstrip()) + "\n")


class BotProcess:
    def __init__(self, python, database, token, journal, workdir):
        self.python = python
        self.database = Path(database).resolve()
        self.token = token
        self.journal = journal
        self.workdir = Path(workdir)
        self.process = None
        self.reader = None
        self.ready = None

    async def start(self):
        if self.process is not None:
            raise RuntimeError("The test bot is already running")
        env = os.environ.copy()
        # The bot only needs its token. User-account sessions stay in the driver.
        for name in (*REQUIRED_SECRETS, "QUEST_PATH", "RULES_PATH"):
            env.pop(name, None)
        env.update({
            "BOT_TOKEN": self.token,
            "TRANSPORT": "polling",
            "DATABASE_URL": "sqlite+aiosqlite:///" + self.database.as_posix(),
            "LOG_LEVEL": "INFO",
            "LOG_PATH": str(self.workdir / "application-private.log"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        })
        self.ready = asyncio.Event()
        self.process = await asyncio.create_subprocess_exec(
            self.python, "-m", "quest_bot", "--serve",
            cwd=ROOT, env=env, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self.reader = asyncio.create_task(self._read())
        ready = asyncio.create_task(self.ready.wait())
        exited = asyncio.create_task(self.process.wait())
        try:
            done, _ = await asyncio.wait(
                (ready, exited), timeout=45, return_when=asyncio.FIRST_COMPLETED,
            )
            if not done or exited in done:
                raise RuntimeError("Bot failed to start; see the sanitised bot log")
        finally:
            ready.cancel()
            exited.cancel()
            await asyncio.gather(ready, exited, return_exceptions=True)

    async def _read(self):
        while line := await self.process.stdout.readline():
            text = line.decode("utf-8", errors="replace")
            self.journal.write(text)
            if "Run polling for bot" in text:
                self.ready.set()

    async def stop(self):
        process = self.process
        if process is None:
            return
        try:
            if process.returncode is None:
                try:
                    if os.name == "nt":
                        process.terminate()
                    else:
                        process.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=12)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        finally:
            if self.reader is not None:
                await self.reader
            self.reader = None
            self.process = None

    async def restart(self):
        await self.stop()
        await self.start()


def buttons(message):
    return [button for row in (message.buttons or []) for button in row]


def signature(message):
    return (
        message.id, message.raw_text,
        tuple((button.text, button.data) for button in buttons(message)),
    )


def scene_matches(message, scene_id):
    scene = CONTENT[str(scene_id)]
    if scene["type"] == "ending":
        return (f"Концовка #{scene['ending_id']}\n" in message.raw_text
                and message.raw_text.endswith(scene["text"]))
    return message.raw_text == scene["text"]


def assert_scene(message, scene_id):
    assert scene_matches(message, scene_id), f"Expected scene {scene_id}; got {message.raw_text}"
    scene = CONTENT[str(scene_id)]
    labels = [button.text for button in buttons(message)]
    if scene["type"] == "ending":
        expected = ["Начать заново", "Концовки"]
    elif any(choice.get("room") == "drunk" for choice in scene["choices"]):
        expected = ["Я пьяный?! Т-ты пьяный!", "А-а-а де тут туалет?", "А чиво все крутица?"]
    else:
        expected = [choice["text"][:60] for choice in scene["choices"]]
    assert labels == expected, f"Wrong keyboard for scene {scene_id}: {labels}"
    assert all(button.data for button in buttons(message))


class CallbackDataInvalid(RuntimeError):
    """Telegram rejected a callback before it reached the bot."""


class Player:
    def __init__(self, client, peer, role, journal, action_interval=1.2,
                 readback_interval=2.0):
        self.client = client
        self.peer = peer
        self.role = role
        self.journal = journal
        self.action_interval = action_interval
        self.readback_interval = readback_interval
        self.last_action = 0.0
        self.records = deque(maxlen=400)
        self.messages = {}
        self.serial = 0
        self.changed = asyncio.Event()
        self.current = None
        self.handlers = []
        self.floor = 0

    async def open(self):
        from telethon import events

        recent = await self.client.get_messages(self.peer, limit=1)
        self.floor = recent[0].id if recent else 0
        for builder in (events.NewMessage(chats=self.peer, incoming=True),
                        events.MessageEdited(chats=self.peer, incoming=True)):
            self.client.add_event_handler(self.observe, builder)
            self.handlers.append(builder)

    def close(self):
        for builder in self.handlers:
            self.client.remove_event_handler(self.observe, builder)
        self.handlers.clear()

    async def observe(self, event):
        self.record(event.message)

    def record(self, message, *, source="update"):
        if message.id <= self.floor:
            return
        self.serial += 1
        self.messages[message.id] = message
        self.records.append((self.serial, message))
        self.journal.write(f"{self.role} <- " + json.dumps({
            "id": message.id,
            "source": source,
            "text": message.raw_text,
            "buttons": [button.text for button in buttons(message)],
        }, ensure_ascii=False))
        self.changed.set()

    async def pace(self):
        delay = self.last_action + self.action_interval - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self.last_action = time.monotonic()

    async def wait(self, predicate, *, after=0, timeout=35, read_message_id=None):
        deadline = time.monotonic() + timeout
        next_readback = time.monotonic() + self.readback_interval
        while True:
            # Clear before inspection: an update arriving afterwards cannot be lost.
            self.changed.clear()
            for serial, message in self.records:
                if serial > after and predicate(message):
                    if buttons(message):
                        self.current = message
                    return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last = self.messages.get(read_message_id) if read_message_id else None
                if last is None:
                    last = next((m for serial, m in reversed(self.records) if serial > after), None)
                detail = f"; last message {last.id}: {last.raw_text[:200]!r}" if last else ""
                raise AssertionError(self.journal.redact(
                    f"{self.role}: Telegram response timed out after {timeout}s{detail}"
                ))
            delay = remaining
            if read_message_id is not None:
                delay = min(delay, max(0, next_readback - time.monotonic()))
            try:
                await asyncio.wait_for(self.changed.wait(), delay)
            except asyncio.TimeoutError:
                if read_message_id is not None:
                    snapshot = await self.client.get_messages(self.peer, ids=read_message_id)
                    assert snapshot is not None, "The active game message disappeared"
                    previous = self.messages.get(read_message_id)
                    if previous is None or signature(snapshot) != signature(previous):
                        # A missing MTProto edit event must not hide a delivered view.
                        # This reads the UI only; it never replays an accepted action.
                        self.record(snapshot, source="readback")
                    next_readback = time.monotonic() + self.readback_interval

    async def command(self, command, predicate=None):
        await self.pace()
        mark = self.serial
        self.journal.write(f"{self.role} -> {command}")
        sent = await self.client.send_message(self.peer, command)
        return await self.wait(
            lambda message: message.id > sent.id and (predicate is None or predicate(message)),
            after=mark,
        )

    async def refresh(self):
        assert self.current is not None, "No active game message"
        message = await self.client.get_messages(self.peer, ids=self.current.id)
        assert message is not None, "The active game message disappeared"
        self.messages[message.id] = message
        self.current = message
        return message

    async def callback(self, message, data):
        from telethon.errors import DataInvalidError
        from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

        try:
            return await self.client(GetBotCallbackAnswerRequest(
                peer=self.peer, msg_id=message.id, data=data,
            ))
        except DataInvalidError:
            raise CallbackDataInvalid("Telegram rejected callback data (DATA_INVALID)") from None

    async def click(self, *, number=None, label=None, predicate=None, timeout=35):
        for attempt in range(4):
            await self.pace()
            message = await self.refresh()
            choices = buttons(message)
            if label is not None:
                found = [button for button in choices if button.text == label]
                assert len(found) == 1, f"Expected one button {label!r}, got {[b.text for b in choices]}"
                button = found[0]
            else:
                assert number is not None and 1 <= number <= len(choices)
                button = choices[number - 1]
            before = signature(message)
            mark = self.serial
            self.journal.write(
                f"{self.role} -> click {button.text} (message {message.id}, attempt {attempt + 1})"
            )
            data_invalid = False
            try:
                answer = await self.callback(message, button.data)
                rejection = answer.message
            except CallbackDataInvalid as error:
                if label is None or not message.raw_text.startswith("Пьяное Поле Чудес."):
                    raise
                data_invalid = True
                rejection = str(error)
            if rejection:
                self.journal.write(f"{self.role}: callback rejected: {rejection}")
                shuffled_during_click = (
                    label is not None
                    and message.raw_text.startswith("Пьяное Поле Чудес.")
                    and (data_invalid or "устарела" in rejection)
                )
                if not shuffled_during_click or attempt == 3:
                    raise AssertionError(f"Unexpected callback rejection: {rejection}")
                latest = await self.refresh()
                if signature(latest) == before:
                    latest = await self.wait(
                        lambda m: m.id == message.id and signature(m) != before,
                        after=mark, timeout=5, read_message_id=message.id,
                    )
                # Retry only an explicitly REJECTED click after a keyboard update.
                # An accepted letter, a round transition or another error is never replayed.
                assert latest.raw_text == message.raw_text, "Drunk input changed during a rejected click"
                assert sorted(b.text for b in buttons(latest)) == sorted(b.text for b in choices)
                assert next(b.data for b in buttons(latest) if b.text == label) != button.data, (
                    "Drunk callback data did not change after a rejected click"
                )
                self.journal.write(f"{self.role}: refresh shuffled keyboard and retry the same letter")
                continue
            return await self.wait(
                lambda response: signature(response) != before
                and (predicate(response) if predicate else True),
                after=mark, timeout=timeout, read_message_id=message.id,
            )
        raise AssertionError("Could not select an up-to-date Drunk button")

    async def choose_scene(self, scene_id, *, number=None, label=None):
        message = await self.click(
            number=number, label=label, predicate=lambda m: scene_matches(m, scene_id),
        )
        assert_scene(message, scene_id)
        return message

    async def start(self):
        message = await self.command("/start", lambda m: scene_matches(m, 1))
        assert_scene(message, 1)
        return message

    async def restart(self):
        confirmation = await self.command("/restart")
        assert [b.text for b in buttons(confirmation)] == ["Да", "Нет"]
        return await self.choose_scene(1, label="Да")

    async def follow(self, route, destination):
        for index, (scene, number) in enumerate(route):
            assert_scene(await self.refresh(), scene)
            target = route[index + 1][0] if index + 1 < len(route) else destination
            await self.choose_scene(target, number=number)
        return self.current

    async def endings(self, expected):
        message = await self.command("/endings")
        catalog = {
            entry["ending_id"]: entry.get("desc", "")
            for key, entry in CONTENT.items()
            if key.isdigit() and entry["type"] == "ending"
        }
        text = f"Открыто {len(expected)} из {len(catalog)}"
        if expected:
            text += "\n\n" + "\n".join(f"{key}. {catalog[key]}" for key in sorted(expected))
        assert message.raw_text == text
        return message


# Frozen public routes: (scene shown to the user, button number from the top).
TO_MEAL = [(1, 1), (2, 1)]
TO_TREE = TO_MEAL + [(9, 1), (15, 3), (19, 1), (27, 3), (31, 1), (41, 1)]
TO_BATTLE = TO_TREE + [(44, 3), (47, 1), (49, 3), (52, 1)]
TO_ISLAND = TO_MEAL + [
    (9, 1), (15, 3), (19, 1), (27, 2), (30, 3),
    (38, 1), (61, 1), (64, 1),
]
TO_DRUNK = TO_ISLAND + [(66, 3), (100, 1)]
TO_LOST = TO_ISLAND + [
    (66, 1), (67, 1), (68, 1), (71, 1), (72, 1), (73, 2), (81, 1),
]
TO_LOST_SAFE = TO_ISLAND + [
    (66, 1), (67, 1), (68, 2), (78, 1), (72, 1), (73, 2), (81, 1),
]
TO_ENDING_2 = [(1, 2), (3, 2), (7, 2)]
SECRET_ROUTE = list(zip(
    [1, 3, 7, 6, 9, 15, 17, 19, 27, 29, 32, 33, 126, 138, 141, 126, 138, 140, 142],
    map(int, "2213112312113312231"),
))
