import pytest

from .support import IntegrationBot


@pytest.fixture
async def quest(tmp_path):
    bot = IntegrationBot(tmp_path / "integration.db")
    await bot.open()
    try:
        yield bot
    finally:
        await bot.close()
