import asyncio
import atexit
import json
import os
import shutil
import socket
import tempfile
from pathlib import Path
from typing import AsyncGenerator

import pytest
import pytest_asyncio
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

# A request or a scheduled job that writes rules, feeds, torrents, pending
# items or the merge history outside mutation() fails the test.
os.environ.setdefault("AB_STRICT_MUTATIONS", "1")
install_mutation_guard()

REAL_MIKAN_HOSTS = ("mikanani.me", "mikanime.tv")
_real_mikan_lookups: list[str] = []
_getaddrinfo = socket.getaddrinfo


def _refuse_real_mikan(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else str(host or "")
    if name.rstrip(".").lower().endswith(REAL_MIKAN_HOSTS):
        _real_mikan_lookups.append(name)
        raise OSError(f"tests never reach the real Mikan ({name}); use tests/fake_mikan.py")
    return _getaddrinfo(host, *args, **kwargs)


socket.getaddrinfo = _refuse_real_mikan


@pytest.fixture(autouse=True)
def _no_real_mikan():
    _real_mikan_lookups.clear()
    yield
    if _real_mikan_lookups:
        pytest.fail(
            f"The test looked up the real Mikan ({', '.join(_real_mikan_lookups)}). "
            "Tests never log in to or send anything to the real Mikan: use "
            "tests/fake_mikan.py, or patch the client as tests/test_e2e/conftest.py does."
        )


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
