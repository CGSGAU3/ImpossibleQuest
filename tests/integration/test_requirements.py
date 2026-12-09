"""Additional complete use cases from integration plan v2."""

import json
import subprocess
import sys

import pytest
from aiogram.methods import AnswerCallbackQuery, SetMyCommands
from pydantic import ValidationError
from sqlalchemy import func, select

from quest_bot.models import Rules, State
from quest_bot.storage import Checkpoint, Session

from .expectations import WORDS, assert_drunk_round, assert_scene_keyboard, enter_drunk


@pytest.mark.scenario("IT-10")
@pytest.mark.parametrize("opened", [set(), {2}, {21, 2, 7}])
async def test_it10_entire_endings_report_matches_database(quest, opened):
    await quest.seed(9, flags={"retained": True}, endings=opened)
    before = await quest.store.read(1)
    await quest.command("/endings")
    lines = [f"{id}. {quest.story.content.endings[id]}" for id in sorted(opened)]
    expected = f"Открыто {len(opened)} из 38"
    if lines:
        expected += "\n\n" + "\n".join(lines)
    assert quest.last().text == expected
    assert await quest.store.read(1) == before


@pytest.mark.scenario("IT-12")
@pytest.mark.parametrize("game", ["lost", "drunk"])
async def test_it12_only_minigame_actions_are_accepted(quest, game):
    if game == "drunk":
        await enter_drunk(quest)
        labels, invalid, valid = set("КОТВДАРГН"), "X", "К"
    else:
        await quest.seed(83)
        await quest.command("/start")
        await quest.click()
        labels, invalid, valid = {"4", "8", "15", "16", "23", "42"}, "99", "4"
    before, endings = await quest.store.read(1)
    assert {button.text for button in quest.buttons()} == labels
    assert all(button.callback_data.split(":")[1] == "game" for button in quest.buttons())
    for payload in [f"{before.token}:choice:0", f"{before.token}:game:{invalid}"]:
        await quest.callback(payload)
        assert await quest.store.read(1) == (before, endings)
        assert isinstance(quest.api.calls[-1], AnswerCallbackQuery)
        assert quest.api.calls[-1].text
    await quest.click(label=valid)
    accepted, _ = await quest.store.read(1)
    assert accepted.game["word" if game == "drunk" else "entered"] == ("К" if game == "drunk" else [4])


@pytest.mark.scenario("IT-15")
@pytest.mark.parametrize("command", ["/unknown", "ordinary text"])
async def test_it15_unknown_command_preserves_entire_session(quest, command):
    await quest.seed(9, flags={"retained": True}, endings={2, 7})
    before = await quest.store.read(1)
    await quest.command(command)
    assert quest.last().text == "Неизвестная команда"
    assert await quest.store.read(1) == before
    await quest.command("/start")
    assert_scene_keyboard(quest, 9)
    assert (await quest.store.read(1))[0].flags == {"retained": True}


@pytest.mark.scenario("IT-16")
async def test_it16_help_lists_all_registered_commands_without_changing_game(quest):
    expected = {"/start", "/help", "/restart", "/endings", "/save", "/load"}
    await quest.dp.emit_startup(bot=quest.bot)
    request = quest.api.calls[-1]
    assert isinstance(request, SetMyCommands)
    assert {"/" + command.command for command in request.commands} == expected
    for existing in [False, True]:
        if existing:
            await quest.seed(9, flags={"retained": True}, endings={2})
        before = await quest.store.read(1)
        await quest.command("/help")
        lines = quest.last().text.splitlines()
        assert len(lines) == 6
        assert {line.split(":", 1)[0] for line in lines} == expected
        assert all(line.partition(":")[2].strip() for line in lines)
        assert await quest.store.read(1) == before


@pytest.mark.scenario("IT-17")
async def test_it17_multiple_flags_control_every_displayed_choice(quest, external_map):
    await quest.use_content(external_map)
    await quest.command("/start")
    assert_scene_keyboard(quest, 1, indices=[0, 2])
    await quest.click(label="Получить доступ")
    state, _ = await quest.store.read(1)
    assert state.scene == 2 and state.flags == {"access": True, "visited": True}
    assert_scene_keyboard(quest, 2)
    await quest.click(label="Назад")
    assert_scene_keyboard(quest, 1, indices=[0, 1, 2])
    await quest.click(label="Закрытый путь")
    state, endings = await quest.store.read(1)
    assert state.scene == 3 and state.flags == {"access": True, "visited": True}
    assert endings == {1} and "Победа" in quest.last().text


@pytest.mark.scenario("IT-18")
async def test_it18_users_keep_one_independent_session_and_checkpoint(quest):
    import asyncio

    await asyncio.gather(quest.command("/start", uid=1), quest.command("/start", uid=2))
    await quest.seed(9, uid=1, endings={2})
    await quest.seed(9, uid=2, endings={7})
    await asyncio.gather(quest.command("/start", uid=1), quest.command("/start", uid=2))
    await quest.click(1, uid=1)  # Fish.
    await quest.click(0, uid=1)  # Toilet.
    await quest.click(0, uid=2)  # Meat.
    await asyncio.gather(quest.command("/save", uid=1), quest.command("/save", uid=2))
    await asyncio.gather(quest.command("/start", uid=1), quest.command("/start", uid=2))
    one, endings_one = await quest.store.read(1)
    two, endings_two = await quest.store.read(2)
    assert (one.scene, one.flags, endings_one) == (17, {"panic_death": True}, {2})
    assert (two.scene, two.flags, endings_two) == (15, {"panic_death": False}, {7})
    assert await quest.store.checkpoint(1) == (17, {"panic_death": True})
    assert await quest.store.checkpoint(2) == (15, {"panic_death": False})
    async with quest.store.session() as db:
        assert set(await db.scalars(select(Session.user_id))) == {1, 2}
        assert await db.scalar(select(func.count()).select_from(Session)) == 2
        assert set(await db.scalars(select(Checkpoint.user_id))) == {1, 2}
        assert await db.scalar(select(func.count()).select_from(Checkpoint)) == 2
    await quest.command("/restart", uid=1)
    await quest.click(label="Да", uid=1)
    assert await quest.store.read(2) == (two, endings_two)
    await quest.command("/load", uid=2)
    loaded, endings = await quest.store.read(2)
    assert (loaded.scene, loaded.flags, endings) == (15, {"panic_death": False}, {7})
    assert (await quest.store.read(1))[0].scene == 1


@pytest.mark.scenario("IT-19")
@pytest.mark.parametrize("existing", [False, True])
async def test_it19_load_without_checkpoint_starts_clean_game(quest, existing):
    if existing:
        await quest.seed(9, flags={"old": True}, endings={2})
    assert await quest.store.checkpoint(1) is None
    await quest.command("/load")
    state, endings = await quest.store.read(1)
    assert state.scene == 1 and state.flags == {} and state.history == ""
    assert endings == ({2} if existing else set())
    assert await quest.store.checkpoint(1) is None
    assert_scene_keyboard(quest, 1)


@pytest.mark.scenario("IT-20")
async def test_it20_unknown_persisted_scene_is_reported_without_mutation(quest):
    state = State(scene=999, flags={"retained": True}, revision=7, token="persisted")
    await quest.store.write(1, state, {2})
    before = await quest.store.read(1)
    with pytest.raises(ValueError, match="Сцена 999 не найдена"):
        await quest.command("/start")
    assert await quest.store.read(1) == before
    assert quest.sessions.states[1] == state
    assert quest.api.deliveries == []


def run_cli(path, cwd):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "quest_bot", "--quest", str(path)],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=20,
    )


@pytest.mark.scenario("IT-21")
async def test_it21_valid_external_content_runs_in_cli_and_application(quest, external_map, tmp_path):
    path = tmp_path / "external.json"
    path.write_text(json.dumps(external_map, ensure_ascii=False), encoding="utf-8")
    result = run_cli(path, tmp_path)
    assert result.returncode == 0 and result.stderr == ""
    assert "Карта загружена: сцен 4, концовок 2" in result.stdout
    await quest.use_content(external_map)
    await quest.command("/start")
    assert_scene_keyboard(quest, 1, indices=[0, 2])
    await quest.click(label="Получить доступ")
    assert_scene_keyboard(quest, 2)
    await quest.click(label="Конец")
    state, endings = await quest.store.read(1)
    assert state.scene == 3 and endings == {1}
    assert "Победа" in quest.last().text


INVALID_CONTENT = [
    "missing_start", "missing_secret_ending", "missing_type", "missing_text",
    "missing_choices", "missing_ending_id", "empty_choices", "start_ref", "secret_ref",
    "next", "conditions", "options", "start_scene", "hit", "hit_by_enemy", "win", "lose",
    "drunk_win", "drunk_lose", "duplicate_ending", "json",
]


@pytest.mark.scenario("IT-22")
@pytest.mark.parametrize("defect", INVALID_CONTENT)
async def test_it22_bad_content_stops_startup_with_diagnostic(external_map, tmp_path, defect):
    raw = external_map
    expected = defect
    if defect.startswith("missing_"):
        field = defect.removeprefix("missing_")
        node = raw if field in {"start", "secret_ending"} else raw["3"] if field == "ending_id" else raw["1"]
        del node[field]
        expected = field
    elif defect == "empty_choices":
        raw["1"]["choices"] = []
        expected = "вариант"
    elif defect in {"start_ref", "secret_ref"}:
        raw["start" if defect == "start_ref" else "secret_ending"] = 999
        expected = "999"
    elif defect == "next":
        raw["1"]["choices"][0]["next"] = 999
    elif defect in {"conditions", "options"}:
        special = ({"note": "conditional", "conditions": [{"flags_required": {}, "next": 999}]}
                   if defect == "conditions" else {"note": "random_choice", "options": [999]})
        raw["1"]["choices"] = [{"text": "Переход", **special}]
    elif defect in {"start_scene", "hit", "hit_by_enemy", "win", "lose"}:
        choice = {"text": "Бой", "note": "battle", "start_scene": 5, "hit": 6,
                  "hit_by_enemy": 7, "win": 3, "lose": 4}
        choice[defect] = 999
        raw["1"]["choices"] = [choice]
        for id in [5, 6, 7]:
            raw[str(id)] = {"type": "scene", "text": "Удар", "choices": [
                {"text": str(n)} for n in range(1, 4)
            ]}
    elif defect.startswith("drunk_"):
        field = defect.removeprefix("drunk_")
        choices = [{"text": str(n), "note": "minigame", "room": "drunk", "win": 3, "lose": 4}
                   for n in range(3)]
        choices[0][field] = 999
        raw["1"]["choices"] = choices
        expected = field
    elif defect == "duplicate_ending":
        raw["4"]["ending_id"] = 1
        expected = "ending_id"
    else:
        expected = "JSON"
    path = tmp_path / "invalid.json"
    path.write_text("{" if defect == "json" else json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    result = run_cli(path, tmp_path)
    assert result.returncode != 0
    assert "Ошибка контента" in result.stderr
    assert str(path) in result.stderr and expected in result.stderr
    assert "Traceback" not in result.stderr
    assert "Карта загружена" not in result.stdout


@pytest.mark.scenario("IT-23")
@pytest.mark.parametrize("round_index", [0, 1, 2])
async def test_it23_wrong_letter_in_each_round_registers_loss(quest, round_index):
    await enter_drunk(quest)
    for word in WORDS[:round_index]:
        for letter in word:
            await quest.click(label=letter)
    assert_drunk_round(quest, round_index)
    await quest.click(label="В" if round_index == 0 else "К")
    state, endings = await quest.store.read(1)
    scene = quest.story.content.scenes[123]
    assert state.scene == 123 and state.game is None
    assert scene.type == "ending" and endings == {scene.ending_id}
    assert f"Концовка #{scene.ending_id}" in quest.last().text
    assert scene.text in quest.last().text


@pytest.mark.scenario("IT-24")
@pytest.mark.parametrize("interval", [1.0, 2.0])
async def test_it24_shuffle_respects_minimum_and_repeated_boundaries(quest, interval):
    with pytest.raises(ValidationError):
        Rules(shuffle_interval=0.999)
    quest.rules = Rules(shuffle_interval=interval)
    await quest.reopen()
    await enter_drunk(quest)
    await quest.click(label="К")
    start = quest.clock.now
    deliveries = len(quest.api.deliveries)
    before, _ = await quest.store.read(1)
    quest.clock.now = start + interval - 0.001
    await quest.timers.update(1)
    assert (await quest.store.read(1))[0] == before
    assert len(quest.api.deliveries) == deliveries
    for number in [1, 2]:
        old_order = [b.text for b in quest.buttons()]
        quest.clock.now = start + interval * number
        await quest.timers.update(1)
        state, _ = await quest.store.read(1)
        assert state.game["word"] == "К" and state.game["round"] == 0
        assert state.game["shuffled"] == quest.clock.now
        assert_drunk_round(quest, 0)
        assert [b.text for b in quest.buttons()] != old_order
        assert len(quest.api.deliveries) == deliveries + number
