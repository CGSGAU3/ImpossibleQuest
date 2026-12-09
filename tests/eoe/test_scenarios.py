"""ST-01--ST-15 from the approved system plan, through the real Telegram API."""

import asyncio
import time

import pytest

from .support import (
    CONTENT, SECRET_ROUTE, TO_BATTLE, TO_DRUNK, TO_ENDING_2, TO_LOST,
    TO_LOST_SAFE, TO_MEAL, TO_TREE, assert_scene, buttons, scene_matches,
)

pytestmark = [pytest.mark.eoe, pytest.mark.asyncio(loop_scope="session")]


@pytest.mark.system_scenario("ST-01")
async def test_st01_start_help_and_first_choice(eoe_bot):
    player = eoe_bot.first
    help_message = await player.command("/help")
    assert help_message.raw_text == (
        "/start: начать или продолжить\n/help: справка\n"
        "/restart: начать заново с подтверждением\n/endings: прогресс\n"
        "/save: сохранить чекпоинт\n/load: загрузить чекпоинт"
    )
    await player.start()
    await player.choose_scene(2, number=1)


@pytest.mark.system_scenario("ST-02")
async def test_st02_reconnect_and_restart_preserve_progress(eoe_bot):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_ENDING_2, 5)
    await player.endings({2})
    await player.choose_scene(1, label="Начать заново")
    await player.follow(TO_MEAL, 9)
    await player.choose_scene(15, label="Рыбу")
    assert (await player.command("/save")).raw_text == "Чекпоинт сохранен"
    await player.choose_scene(17, number=1)

    await player.client.disconnect()
    await eoe_bot.process.restart()  # Same real SQLite file; no DB inspection or seeding.
    await player.client.connect()
    resumed = await player.command("/start")
    assert_scene(resumed, 17)
    await player.endings({2})
    assert_scene(await player.command("/load"), 15)
    await player.choose_scene(19, number=3)
    await player.choose_scene(28, number=1)  # Fish decision also survived the restart.
    await player.endings({2, 7})


@pytest.mark.system_scenario("ST-03")
@pytest.mark.parametrize("meal,destination", [("Мясо", 27), ("Рыбу", 28)], ids=["meat", "fish"])
async def test_st03_previous_meal_changes_the_branch(eoe_bot, meal, destination):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_MEAL, 9)
    await player.choose_scene(15, label=meal)
    await player.choose_scene(17, number=1)
    await player.choose_scene(19, number=2)
    await player.choose_scene(destination, number=1)


@pytest.mark.system_scenario("ST-04")
async def test_st04_restart_cancel_and_confirm(eoe_bot):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_ENDING_2, 5)
    await player.choose_scene(1, label="Начать заново")
    await player.follow(TO_MEAL, 9)
    await player.choose_scene(15, label="Рыбу")
    confirmation = await player.command("/restart")
    assert "Открытые концовки сохранятся" in confirmation.raw_text
    assert [b.text for b in buttons(confirmation)] == ["Да", "Нет"]
    await player.choose_scene(15, label="Нет")
    await player.choose_scene(17, number=1)
    await player.restart()
    await player.endings({2})
    assert_scene(await player.command("/start"), 1)


@pytest.mark.system_scenario("ST-05")
async def test_st05_last_checkpoint_replaces_previous_save(eoe_bot):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_MEAL, 9)
    await player.choose_scene(15, label="Рыбу")
    assert (await player.command("/save")).raw_text == "Чекпоинт сохранен"
    await player.choose_scene(17, number=1)
    assert_scene(await player.command("/load"), 15)
    await player.choose_scene(17, number=1)
    assert (await player.command("/save")).raw_text == "Чекпоинт сохранен"
    await player.choose_scene(19, number=2)
    assert_scene(await player.command("/load"), 17)
    await player.choose_scene(19, number=2)
    await player.choose_scene(28, number=1)
    await player.endings({7})


@pytest.mark.system_scenario("ST-06")
@pytest.mark.parametrize("mode", ["battle", "lost", "drunk"])
async def test_st06_restricted_save_load_keep_the_checkpoint(eoe_bot, mode):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_MEAL, 9)
    assert (await player.command("/save")).raw_text == "Чекпоинт сохранен"
    route, destination = {
        "battle": (TO_BATTLE, 53), "lost": (TO_LOST, 83), "drunk": (TO_DRUNK, 118),
    }[mode]
    await player.follow(route[len(TO_MEAL):], destination)
    if mode == "battle":
        await player.choose_scene(54, number=1)
    elif mode == "lost":
        await enter_lost(player)
    else:
        await enter_drunk(player)
    before = await player.refresh()
    before_labels = sorted(b.text for b in buttons(before))
    for command in ("/save", "/load"):
        response = await player.command(command)
        assert ("только в обычной сцене" in response.raw_text
                or "недоступна в бою и мини-игре" in response.raw_text)
        unchanged = await player.refresh()
        assert sorted(b.text for b in buttons(unchanged)) == before_labels
        if mode == "battle":
            assert unchanged.raw_text == before.raw_text
        elif mode == "lost":
            assert unchanged.raw_text.rstrip().endswith("Введено:")
        else:
            assert unchanged.raw_text == before.raw_text
    if mode == "battle":
        await finish_battle(player)
    elif mode == "lost":
        await player.choose_scene(86, label="8")
    else:
        await player.choose_scene(123, label="В")
    assert (await player.command("/save")).raw_text == "Сохранение доступно только в обычной сцене"
    assert_scene(await player.command("/load"), 9)


@pytest.mark.system_scenario("ST-07")
@pytest.mark.parametrize("ending_button", ["Начать заново", "Концовки"], ids=["new", "list"])
async def test_st07_ending_uniqueness_and_both_buttons(eoe_bot, ending_button):
    player = eoe_bot.first
    await player.start()
    ending = await player.follow(TO_ENDING_2, 5)
    assert ending.raw_text.startswith("!!! НОВАЯ КОНЦОВКА !!!\n\nКонцовка #2")
    await player.endings({2})
    await player.restart()
    repeated = await player.follow(TO_ENDING_2, 5)
    assert "НОВАЯ КОНЦОВКА" not in repeated.raw_text
    await player.endings({2})
    if ending_button == "Начать заново":
        await player.choose_scene(1, label=ending_button)
    else:
        listing = await player.click(label=ending_button, predicate=lambda m: m.raw_text.startswith("Открыто "))
        assert listing.raw_text.startswith("Открыто 1 из 38\n\n2. ")
        assert not buttons(listing)
    assert_scene(await player.command("/start"), 1)
    await player.endings({2})


@pytest.mark.system_scenario("ST-08")
async def test_st08_battle_follows_observed_hp_and_random_outcome(eoe_bot):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_BATTLE, 53)
    await player.choose_scene(54, number=1)
    await finish_battle(player)


@pytest.mark.system_scenario("ST-09")
async def test_st09_drunk_three_rounds_shuffle_and_wrong_letter(eoe_bot):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_DRUNK, 118)
    await enter_drunk(player)
    await player.click(label="К", predicate=lambda m: m.raw_text.endswith("Собрано: К"))
    before = await player.refresh()
    order = [b.text for b in buttons(before)]
    mark = player.serial
    shuffled = await player.wait(
        lambda m: m.id == before.id and m.raw_text == before.raw_text
        and [b.text for b in buttons(m)] != order,
        after=mark, timeout=15,
    )
    assert sorted(b.text for b in buttons(shuffled)) == sorted(order)
    assert shuffled.raw_text.endswith("Собрано: К")
    for round_number, word, prefix in [(1, "ОТ", "К"), (2, "ВОДА", ""), (3, "АРГОН", "")]:
        for index, letter in enumerate(word):
            prefix += letter
            last = index == len(word) - 1
            if last and round_number == 3:
                await player.choose_scene(124, label=letter)
            elif last:
                await player.click(
                    label=letter,
                    predicate=lambda m, n=round_number + 1: (
                        f"Раунд {n}/3\n" in m.raw_text and m.raw_text.rstrip().endswith("Собрано:")
                    ),
                )
                assert_drunk(await player.refresh(), round_number + 1, "")
            else:
                await player.click(
                    label=letter,
                    predicate=lambda m, p=prefix: m.raw_text.endswith(f"Собрано: {p}"),
                )
                assert_drunk(await player.refresh(), round_number, prefix)
    await player.choose_scene(125, number=1)
    await player.restart()
    await player.follow(TO_DRUNK, 118)
    await enter_drunk(player)
    await player.choose_scene(123, label="В")
    await player.endings({28, 29})


@pytest.mark.system_scenario("ST-10")
@pytest.mark.parametrize("route,destination", [(TO_LOST, 85), (TO_LOST_SAFE, 98)], ids=["friend-death", "friend-safe"])
async def test_st10_lost_correct_code_and_previous_friendship(eoe_bot, route, destination):
    player = eoe_bot.first
    await player.start()
    await player.follow(route, 83)
    await enter_lost(player)
    code = ["4", "8", "15", "16", "23", "42"]
    for index, number in enumerate(code):
        if index == len(code) - 1:
            await player.choose_scene(destination, label=number)
        else:
            entered = "Введено: " + " ".join(code[:index + 1])
            response = await player.click(
                label=number, predicate=lambda m, expected=entered: m.raw_text.endswith(expected),
            )
            assert {b.text for b in buttons(response)} == set(code)


@pytest.mark.system_scenario("ST-11")
@pytest.mark.parametrize("outcome", ["wrong-code", "timeout"])
async def test_st11_lost_failure_and_expired_keyboard(eoe_bot, outcome):
    player = eoe_bot.first
    await player.start()
    await player.follow(TO_LOST_SAFE, 83)
    started = time.monotonic()
    await enter_lost(player)
    old = await player.refresh()
    old_data = buttons(old)[0].data
    # Keep one actually visible old keyboard: /start sends a second message.
    resumed = await player.command("/start")
    assert "Введите код." in resumed.raw_text and resumed.id != old.id
    mark = player.serial
    if outcome == "wrong-code":
        await player.choose_scene(86, label="8")
    else:
        result = await player.wait(lambda m: scene_matches(m, 86), after=mark, timeout=85)
        assert_scene(result, 86)
        assert time.monotonic() - started >= 59
    await player.pace()
    rejected = await player.callback(old, old_data)
    assert rejected.message and "устарела" in rejected.message
    assert_scene(await player.command("/start"), 86)
    await player.endings({21})


@pytest.mark.system_scenario("ST-12")
async def test_st12_real_five_minutes_and_cancelled_wait(eoe_bot):
    waiting, leaving = eoe_bot.players
    await asyncio.gather(waiting.start(), leaving.start())
    await asyncio.gather(waiting.follow(TO_TREE, 44), leaving.follow(TO_TREE, 44))
    started = time.monotonic()
    await asyncio.gather(
        waiting.choose_scene(45, number=1), leaving.choose_scene(45, number=1),
    )
    # Two independent playthroughs share the same real five-minute observation window.
    both_entered = time.monotonic()
    await leaving.choose_scene(47, number=2)
    leave_mark = leaving.serial
    result = await waiting.wait(
        lambda m: scene_matches(m, 46), after=waiting.serial, timeout=335,
    )
    assert_scene(result, 46)
    assert time.monotonic() - started >= 299
    await asyncio.sleep(max(0, both_entered + 302 - time.monotonic()))
    assert not any(
        serial > leave_mark and scene_matches(message, 46)
        for serial, message in leaving.records
    )
    assert_scene(await leaving.command("/start"), 47)
    await waiting.endings({12})
    await leaving.endings(set())


@pytest.mark.system_scenario("ST-13")
async def test_st13_secret_ending_from_the_whole_public_route(eoe_bot):
    player = eoe_bot.first
    await player.start()
    result = await player.follow(SECRET_ROUTE, 161)
    assert "Концовка #38" in result.raw_text
    await player.endings({38})
    await player.choose_scene(1, label="Начать заново")
    await player.endings({38})


@pytest.mark.system_scenario("ST-14")
async def test_st14_two_users_have_independent_progress_and_checkpoints(eoe_bot):
    first, second = eoe_bot.players
    await asyncio.gather(first.start(), second.start())
    await first.follow(TO_ENDING_2, 5)
    await first.choose_scene(1, label="Начать заново")
    await asyncio.gather(first.follow(TO_MEAL, 9), second.follow(TO_MEAL, 9))
    await asyncio.gather(
        first.choose_scene(15, label="Мясо"), second.choose_scene(15, label="Рыбу"),
    )
    await second.choose_scene(17, number=1)
    for result in await asyncio.gather(first.command("/save"), second.command("/save")):
        assert result.raw_text == "Чекпоинт сохранен"
    await asyncio.gather(first.endings({2}), second.endings(set()))
    await first.restart()
    await second.choose_scene(19, number=2)
    assert_scene(await second.command("/load"), 17)
    assert_scene(await first.command("/start"), 1)
    assert_scene(await first.command("/load"), 15)
    await first.choose_scene(19, number=3)
    await first.choose_scene(27, number=1)
    await second.choose_scene(19, number=2)
    await second.choose_scene(28, number=1)
    await asyncio.gather(first.endings({2}), second.endings({7}))


@pytest.mark.system_scenario("ST-15")
async def test_st15_old_callback_and_unknown_command_preserve_scene(eoe_bot):
    player = eoe_bot.first
    old = await player.start()
    data = buttons(old)[0].data
    assert_scene(await player.command("/start"), 1)
    await player.choose_scene(2, number=1)
    await player.pace()
    answer = await player.callback(old, data)
    assert answer.message and "устарела" in answer.message
    assert_scene(await player.refresh(), 2)
    assert (await player.command("/unknown_eoe_command")).raw_text == "Неизвестная команда"
    assert_scene(await player.command("/start"), 2)
    await player.choose_scene(9, number=1)
    await player.endings(set())


async def enter_lost(player):
    result = await player.click(number=1, predicate=lambda m: m.raw_text.startswith("Введите код."))
    assert result.raw_text.rstrip().endswith("Введено:")
    assert {b.text for b in buttons(result)} == {"4", "8", "15", "16", "23", "42"}
    return result


def assert_drunk(message, round_number, prefix):
    definitions = [
        "Любитель ловить мышей",
        "Самое распространенное вещество на земле",
        "18-ый элемент периодической таблицы",
    ]
    # Telegram trims trailing spaces, including the separator after an empty word.
    assert message.raw_text.rstrip() == (
        f"Пьяное Поле Чудес. Раунд {round_number}/3\n"
        f"{definitions[round_number - 1]}\nСобрано: {prefix}"
    ).rstrip()
    assert sorted(b.text for b in buttons(message)) == sorted("КОТВДАРГН")


async def enter_drunk(player):
    for count in (2, 1):
        result = await player.click(number=1, predicate=lambda m, n=count: len(buttons(m)) == n)
        assert len(buttons(result)) == count
    result = await player.click(number=1, predicate=lambda m: "Раунд 1/3\n" in m.raw_text)
    assert_drunk(result, 1, "")
    return result


async def finish_battle(player):
    """Keep the real RNG: derive only HP changes from the messages actually shown."""
    player_hp, enemy_hp = 10, 7
    labels = [choice["text"][:60] for choice in CONTENT["54"]["choices"]]
    for turn in range(16):
        message = await player.click(number=turn % 3 + 1)
        if scene_matches(message, 57):
            player_hp -= 1
            assert player_hp == 0 and enemy_hp > 0
            assert_scene(message, 57)
            return message
        if scene_matches(message, 58):
            enemy_hp -= 1
            assert enemy_hp == 0 and player_hp > 0
            assert_scene(message, 58)
            return message
        if message.raw_text.startswith("Ты попал!"):
            enemy_hp -= 1
            assert enemy_hp > 0
            assert message.raw_text == CONTENT["56"]["text"].replace("{}", str(enemy_hp))
        else:
            player_hp -= 1
            assert player_hp > 0
            assert message.raw_text == CONTENT["55"]["text"].replace("{}", str(player_hp))
        assert [b.text for b in buttons(message)] == labels
    raise AssertionError("Battle did not finish within the maximum possible 16 turns")
