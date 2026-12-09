import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio

from .support import BotProcess, Credentials, Journal, Player, REQUIRED_SECRETS


PLAN_PATH = Path(__file__).with_name("plan.json")
PLAN = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
SCENARIOS = {scenario["id"]: scenario for scenario in PLAN["scenarios"]}


def pytest_addoption(parser):
    group = parser.getgroup("Telegram system tests")
    group.addoption("--eoe", action="store_true", help="Run real Telegram system tests")
    group.addoption("--eoe-secrets-file", metavar="JSON",
                    help="Local sessions JSON; the bot token still comes from the environment")
    group.addoption("--eoe-artifacts", default="reports/eoe", metavar="DIR",
                    help="Directory for sanitised system-test logs")
    group.addoption("--eoe-python", default=sys.executable, metavar="PYTHON",
                    help="Python interpreter used to start the real bot")


def pytest_collection_modifyitems(config, items):
    if len(SCENARIOS) != 15 or set(SCENARIOS) != {f"ST-{i:02}" for i in range(1, 16)}:
        raise pytest.UsageError("The system plan must contain exactly ST-01 through ST-15")
    for item in items:
        if not item.path.is_relative_to(PLAN_PATH.parent):
            continue
        marker = item.get_closest_marker("system_scenario")
        if marker is None or len(marker.args) != 1 or marker.args[0] not in SCENARIOS:
            raise pytest.UsageError(f"{item.nodeid}: missing or unknown system scenario")
        scenario = SCENARIOS[marker.args[0]]
        item.add_marker(pytest.mark.eoe)
        if scenario["negative"]:
            item.add_marker(pytest.mark.negative)
        item.user_properties.extend([
            ("scenario", scenario["id"]),
            ("fs_requirements", ", ".join(scenario["requirements"])),
        ])
        if not config.getoption("--eoe"):
            item.add_marker(pytest.mark.skip(reason="Real Telegram tests require --eoe"))


def pytest_runtest_logreport(report):
    """Make failures visible as GitHub annotations without exposing credentials."""
    if (os.environ.get("GITHUB_ACTIONS") != "true" or not report.failed
            or not report.nodeid.replace("\\", "/").startswith("tests/eoe/")):
        return
    details = report.longreprtext
    values = sorted((os.environ.get(name, "") for name in REQUIRED_SECRETS), key=len, reverse=True)
    for value in filter(None, values):
        details = details.replace(value, "[REDACTED]")
    details = re.sub(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{20,}\b", "[BOT_TOKEN]", details)

    def escape(value):
        return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    title = escape(report.nodeid).replace(",", "%2C").replace(":", "%3A")
    print(f"::error title={title}::{escape(details[-3500:])}")


@pytest.fixture(scope="session")
def eoe_credentials(pytestconfig):
    try:
        return Credentials.read(os.environ, pytestconfig.getoption("--eoe-secrets-file"))
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def eoe_accounts(eoe_credentials, pytestconfig):
    import aiohttp
    try:
        from telethon.sessions import StringSession
        from .telegram_client import FloodWaitClient
    except ImportError:
        raise pytest.UsageError("Install requirements-eoe.txt before using --eoe") from None

    logging.getLogger("telethon").setLevel(logging.WARNING)
    credentials = eoe_credentials
    clients = []
    flood_journal = Journal(
        Path(pytestconfig.getoption("--eoe-artifacts")).resolve() / "flood-wait.log",
        credentials.secret_values(),
    )
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.get(
                f"https://api.telegram.org/bot{credentials.bot_token}/getMe",
            ) as response:
                body = await response.json()
                if response.status != 200 or not body.get("ok"):
                    raise pytest.UsageError("SYSTEM_TEST_BOT_TOKEN was rejected by Telegram")
                username = body["result"].get("username")
                if not username:
                    raise pytest.UsageError("The test bot has no Telegram username")
        ids = set()
        peers = []
        for number, serialized in enumerate(credentials.sessions, 1):
            def report_wait(seconds, rpc_name, account=number):
                notice = (
                    f"player{account}: Telegram FloodWait; waiting {seconds} s "
                    f"before retrying {rpc_name}"
                )
                flood_journal.write(notice)
                logging.getLogger("eoe.flood_wait").warning(notice)

            client = FloodWaitClient(
                StringSession(serialized), credentials.api_id, credentials.api_hash,
                device_model=f"ImpossibleQuest EOE account {number}",
                timeout=10, connection_retries=2, request_retries=2,
                on_flood_wait=report_wait,
            )
            clients.append(client)
            # connect() also performs get_me/GetState RPCs. An outer 30-second
            # timeout would cancel their legitimate FloodWait cooldown.
            await client.connect()
            if not await client.is_user_authorized():
                raise pytest.UsageError(f"TG_SESSION_{number} is no longer authorised")
            user = await client.get_me()
            if user is None or user.bot or user.id in ids:
                raise pytest.UsageError("TG_SESSION_1 and TG_SESSION_2 must be different users")
            ids.add(user.id)
            peers.append(await client.get_input_entity(username))
        yield SimpleNamespace(clients=clients, peers=peers)
    except pytest.UsageError:
        raise
    except Exception as error:
        # RPC/HTTP exceptions can contain a request URL. Never include it in JUnit.
        raise pytest.UsageError(
            f"Telegram connection failed ({type(error).__name__}); "
            "check the five secrets, network access and Telegram limits"
        ) from None
    finally:
        await asyncio.gather(*(client.disconnect() for client in clients), return_exceptions=True)


@pytest_asyncio.fixture(loop_scope="session")
async def eoe_bot(eoe_accounts, eoe_credentials, pytestconfig, tmp_path, request):
    directory = Path(pytestconfig.getoption("--eoe-artifacts")).resolve()
    case = re.sub(r"[^a-zA-Z0-9_-]+", "-", request.node.name).strip("-")
    transcript = Journal(directory / f"{case}-telegram.log", eoe_credentials.secret_values())
    bot_log = Journal(directory / f"{case}-bot.log", eoe_credentials.secret_values())
    process = BotProcess(
        pytestconfig.getoption("--eoe-python"), tmp_path / "system.db",
        eoe_credentials.bot_token, bot_log, tmp_path,
    )
    players = [
        Player(client, peer, f"player{number}", transcript)
        for number, (client, peer) in enumerate(
            zip(eoe_accounts.clients, eoe_accounts.peers), 1,
        )
    ]
    try:
        for player in players:
            await player.open()
        await process.start()
        yield SimpleNamespace(process=process, players=players, first=players[0], second=players[1])
    finally:
        try:
            await process.stop()
        finally:
            for player in players:
                player.close()
