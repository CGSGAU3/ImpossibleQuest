"""Shared expected observations, independent of application rendering code."""

WORDS = ("КОТ", "ВОДА", "АРГОН")
DEFINITIONS = (
    "Любитель ловить мышей",
    "Самое распространенное вещество на земле",
    "18-ый элемент периодической таблицы",
)


def assert_scene_keyboard(quest, scene_id, indices=None, uid=1, text=None):
    scene = quest.story.content.scenes[scene_id]
    if indices is None:
        indices = list(range(len(scene.choices)))
    assert quest.last(uid).text == (scene.text if text is None else text)
    buttons = quest.buttons(uid)
    assert [button.text for button in buttons] == [scene.choices[i].text for i in indices]
    token = quest.sessions.states[uid].token
    assert [button.callback_data for button in buttons] == [f"{token}:choice:{i}" for i in indices]
    assert all(len(row) == 1 for row in quest.last(uid).reply_markup.inline_keyboard)


def assert_drunk_round(quest, round_index):
    state = quest.sessions.states[1]
    assert state.game["round"] == round_index
    assert quest.last().text == (
        f"Пьяное Поле Чудес. Раунд {round_index + 1}/3\n"
        f"{DEFINITIONS[round_index]}\nСобрано: {state.game['word']}"
    )
    assert sorted(button.text for button in quest.buttons()) == sorted("КОТВДАРГН")
    assert all(button.callback_data.split(":")[1:] == ["game", button.text]
               for button in quest.buttons())


async def enter_drunk(quest):
    await quest.seed(118)
    await quest.command("/start")
    for _ in range(3):
        await quest.click()
