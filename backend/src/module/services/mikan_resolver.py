"""The one place that opens a ``MikanResolver``."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.registry import build_mikan_limiter_from_settings
from module.conf import settings
from module.mikan.client import MikanClient
from module.mikan.resolver import MikanResolver
from module.network.proxy import proxy_url
from module.repositories.mikan_ref import MikanEpisodeRefRepository


@asynccontextmanager
async def open_mikan_resolver(session: AsyncSession) -> AsyncIterator[MikanResolver]:
    """A resolver on the current settings (site, timeout, proxy) and the
    process-wide Mikan rate limiter, which caches episode pages through
    ``session``. Its HTTP client closes with the block."""
    async with MikanClient(
        base_url=settings.mikan.base_url,
        timeout_seconds=settings.mikan.timeout_seconds,
        proxy=proxy_url(settings.proxy),
    ) as client:
        yield MikanResolver(
            client=client,
            limiter=build_mikan_limiter_from_settings(),
            mikan_ref_repo=MikanEpisodeRefRepository(session),
        )
