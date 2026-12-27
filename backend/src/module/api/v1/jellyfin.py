"""Authenticated controls for one Jellyfin TV library."""

from contextlib import asynccontextmanager
from time import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from module.api.middleware.auth import get_current_user
from module.conf.jellyfin import Options, Settings, load
from module.services import jellyfin
from module.services.jellyfin_client import JellyfinClient

router = APIRouter(
    prefix="/jellyfin", tags=["jellyfin"], dependencies=[Depends(get_current_user)]
)


class Connection(BaseModel):
    url: str
    api_key: str = Field(default="", repr=False)


class Update(Options, Connection):
    pass


def _connect(data: Connection | Update, saved: Settings) -> tuple[str, str]:
    url = data.url.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme in ("http", "https")
            and parts.hostname
            and parts.username is None
            and not parts.query
            and not parts.fragment
            and "\\" not in url
            and parts.port != 0
        )
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(400, "Invalid Jellyfin URL")
    key = data.api_key.strip() or (saved.api_key if url == saved.url else "")
    if (
        not key
        or not key.isascii()
        or not key.isprintable()
        or '"' in key
        or "\\" in key
    ):
        raise HTTPException(400, "Enter a Jellyfin API key for this server")
    return url, key


@asynccontextmanager
async def _exclusive():
    if jellyfin.writer.locked():
        raise HTTPException(409, "Jellyfin scan or update in progress")
    async with jellyfin.writer:
        try:
            yield
        except jellyfin.REMOTE_ERRORS:
            raise HTTPException(
                502, "Jellyfin request failed. Check the URL and API key."
            ) from None


@router.get("/settings")
async def settings():
    return load().public()


@router.post("/test")
async def test_connection(data: Connection):
    url, key = _connect(data, load())
    try:
        async with JellyfinClient(url, key) as client:
            return {"libraries": await client.libraries()}
    except jellyfin.REMOTE_ERRORS:
        raise HTTPException(
            502, "Cannot list libraries. Check the Jellyfin URL and API key."
        ) from None


@router.put("/settings")
async def save(data: Update):
    async with _exclusive():
        saved = load()
        if not data.enabled and not data.url.strip():
            cfg = Settings()
        else:
            url, key = _connect(data, saved)
            cfg = Settings(
                **data.model_dump(exclude={"url", "api_key"}), url=url, api_key=key
            )
            if cfg.enabled:
                async with JellyfinClient(url, key) as client:
                    if cfg.library_id not in {
                        lib["id"] for lib in await client.libraries()
                    }:
                        raise HTTPException(400, "Select a Jellyfin TV library")
            same = (
                saved.enabled
                and saved.url == url
                and saved.library_id == cfg.library_id
            )
            cfg.downloads_since = (
                saved.downloads_since if same and saved.after_download else time()
            )
            if same and cfg.after_download and saved.after_download:
                cfg.retry_at, cfg.attempts = saved.retry_at, saved.attempts
            if same and saved.periodic and saved.interval_hours == cfg.interval_hours:
                cfg.next_scan = saved.next_scan
        cfg.save()
        return cfg.public()


@router.post("/scan")
async def scan():
    async with _exclusive():
        cfg = load()
        if not cfg.enabled:
            raise HTTPException(409, "Enable Jellyfin integration before scanning")
        return await jellyfin.scan(cfg)


@router.get("/history")
async def history():
    return await jellyfin.history(load())


@router.post("/history/{change_id}/undo")
async def undo(change_id: int):
    async with _exclusive():
        if not await jellyfin.undo(load(), change_id):
            raise HTTPException(
                409, "This title was changed, locked or already restored"
            )
        return {"ok": True}
