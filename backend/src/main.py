import asyncio
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import RedirectResponse

from module.api import static
from module.api.v1 import (
    auth,
    bangumi,
    check,
    config,
    health,
    jellyfin,
    ledger,
    log,
    merge,
    mikan,
    pending_resolution,
    program,
    rss,
    search,
)
from module.concurrency.mutation import checked_entry
from module.conf import VERSION, settings, setup_logger
from module.database.engine import AsyncSessionLocal
from module.repositories.user import UserRepository
from module.scheduler.engine import AsyncScheduler
from module.security.password import hash_password

setup_logger()
logger = logging.getLogger(__name__)
uvicorn_logging_config = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": logger.handlers,
    "loggers": {
        "uvicorn": {
            "level": logger.level,
        },
        "uvicorn.access": {
            "level": "WARNING",
        },
    },
}

scheduler: AsyncScheduler | None = None


async def _name_folders() -> None:
    """Every download names the folder it is in, before anything changes the
    folder of a card: that is how a torrent in qBittorrent is known as
    AutoBangumi's. Database only: no downloader call, no file is touched."""
    from module.concurrency.mutation import serialized
    from module.repositories.torrent import TorrentRepository
    from module.services.ledger_runtime import ledger_enabled

    if ledger_enabled(settings):
        return
    async with AsyncSessionLocal() as session, serialized(session):
        if named := await TorrentRepository(session).name_folders():
            logger.info("%s downloads name the folder of their card now", named)
        await session.commit()


async def _unpin_shows() -> None:
    """Shows an older program edited get what an edit writes now. Database
    only: no downloader call, no file is touched."""
    from module.services.ledger_runtime import ledger_enabled
    from module.services.show_edit import unpin_shows

    if not ledger_enabled(settings):
        async with AsyncSessionLocal() as session:
            await unpin_shows(session, settings.bangumi_manage.rename_method)


async def _backfill_episode_slots() -> None:
    """Fill the episode slots from renamed torrents on the first start after
    the upgrade. Database only: no downloader call, no file is touched."""
    from module.services.episode_backfill import backfill_on_first_start, describe
    from module.services.version_swap import version_policy

    async with AsyncSessionLocal() as session:
        try:
            report = await backfill_on_first_start(
                session,
                version_policy(settings.bangumi_manage),
                settings.bangumi_manage.rename_method,
            )
        except Exception:
            await session.rollback()
            logger.exception("Episode slot backfill failed; it runs again on the next start")
            return
    if report is None:
        logger.info("Episode slots exist; startup backfill skipped")
    else:
        logger.info(f"Episode slot backfill: {describe(report)}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global scheduler
    logger.info("Starting application...")

    from module.database.migrate import run_migrations

    await run_migrations()
    logger.info("Database migrations applied")

    await _name_folders()
    await _unpin_shows()
    await _backfill_episode_slots()

    async with AsyncSessionLocal() as session:
        user_repo = UserRepository(session)
        existing_users = await user_repo.get_all()
        if not existing_users:
            await user_repo.create(
                {
                    "username": "admin",
                    "password": await asyncio.to_thread(hash_password, "adminadmin"),
                }
            )
            await session.commit()
            logger.info("Default user created (admin/adminadmin)")
        else:
            logger.info("Users exist, skipping default user creation")

    from module.api.v1.program import _add_all_schedules, set_scheduler

    scheduler = AsyncScheduler()
    await scheduler.start()
    set_scheduler(scheduler)
    await _add_all_schedules()
    logger.info(
        f"Scheduled jobs: rename ({settings.program.rename_time}s), "
        f"rss_refresh ({settings.program.rss_time}s), "
        f"enrichment_retry ({settings.program.enrichment_retry_time}s), "
        f"cloud_status ({settings.program.rename_time}s)"
    )

    try:
        yield
    finally:
        await scheduler.stop()
    logger.info("Application shutdown complete")


class CheckedRequests:
    """Mark every HTTP request as work whose writes to rules, feeds,
    torrents and the merge history must run inside ``mutation()``
    (``concurrency/mutation.py``)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with checked_entry(f"{scope['method']} {scope['path']}"):
            await self.app(scope, receive, send)


def create_app() -> FastAPI:
    app = FastAPI(lifespan=lifespan, title="Auto Bangumi", version=VERSION)

    cors_origins_env = os.getenv("CORS_ORIGINS", "")
    cors_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()] if cors_origins_env else []
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    else:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "PUT"],
            allow_headers=["Content-Type"],
        )

    # Compress text bodies of 1 KB or more. Starlette's GZipMiddleware passes
    # text/event-stream (the /search SSE stream) and images through untouched.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(CheckedRequests)

    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(bangumi.router, prefix="/api/v1")
    app.include_router(check.router, prefix="/api/v1")
    app.include_router(config.router, prefix="/api/v1")
    app.include_router(log.router, prefix="/api/v1")
    app.include_router(program.router, prefix="/api/v1")
    app.include_router(rss.router, prefix="/api/v1")
    app.include_router(search.router, prefix="/api/v1")
    app.include_router(merge.router, prefix="/api/v1")
    app.include_router(pending_resolution.router, prefix="/api/v1")
    app.include_router(health.router, prefix="/api/v1")
    app.include_router(mikan.router, prefix="/api/v1")
    app.include_router(ledger.router, prefix="/api/v1")
    app.include_router(jellyfin.router, prefix="/api/v1")

    static.mount_posters(app)

    if VERSION != "DEV_VERSION":
        static.mount_webui(app, "dist")
    else:

        @app.get("/", status_code=302, tags=["html"])
        def index():
            return RedirectResponse("/docs")

    return app


app = create_app()


if __name__ == "__main__":
    if os.getenv("IPV6"):
        host = "::"
    else:
        host = os.getenv("HOST", "0.0.0.0")
    uvicorn.run(
        app,
        host=host,
        port=settings.program.webui_port,
        log_config=uvicorn_logging_config,
    )
