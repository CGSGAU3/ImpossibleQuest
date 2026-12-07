"""Integration plan v2: each scenario is linked to complete FS requirements."""

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from quest_bot.bootstrap import Settings, WEBHOOK_PATH, create_webhook_app
from quest_bot.storage import Checkpoint, OpenedEnding, Session

from .expectations import assert_drunk_round, assert_scene_keyboard

pytestmark = pytest.mark.integration


@pytest.mark.scenario("IT-01")
@pytest.mark.parametrize("transport", ["dispatcher", "webhook"])
async def test_it01_start_and_choice_are_delivered_and_saved(quest, transport):
    """IT-01: Telegram update -> dispatcher -> application -> SQLite -> reply."""
    if transport == "dispatcher":
        await quest.command("/start@integration_bot")
    else:
        await start_via_webhook(quest)
    initial, endings = await quest.store.read(1)
    assert initial.scene == 1 and endings == set()
    assert_scene_keyboard(quest, 1)

    await quest.click()

    state, _ = await quest.store.read(1)
    assert state.scene == 2 and state.revision == initial.revision + 1
    assert state.token != initial.token
    assert_scene_keyboard(quest, 2)
    assert any(isinstance(call, AnswerCallbackQuery) for call in quest.api.calls)
    assert isinstance(quest.api.deliveries[-1], EditMessageText)


@pytest.mark.scenario("IT-02")
@pytest.mark.parametrize("meal,expected_flag,destination", [(0, False, 27), (1, True, 28)])
async def test_it02_previous_choice_controls_persisted_branch(quest, meal, expected_flag, destination):
    """IT-02: a real meal choice changes a later conditional transition."""
    await quest.seed(9)
    await quest.command("/start")
    await quest.click(meal)
    state, _ = await quest.store.read(1)
    assert state.scene == 15 and state.flags == {"panic_death": expected_flag}

    await quest.click(0)  # Toilet, scene 17.
    await quest.click(1)  # Back to sleep, scene 19.
    await quest.click(0)  # Panic, conditional on the meal.

    state, _ = await quest.store.read(1)
    assert state.scene == destination and state.flags["panic_death"] is expected_flag
    assert quest.story.content.scenes[destination].text in quest.last().text


@pytest.mark.scenario("IT-03")
async def test_it03_restart_requires_confirmation_and_preserves_endings(quest):
    """IT-03: request, cancel, then confirm a new playthrough."""
    await quest.seed(9, flags={"retained": True}, endings={2})
    await quest.command("/restart")
    pending, _ = await quest.store.read(1)
    assert pending.scene == 9 and pending.restart_pending
    assert [button.text for button in quest.buttons()] == ["Да", "Нет"]

    await quest.click(label="Нет")
    cancelled, _ = await quest.store.read(1)
    assert cancelled.scene == 9 and cancelled.flags == {"retained": True}
    assert not cancelled.restart_pending

    await quest.command("/restart")
    await quest.click(label="Да")
    restarted, endings = await quest.store.read(1)
    assert restarted.scene == 1 and restarted.flags == {} and restarted.history == ""
    assert not restarted.restart_pending and endings == {2}
    assert quest.last().text == quest.story.content.scenes[1].text


@pytest.mark.scenario("IT-04")
@pytest.mark.parametrize("mode", ["battle", "lost", "drunk", "ending"])
async def test_it04_checkpoint_restores_scene_and_flags_and_is_replaced(quest, mode):
    """IT-04: one checkpoint per user; loading never rolls back endings."""
    await quest.seed(9, endings={2})
    await quest.command("/start")
    await quest.click(1)  # Fish sets panic_death.
    await quest.command("/save")
    assert quest.last().text == "Чекпоинт сохранен"
    assert await quest.store.checkpoint(1) == (15, {"panic_death": True})
    await quest.click(0)
    await quest.command("/load")
    loaded, endings = await quest.store.read(1)
    assert loaded.scene == 15 and loaded.flags == {"panic_death": True}
    assert loaded.history == "" and endings == {2}

    await quest.click(0)
    await quest.command("/save")
    await quest.click(1)
    await quest.command("/load")
    replaced, _ = await quest.store.read(1)
    assert replaced.scene == 17 and replaced.flags == {"panic_death": True}
    assert quest.last().text == quest.story.content.scenes[17].text
    async with quest.store.session() as db:
        assert await db.scalar(select(func.count()).select_from(Checkpoint)) == 1
    await restricted_checkpoints_preserve_data(quest, mode)


@pytest.mark.scenario("IT-05")
@pytest.mark.parametrize("mode", ["ordinary", "battle", "lost", "wait"])
async def test_it05_fresh_stack_resumes_file_database(quest, mode):
    """IT-05: reconstruct every component, retaining mode and absolute deadline."""
    scene = {"ordinary": 9, "battle": 53, "lost": 83, "wait": 44}[mode]
    await quest.seed(scene, flags={"persisted": True}, endings={2})
    await quest.command("/start")
    if mode != "ordinary":
        await quest.click(0)
    if mode == "battle":
        await quest.click(0)
    if mode == "lost":
        await quest.click(label="4")
    before, _ = await quest.store.read(1)
    await quest.store.save_checkpoint(1, quest.story.new())
    quest.clock.now += 10

    await quest.reopen()
    assert quest.sessions.states == {}
    await quest.command("/start")

    after, endings = await quest.store.read(1)
    fields = {"revision", "token", "restart_pending"}
    assert after.model_dump(exclude=fields) == before.model_dump(exclude=fields)
    assert endings == {2} and await quest.store.checkpoint(1) == (1, {})
    assert quest.last().reply_markup is not None
    if mode in {"lost", "wait"}:
        assert 1 in quest.timers.tasks
    else:
        assert quest.story.content.scenes[after.scene].text.replace("{}", "6") in quest.last().text


@pytest.mark.scenario("IT-06")
async def test_it06_ending_is_unique_and_keeps_first_opened_time(quest):
    """IT-06: first-unlock banner, catalog, replay, and durable uniqueness."""
    await quest.seed(7)
    await quest.command("/start")
    await quest.click(1)
    assert "!!! НОВАЯ КОНЦОВКА !!!" in quest.last().text
    assert "Концовка #2" in quest.last().text
    async with quest.store.session() as db:
        first_opened = (await db.get(OpenedEnding, (1, 2))).opened_at
    await quest.command("/endings")
    assert quest.last().text.startswith("Открыто 1 из 38")

    await quest.command("/restart")
    await quest.click(label="Да")
    quest.clock.now += 60
    for choice in [1, 1, 1]:  # 1 -> 3 -> 7 -> ending #2.
        await quest.click(choice)
    assert "Концовка #2" in quest.last().text
    assert "НОВАЯ КОНЦОВКА" not in quest.last().text
    async with quest.store.session() as db:
        assert await db.scalar(select(func.count()).select_from(OpenedEnding)) == 1
        assert (await db.get(OpenedEnding, (1, 2))).opened_at == first_opened


@pytest.mark.scenario("IT-07")
@pytest.mark.parametrize("attack", [1, 2, 3])
@pytest.mark.parametrize("action", [0, 1, 2])
async def test_it07_battle_finishes_and_saves_outcome(quest, action, attack):
    """IT-07: deterministic hit/miss paths through the full battle lifecycle."""
    await quest.seed(53)
    quest.story.rng.attack = attack
    hit = action + 1 == attack
    rounds, destination = (7, 58) if hit else (10, 57)
    await quest.command("/start")
    await quest.click()
    initial, _ = await quest.store.read(1)
    assert initial.scene == 54
    assert initial.battle["hp"] == 10 and initial.battle["ehp"] == 7
    assert_scene_keyboard(quest, 54, text=quest.story.content.scenes[54].text.replace("{}", "7"))
    assert len(quest.buttons()) == 3
    for turn in range(rounds):
        await quest.click(action)
        state, _ = await quest.store.read(1)
        if turn < rounds - 1:
            remaining = (7 if hit else 10) - turn - 1
            assert state.battle["ehp"] == (remaining if hit else 7)
            assert state.battle["hp"] == (10 if hit else remaining)
            expected_scene = 56 if hit else 55
            assert state.scene == expected_scene
            assert quest.last().text == quest.story.content.scenes[expected_scene].text.replace("{}", str(remaining))
            assert [b.callback_data.split(":")[1:] for b in quest.buttons()] == [
                ["choice", "0"], ["choice", "1"], ["choice", "2"],
            ]
    assert quest.story.rng.attack_calls == [(1, 3)] * rounds
    assert state.scene == destination and state.battle is None
    assert quest.story.content.scenes[destination].text in quest.last().text
    async with quest.store.session() as db:
        row = await db.get(Session, 1)
        assert not row.battle_active and row.player_hp is None and row.enemy_hp is None


@pytest.mark.scenario("IT-08")
async def test_it08_drunk_preparation_shuffle_and_three_rounds(quest):
    """IT-08: preparation, timed shuffling, preserved input, and victory."""
    await quest.seed(118)
    await quest.command("/start")
    for remaining in [2, 1]:
        await quest.click()
        assert len(quest.buttons()) == remaining
    await quest.click()
    assert_drunk_round(quest, 0)
    await quest.click(label="К")
    before, _ = await quest.store.read(1)
    letters_before = [button.text for button in quest.buttons()]
    quest.clock.now += 2
    await quest.timers.update(1)
    shuffled, _ = await quest.store.read(1)
    assert shuffled.game["word"] == before.game["word"] == "К"
    assert shuffled.game["round"] == 0
    assert shuffled.game["shuffled"] == quest.clock.now
    assert sorted(button.text for button in quest.buttons()) == sorted(letters_before)
    assert [button.text for button in quest.buttons()] != letters_before
    assert "Собрано: К" in quest.last().text
    for round_index, word in enumerate(["ОТ", "ВОДА", "АРГОН"]):
        assert_drunk_round(quest, round_index)
        for letter in word:
            await quest.click(label=letter)
    state, _ = await quest.store.read(1)
    assert state.scene == 124 and state.game is None
    assert quest.story.content.scenes[124].text in quest.last().text


@pytest.mark.scenario("IT-09")
@pytest.mark.parametrize("death,destination", [(False, 98), (True, 85)])
async def test_it09_lost_correct_code_respects_previous_flag(quest, death, destination):
    """IT-09: enter a code from displayed buttons before the saved deadline."""
    await quest.seed(83, flags={"death_after_lost": death})
    await quest.command("/start")
    await quest.click()
    started, _ = await quest.store.read(1)
    assert started.game["deadline"] == quest.clock.now + 60
    assert quest.last().text == "Введите код. Осталось: 60 сек.\nВведено: "
    assert {button.text for button in quest.buttons()} == {"4", "8", "15", "16", "23", "42"}
    assert all(b.callback_data.split(":")[1] == "game" for b in quest.buttons())
    code = [4, 8, 15, 16, 23, 42]
    for index, number in enumerate(code):
        if index == len(code) - 1:
            quest.clock.now = started.game["deadline"] - 0.001
        await quest.click(label=str(number))
        state, _ = await quest.store.read(1)
        if index < len(code) - 1:
            assert state.game["entered"] == code[:index + 1]
            assert state.game["deadline"] == started.game["deadline"]
            assert quest.last().text.endswith("Введено: " + " ".join(map(str, code[:index + 1])))
    assert state.scene == destination and state.game is None
    assert state.flags["death_after_lost"] is death
    assert quest.last().text == quest.story.content.scenes[destination].text


@pytest.mark.scenario("IT-25")
async def test_it25_wait_timer_delivers_ending_at_deadline(quest):
    """IT-25: the background task registers and delivers ending #12."""
    await quest.seed(44)
    await quest.command("/start")
    await quest.click()
    state, _ = await quest.store.read(1)
    assert state.scene == 45 and state.scene_deadline == quest.clock.now + 300
    await asyncio.wait_for(quest.timer_waiting.wait(), timeout=2)
    sent = len(quest.api.deliveries)
    quest.clock.now = state.scene_deadline - 0.001
    await quest.timers.update(1)
    assert (await quest.store.read(1))[0].scene == 45
    assert len(quest.api.deliveries) == sent

    quest.clock.now = state.scene_deadline
    task = quest.timers.tasks[1]
    quest.timer_release.set()
    await asyncio.wait_for(task, timeout=2)

    finished, endings = await quest.store.read(1)
    assert finished.scene == 46 and finished.scene_deadline is None and endings == {12}
    assert "Концовка #12" in quest.last().text
    assert quest.story.content.scenes[46].text in quest.last().text
    assert 1 not in quest.timers.tasks and 1 not in quest.timers.messages


@pytest.mark.scenario("IT-11")
async def test_it11_replayed_concurrent_and_invalid_callbacks_are_rejected(quest):
    """IT-11 (negative): the same choice cannot advance a session twice."""
    await quest.command("/start")
    original, _ = await quest.store.read(1)
    payload = quest.buttons()[0].callback_data
    await asyncio.gather(quest.callback(payload), quest.callback(payload))
    advanced, endings = await quest.store.read(1)
    assert advanced.scene == 2 and advanced.revision == original.revision + 1
    assert endings == set()
    assert any(isinstance(call, AnswerCallbackQuery) and call.text and "устарела" in call.text
               for call in quest.api.calls)

    for invalid in [payload, "broken", f"{advanced.token}:choice:no-number",
                    f"{advanced.token}:choice:999", f"{advanced.token}:unknown:0"]:
        await quest.callback(invalid)
        assert (await quest.store.read(1))[0] == advanced
        assert isinstance(quest.api.calls[-1], AnswerCallbackQuery)
        assert quest.api.calls[-1].text

    await quest.command("/start", uid=2)
    other, _ = await quest.store.read(2)
    await quest.callback(quest.buttons()[0].callback_data, uid=2, owner=1)
    assert (await quest.store.read(1))[0] == advanced
    assert (await quest.store.read(2))[0] == other


async def restricted_checkpoints_preserve_data(quest, mode):
    """Additional HLD check inside the complete save/load scenario IT-04."""
    checkpoint = await quest.store.checkpoint(1)
    await quest.seed({"battle": 53, "lost": 83, "drunk": 118, "ending": 5}[mode])
    await quest.command("/start")
    for _ in range(3 if mode == "drunk" else 0 if mode == "ending" else 1):
        await quest.click()
    before, endings = await quest.store.read(1)
    commands = ["/save"] if mode == "ending" else ["/save", "/load"]
    for command in commands:
        await quest.command(command)
        assert "доступн" in quest.last().text
        assert await quest.store.read(1) == (before, endings)
        assert await quest.store.checkpoint(1) == checkpoint


@pytest.mark.scenario("IT-13")
@pytest.mark.parametrize("operation", ["write", "read"])
async def test_it13_storage_outage_keeps_progress_then_recovers(quest, monkeypatch, operation):
    """IT-13 (negative): only the failing persistence operation is replaced."""
    await quest.seed(1, endings={2})
    await quest.command("/start")
    durable, _ = await quest.store.read(1)
    read = quest.store.read

    async def unavailable(*args, **kwargs):
        raise OperationalError("write", {}, OSError("simulated disk outage"))

    with monkeypatch.context() as outage:
        outage.setattr(quest.store, operation, unavailable)
        if operation == "read":
            quest.sessions.states.clear()
            quest.sessions.endings.clear()
            await quest.command("/start")
        await quest.click()
        assert "Хранилище недоступно" in quest.last().text
        assert quest.sessions.states[1].scene == 2 and 1 in quest.sessions.degraded
        assert (await read(1))[0] == durable
        for command in ["/save", "/load"]:
            await quest.command(command)
            assert "Хранилище недоступно" in quest.last().text
        assert await quest.store.checkpoint(1) is None

    await quest.command("/start")
    recovered, endings = await quest.store.read(1)
    assert recovered.scene == 2 and endings == {2}
    assert 1 not in quest.sessions.degraded
    assert "Хранилище недоступно" not in quest.last().text
    await quest.reopen()
    await quest.command("/start")
    assert (await quest.store.read(1))[0].scene == 2


@pytest.mark.scenario("IT-14")
@pytest.mark.parametrize("outcome", ["win", "wrong", "timeout"])
async def test_it14_failed_final_delivery_is_retried_without_replaying_game(quest, outcome):
    """IT-14 (negative): durable completion survives a Telegram network error."""
    await quest.seed(83)
    await quest.command("/start")
    await quest.click()
    started, _ = await quest.store.read(1)
    assert started.game["deadline"] == quest.clock.now + 60
    for number in [4, 8, 15, 16, 23]:
        await quest.click(label=str(number))
    sent = len(quest.api.deliveries)
    quest.api.fail_delivery = True
    if outcome == "win":
        await quest.click(label="42")
    elif outcome == "wrong":
        await quest.click(label="4")
    else:
        state, _ = await quest.store.read(1)
        quest.clock.now = state.game["deadline"]
        await quest.timers.update(1)
    completed, endings = await quest.store.read(1)
    destination = 98 if outcome == "win" else 86
    assert completed.scene == destination and completed.game is None
    assert endings == (set() if outcome == "win" else {21})
    assert len(quest.api.deliveries) == sent
    assert 1 in quest.timers.pending and 1 in quest.timers.tasks

    quest.api.fail_delivery = False
    await quest.timers.update(1)
    assert quest.story.content.scenes[destination].text in quest.last().text
    assert len(quest.api.deliveries) == sent + 1
    assert await quest.store.read(1) == (completed, endings)
    assert 1 not in quest.timers.pending and 1 not in quest.timers.messages
    await quest.timers.update(1)
    assert len(quest.api.deliveries) == sent + 1
    async with quest.store.session() as db:
        assert await db.scalar(select(func.count()).select_from(OpenedEnding)) == len(endings)


async def start_via_webhook(quest):
    """HTTP transport and auth checks within the new-user scenario IT-01."""
    settings = Settings("unused", webhook_secret="integration-secret")
    server = create_webhook_app(quest.dp, quest.bot, settings)
    update = quest.message_update("/start").model_dump(mode="json", exclude_none=True)
    async with TestClient(TestServer(server)) as client:
        for headers in [{}, {"X-Telegram-Bot-Api-Secret-Token": "wrong"}]:
            response = await client.post(WEBHOOK_PATH, json=update, headers=headers)
            assert response.status == 401
            await response.read()
            assert await quest.store.read(1) == (None, set())
            assert quest.api.deliveries == [] and quest.sessions.states == {}

        response = await client.post(WEBHOOK_PATH, json=update, headers={
            "X-Telegram-Bot-Api-Secret-Token": "integration-secret",
        })
        assert response.status == 200
        await response.read()
        assert (await quest.store.read(1))[0].scene == 1
        assert quest.last().text == quest.story.content.scenes[1].text
        assert isinstance(quest.api.deliveries[-1], SendMessage)
