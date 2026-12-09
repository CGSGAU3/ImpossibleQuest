"""Offline regression checks for the Telegram test driver, not ST scenarios."""

import asyncio
from types import SimpleNamespace

import pytest

from eoe.support import Credentials, Journal, Player, REQUIRED_SECRETS


def message(mid, text, labels=()):
    return SimpleNamespace(
        id=mid, raw_text=text,
        buttons=[[SimpleNamespace(text=label, data=label.encode())] for label in labels],
    )


@pytest.fixture
def driver(tmp_path):
    return Player(None, None, "player1", Journal(tmp_path / "driver.log", ["secret-value"]),
                  action_interval=0)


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


async def test_lost_entry_accepts_the_real_shuffled_keyboard():
    from eoe.test_scenarios import enter_lost

    shuffled = message(1, "Введите код. Осталось: 59 сек.\nВведено: ",
                       ["42", "15", "4", "23", "8", "16"])

    class Client:
        async def click(self, **kwargs):
            assert kwargs["predicate"](shuffled)
            return shuffled

    assert await enter_lost(Client()) is shuffled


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
