"""Fixtures and mocks for service tests."""

import asyncio
from contextlib import ExitStack

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Mock pydantic.fields.Undefined for FastAPI compatibility
try:
    from pydantic import fields
    if not hasattr(fields, "Undefined"):
        fields.Undefined = None
except ImportError:
    pass

from module.concurrency import rename_lock as rename_lock_module  # noqa: E402
from module.conf import settings  # noqa: E402
from module.domain.models.base import Base  # noqa: E402
from module.scheduler.jobs import rename as rename_module  # noqa: E402
from module.services import bangumi_rules, renamer  # noqa: E402
from module.services import downloader as downloader_package  # noqa: E402
from tests.fake_qbittorrent import FakeClient  # noqa: E402
from tests.show_rig import LIBRARY, ShowRig, Unsteady, adapter, installed  # noqa: E402


@pytest_asyncio.fixture
async def rig(tmp_path, monkeypatch):
    """A library with qBittorrent 5.1.4 that deletes a file it replaces."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    client = FakeClient("5.1.4")
    downloader = Unsteady(adapter(client))
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "advance")
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
    monkeypatch.setattr(rename_lock_module, "_rename_lock", asyncio.Lock())
    monkeypatch.setattr(rename_module, "_legacy_names_converged", True)
    monkeypatch.setattr(bangumi_rules, "create_downloader", lambda _settings: downloader)
    monkeypatch.setattr(downloader_package, "create_downloader", lambda _settings: downloader)
    monkeypatch.setattr(renamer, "MOVE_WAIT", 0.0)
    with ExitStack() as stack:
        installed(stack, maker, downloader)
        yield ShowRig(maker, client, downloader)
    await engine.dispose()
