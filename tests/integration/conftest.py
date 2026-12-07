import json
from pathlib import Path

import pytest

from .support import IntegrationBot


PLAN_PATH = Path(__file__).with_name("plan.json")
PLAN = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
SCENARIOS = {scenario["id"]: scenario for scenario in PLAN["scenarios"]}
if len(SCENARIOS) != len(PLAN["scenarios"]):
    raise pytest.UsageError("Duplicate scenario IDs in integration plan")
if sum(scenario["negative"] for scenario in SCENARIOS.values()) < 3:
    raise pytest.UsageError("Integration plan must contain at least three negative scenarios")
for scenario in SCENARIOS.values():
    if not scenario["requirements"] or not set(scenario["requirements"]) <= set(PLAN["fs_requirement_ids"]):
        raise pytest.UsageError(f"{scenario['id']}: missing or unknown FS requirements")


def pytest_collection_modifyitems(items):
    """Keep scenario IDs, FS links and negative selection tied to the plan."""
    for item in items:
        if not item.path.is_relative_to(PLAN_PATH.parent):
            continue
        marker = item.get_closest_marker("scenario")
        if marker is None or len(marker.args) != 1 or marker.args[0] not in SCENARIOS:
            raise pytest.UsageError(f"{item.nodeid}: missing or unknown scenario ID")
        scenario = SCENARIOS[marker.args[0]]
        if not scenario["requirements"]:
            raise pytest.UsageError(f"{scenario['id']}: no FS requirements")
        item.add_marker(pytest.mark.integration)
        if scenario["negative"]:
            item.add_marker(pytest.mark.negative)
        item.user_properties.extend([
            ("scenario", scenario["id"]),
            ("fs_requirements", ", ".join(scenario["requirements"])),
        ])


@pytest.fixture
def external_map():
    return {
        "start": 1, "secret_ending": 4,
        "1": {"type": "scene", "text": "Вход", "choices": [
            {"text": "Получить доступ", "next": 2, "flags": {"access": True, "visited": True}},
            {"text": "Закрытый путь", "next": 3, "flags_required": {"access": True}},
            {"text": "Прямо", "next": 2},
        ]},
        "2": {"type": "scene", "text": "Перекресток", "choices": [
            {"text": "Назад", "next": 1}, {"text": "Конец", "next": 3},
        ]},
        "3": {"type": "ending", "text": "Победа", "choices": [], "ending_id": 1, "desc": "Победа"},
        "4": {"type": "ending", "text": "Секрет", "choices": [], "ending_id": 2, "desc": "Секрет"},
    }


@pytest.fixture
async def quest(tmp_path):
    bot = IntegrationBot(tmp_path / "integration.db")
    await bot.open()
    try:
        yield bot
    finally:
        await bot.close()
