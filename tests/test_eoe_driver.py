"""Offline regression checks for the Telegram test driver, not ST scenarios."""

import asyncio
from types import SimpleNamespace

import pytest

from eoe.support import CallbackDataInvalid, Credentials, Journal, Player, REQUIRED_SECRETS


def message(mid, text, labels=()):
    return SimpleNamespace(
        id=mid, raw_text=text,
        buttons=[[SimpleNamespace(text=label, data=label.encode())] for label in labels],
    )


@pytest.fixture
def driver(tmp_path):
    return Player(None, None, "player1", Journal(tmp_path / "driver.log", ["secret-value"]),
                  action_interval=0, readback_interval=0.01)


async def test_driver_ignores_historical_messages_and_handles_edits(driver):
    driver.floor = 100
    await driver.observe(SimpleNamespace(message=message(100, "old keyboard", ["old"])))
    assert driver.serial == 0
    await driver.observe(SimpleNamespace(message=message(101, "first", ["next"])))
    mark = driver.serial
    await driver.observe(SimpleNamespace(message=message(101, "edited", ["new"])))
    result = await driver.wait(lambda m: m.raw_text == "edited", after=mark)
    assert result.id == 101 and driver.current is result


async def test_driver_command_does_not_consume_a_timer_edit(driver):
    class Client:
        async def send_message(self, peer, text):
            await driver.observe(SimpleNamespace(message=message(101, "timer tick", ["4"])))
            await driver.observe(SimpleNamespace(message=message(103, "command reply")))
            return message(102, text)

    driver.client = Client()
    result = await driver.command("/save")
    assert result.raw_text == "command reply"


async def test_driver_wait_accepts_an_update_arriving_after_it_started(driver):
    async def deliver():
        await asyncio.sleep(0)
        await driver.observe(SimpleNamespace(message=message(1, "ready", ["go"])))

    delivery = asyncio.create_task(deliver())
    result = await driver.wait(lambda m: m.raw_text == "ready", timeout=1)
    await delivery
    assert result.raw_text == "ready"


async def test_driver_wait_times_out_instead_of_accepting_an_old_record(driver):
    await driver.observe(SimpleNamespace(message=message(1, "ready", ["go"])))
    with pytest.raises(AssertionError, match="timed out"):
        await driver.wait(lambda m: True, after=driver.serial, timeout=0.01)


async def test_driver_callback_ack_is_not_mistaken_for_the_edited_game(driver):
    initial = message(1, "scene", ["go"])
    driver.current = initial

    class Client:
        async def get_messages(self, peer, ids):
            return initial

    async def callback(old, data):
        async def edit():
            await asyncio.sleep(0.01)
            await driver.observe(SimpleNamespace(message=message(1, "destination", ["next"])))
        asyncio.create_task(edit())
        return SimpleNamespace(message=None)

    driver.client = Client()
    driver.callback = callback
    result = await driver.click(number=1, predicate=lambda m: m.raw_text == "destination")
    assert result.raw_text == "destination"


async def test_click_recovers_a_delivered_edit_without_a_push_event(driver):
    initial = message(101, "loaded checkpoint", ["sleep"])
    destination = message(101, "destination", ["next"])
    driver.current = initial
    stored = initial
    calls = []

    class Client:
        async def get_messages(self, peer, ids):
            assert ids == initial.id
            return stored

    async def callback(old, data):
        nonlocal stored
        calls.append(data)
        stored = destination  # Telegram stores the edit; no MessageEdited arrives.
        return SimpleNamespace(message=None)

    driver.client = Client()
    driver.callback = callback
    result = await driver.click(number=1, predicate=lambda m: m.raw_text == "destination")
    assert result is destination and driver.current is destination
    assert calls == [b"sleep"]
    assert '"source": "readback"' in driver.journal.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("server_text", ["loaded checkpoint", "wrong destination"])
async def test_readback_cannot_hide_a_missing_or_wrong_scene(driver, server_text):
    initial = message(101, "loaded checkpoint", ["sleep"])
    driver.current = initial
    stored = initial
    calls = []

    class Client:
        async def get_messages(self, peer, ids):
            return stored

    async def callback(old, data):
        nonlocal stored
        calls.append(data)
        stored = message(101, server_text, ["sleep"])
        return SimpleNamespace(message=None)

    driver.client = Client()
    driver.callback = callback
    with pytest.raises(AssertionError, match="timed out") as error:
        await driver.click(number=1, predicate=lambda m: m.raw_text == "destination", timeout=0.04)
    assert server_text in str(error.value)
    assert calls == [b"sleep"]


async def test_click_uses_no_extra_reads_when_the_push_event_arrives(driver):
    initial = message(101, "scene", ["go"])
    driver.current = initial
    reads = []

    class Client:
        async def get_messages(self, peer, ids):
            reads.append(ids)
            return initial

    async def callback(old, data):
        await driver.observe(SimpleNamespace(message=message(101, "destination", ["next"])))
        return SimpleNamespace(message=None)

    driver.client = Client()
    driver.callback = callback
    await driver.click(number=1, predicate=lambda m: m.raw_text == "destination")
    assert reads == [101]  # Only the normal pre-click keyboard refresh.


async def test_readback_does_not_treat_an_unchanged_snapshot_as_a_new_update(driver):
    initial = message(101, "scene", ["go"])
    await driver.observe(SimpleNamespace(message=initial))
    driver.current = initial
    mark = driver.serial

    class Client:
        async def get_messages(self, peer, ids):
            return initial

    driver.client = Client()
    with pytest.raises(AssertionError, match="timed out"):
        await driver.wait(lambda m: True, after=mark, timeout=0.03, read_message_id=101)
    assert driver.serial == mark


@pytest.mark.parametrize("trailing", ["", " "], ids=["telegram-trimmed", "untrimmed"])
async def test_lost_entry_accepts_the_real_shuffled_keyboard(trailing):
    from eoe.test_scenarios import enter_lost

    shuffled = message(1, "Введите код. Осталось: 59 сек.\nВведено:" + trailing,
                       ["42", "15", "4", "23", "8", "16"])

    class Client:
        async def click(self, **kwargs):
            assert kwargs["predicate"](shuffled)
            return shuffled

    assert await enter_lost(Client()) is shuffled


@pytest.mark.parametrize("trailing", ["", " "], ids=["telegram-trimmed", "untrimmed"])
def test_drunk_empty_word_accepts_telegram_trimming(trailing):
    from eoe.test_scenarios import assert_drunk

    view = message(1, "Пьяное Поле Чудес. Раунд 1/3\nЛюбитель ловить мышей\nСобрано:" + trailing,
                   list("НГРАДВТОК"))
    assert_drunk(view, 1, "")
    with pytest.raises(AssertionError):
        assert_drunk(view, 1, "К")


@pytest.mark.parametrize("rejection", ["bot", "telegram"])
async def test_drunk_click_retries_a_rejected_stale_button_by_its_label(driver, rejection):
    text = "Пьяное Поле Чудес. Раунд 1/3\nЛюбитель ловить мышей\nСобрано: "
    initial = message(1, text, ["К", "О"])
    shuffled = message(1, text, ["О", "К"])
    shuffled.buttons[1][0].data = b"new:game:K"
    current = initial
    driver.current = initial
    called = []

    class Client:
        async def get_messages(self, peer, ids):
            return current

    async def callback(old, data):
        nonlocal current
        called.append(data)
        if len(called) == 1:
            current = shuffled
            await driver.observe(SimpleNamespace(message=shuffled))
            if rejection == "telegram":
                raise CallbackDataInvalid("DATA_INVALID")
            return SimpleNamespace(message="Эта кнопка устарела. Нажми /start")
        current = message(1, text + "К", ["О", "К"])
        await driver.observe(SimpleNamespace(message=current))
        return SimpleNamespace(message=None)

    driver.client = Client()
    driver.callback = callback
    result = await driver.click(label="К", predicate=lambda m: m.raw_text.endswith("Собрано: К"))
    assert result.raw_text.endswith("Собрано: К")
    assert called == ["К".encode(), b"new:game:K"]


@pytest.mark.parametrize("rejection", ["bot", "telegram"])
async def test_normal_scene_stale_rejection_is_never_retried(driver, rejection):
    initial = message(1, "Обычная сцена", ["go"])
    driver.current = initial
    called = []

    class Client:
        async def get_messages(self, peer, ids):
            return initial

    async def callback(old, data):
        called.append(data)
        if rejection == "telegram":
            raise CallbackDataInvalid("DATA_INVALID")
        return SimpleNamespace(message="Эта кнопка устарела. Нажми /start")

    driver.client = Client()
    driver.callback = callback
    error, match = (CallbackDataInvalid, "DATA_INVALID") if rejection == "telegram" else (
        AssertionError, "устарела",
    )
    with pytest.raises(error, match=match):
        await driver.click(label="go")
    assert len(called) == 1


@pytest.mark.parametrize("change,match", [
    ("word", "input changed"), ("round", "input changed"),
    ("token-unchanged", "data did not change"),
])
async def test_drunk_data_invalid_is_not_replayed_after_other_state_changes(driver, change, match):
    text = "Пьяное Поле Чудес. Раунд 1/3\nЛюбитель ловить мышей\nСобрано:"
    initial = message(101, text, ["К", "О"])
    driver.current = initial
    stored = initial
    calls = []

    class Client:
        async def get_messages(self, peer, ids):
            return stored

    async def callback(old, data):
        nonlocal stored
        calls.append(data)
        updated_text = text + " К" if change == "word" else text.replace("1/3", "2/3")
        if change == "token-unchanged":
            updated_text = text
        stored = message(101, updated_text, ["О", "К"])
        raise CallbackDataInvalid("DATA_INVALID")

    driver.client = Client()
    driver.callback = callback
    with pytest.raises(AssertionError, match=match):
        await driver.click(label="К")
    assert len(calls) == 1


async def test_drunk_shuffle_retries_are_bounded(driver):
    text = "Пьяное Поле Чудес. Раунд 1/3\nЛюбитель ловить мышей\nСобрано:"
    stored = message(101, text, ["К", "О"])
    driver.current = stored
    calls = []

    class Client:
        async def get_messages(self, peer, ids):
            return stored

    async def callback(old, data):
        nonlocal stored
        calls.append(data)
        stored = message(101, text, ["К", "О"])
        stored.buttons[0][0].data = f"token-{len(calls)}:game:K".encode()
        raise CallbackDataInvalid("DATA_INVALID")

    driver.client = Client()
    driver.callback = callback
    with pytest.raises(AssertionError, match="DATA_INVALID"):
        await driver.click(label="К")
    assert len(calls) == 4


def test_artifact_journal_redacts_exact_secrets_and_tokens(tmp_path):
    journal = Journal(tmp_path / "trace.log", ["session-string", "a" * 32])
    journal.write("session-string " + "a" * 32 + " https://api.telegram.org/bot123456:" + "B" * 35 + "/getMe")
    contents = journal.path.read_text(encoding="utf-8")
    assert "session-string" not in contents and "a" * 32 not in contents
    assert "B" * 35 not in contents
    assert "[REDACTED]" in contents and "[BOT_TOKEN]" in contents


def test_credentials_missing_configuration_lists_names_not_values():
    with pytest.raises(ValueError) as error:
        Credentials.read({"TG_API_HASH": "sensitive-hash"})
    assert "TG_SESSION_1" in str(error.value)
    assert "sensitive-hash" not in str(error.value)


def test_credentials_repr_does_not_disclose_values():
    env = dict(zip(REQUIRED_SECRETS, [
        "123456", "a" * 32, "session-one", "session-two", "987654:" + "B" * 35,
    ]))
    credentials = Credentials.read(env)
    assert all(value not in repr(credentials) for value in env.values())
    with pytest.raises(ValueError, match="different"):
        Credentials.read({**env, "TG_SESSION_2": env["TG_SESSION_1"]})


def test_ci_failure_annotation_masks_secrets_and_escapes_control_lines(monkeypatch, capsys):
    from eoe.conftest import pytest_runtest_logreport

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("TG_SESSION_1", "private-session")
    pytest_runtest_logreport(SimpleNamespace(
        failed=True, nodeid="tests/eoe/test_scenarios.py::test_st01",
        longreprtext="AssertionError: private-session\n::notice::untrusted",
    ))
    output = capsys.readouterr().out
    assert "private-session" not in output
    assert "[REDACTED]%0A::notice::untrusted" in output
    assert output.count("\n") == 1
