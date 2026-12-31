import asyncio
import atexit
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# The app opens data/ and config/ relative to the working directory (the
# database, config_dev.json, posters, the Mikan session), and the e2e client
# deletes data/bangumi.db. Run the whole session in a folder it owns so a
# checkout or the dev container keeps its own.
TEST_HOME = Path(tempfile.mkdtemp(prefix="ab-tests-")).resolve()
(TEST_HOME / "config").mkdir()
os.chdir(TEST_HOME)
atexit.register(shutil.rmtree, TEST_HOME, ignore_errors=True)

import module.domain.models.bangumi  # noqa: F401
import module.domain.models.episode_version  # noqa: F401
import module.domain.models.ledger  # noqa: F401
import module.domain.models.merge_history  # noqa: F401
import module.domain.models.mikan_ref  # noqa: F401
import module.domain.models.pending_enrichment  # noqa: F401
import module.domain.models.rss  # noqa: F401
import module.domain.models.series  # noqa: F401
import module.domain.models.torrent  # noqa: F401

# Import every model module so its __tablename__ registers with Base.metadata.
import module.domain.models.user  # noqa: F401
from module.concurrency.mutation import install_mutation_guard
from module.domain.models.base import Base
from tests.no_real_mikan import no_real_mikan, pytest_sessionfinish  # noqa: F401

# A request or a scheduled job that writes rules, feeds, torrents, pending
# items or the merge history outside mutation() fails the test.
os.environ.setdefault("AB_STRICT_MUTATIONS", "1")
install_mutation_guard()


@event.listens_for(Engine, "connect")
def foreign_keys_as_in_the_app(connection, _record):
    """SQLite checks no foreign key unless asked. The app asks
    (``database/engine.py``), so every engine a test makes does too: a write
    production refuses fails here first."""
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture(autouse=True)
def fresh_cloud_status(monkeypatch):
    """Each test starts with no downloader scan of the homepage cards."""
    from module.services import card_status

    monkeypatch.setattr(card_status, "CLOUD_STATUS", card_status.CloudStatus())


@pytest.fixture(autouse=True)
def nothing_sent_to_qbittorrent_yet(monkeypatch):
    """The adapter waits for what another one sent a moment ago, and a test
    has a qBittorrent of its own."""
    from module.services.downloader import qbittorrent

    monkeypatch.setattr(qbittorrent, "_last_rename", float("-inf"))
    monkeypatch.setattr(qbittorrent, "_last_delete", float("-inf"))
    monkeypatch.setattr(qbittorrent, "_known", frozenset())


@pytest.fixture(autouse=True)
def mikan_not_looked_at_yet(monkeypatch):
    """Each test's Mikan commands count from 1 again."""
    from module.services import subscription

    monkeypatch.setattr(subscription, "_looked", {})


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
async def async_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def async_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    async_session_local = AsyncSession(async_engine, expire_on_commit=False)
    yield async_session_local
    await async_session_local.close()


@pytest_asyncio.fixture
async def db_session(tmp_path):
    """Isolated SQLite DB per test. Used by repository and mikan tests."""
    db_file = tmp_path / "test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def test_config():
    config_path = Path(__file__).parent / "fixtures" / "config_test.json"
    with open(config_path) as f:
        return json.load(f)


@pytest.fixture
def search_provider_config():
    config_path = Path(__file__).parent / "fixtures" / "search_provider.json"
    with open(config_path) as f:
        return json.load(f)


@pytest.fixture
def fixtures_dir():
    """Return the path to the test fixtures directory."""
    return Path(__file__).parent / "fixtures"
