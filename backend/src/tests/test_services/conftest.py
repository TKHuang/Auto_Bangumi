"""Fixtures and mocks for service tests."""

import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

# Mock pydantic.fields.Undefined for FastAPI compatibility
try:
    from pydantic import fields
    if not hasattr(fields, "Undefined"):
        fields.Undefined = None
except ImportError:
    pass

from module.domain.models.base import Base  # noqa: E402
from tests.fake_qbittorrent import FakeClient  # noqa: E402
from tests.show_rig import rig_on  # noqa: E402


@pytest_asyncio.fixture
async def rig(tmp_path, monkeypatch):
    """A library with qBittorrent 5.1.4 that deletes a file it replaces."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with rig_on(engine, FakeClient("5.1.4"), monkeypatch) as found:
        yield found
