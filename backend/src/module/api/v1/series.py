"""/api/v1/series/* endpoints."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.concurrency.mutation import lane_if, serialized
from module.concurrency.rename_lock import rename_lock_guard
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.text.normalize import normalize_title
from module.repositories.bangumi import BangumiRepository
from module.repositories.series import SeriesRepository
from module.services.downloader.factory import create_downloader
from module.services.identity_resolver import _derive_root_path
from module.services.renamer import RenamerService

router = APIRouter(prefix="/series", tags=["series"])


class SeriesOut(BaseModel):
    id: int
    canonical_title: str
    normalized_title: str
    season: int
    cour_part: Optional[str] = None
    year: Optional[int] = None
    root_path: str
    poster_url: Optional[str] = None
    default_filter: Optional[str] = None
    default_offset: Optional[int] = None
    pending_review: bool

    model_config = ConfigDict(from_attributes=True)


class SeriesListOut(BaseModel):
    items: list[SeriesOut]
    total: int


class SeriesPatch(BaseModel):
    canonical_title: Optional[str] = None

    @field_validator("canonical_title")
    @classmethod
    def _title_is_not_blank(cls, title: Optional[str]) -> Optional[str]:
        if title is not None and not title.strip():
            raise ValueError("title must not be blank")
        return title
    default_filter: Optional[str] = None
    default_offset: Optional[int] = None
    poster_url: Optional[str] = None


@router.get("/", response_model=SeriesListOut, dependencies=[Depends(get_current_user)])
async def list_series(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_db_session),
):
    repo = SeriesRepository(session)
    items, total = await repo.list_paginated(limit=limit, offset=offset)
    return SeriesListOut(
        items=[SeriesOut.model_validate(s) for s in items],
        total=total,
    )


@router.get("/{series_id}", response_model=SeriesOut, dependencies=[Depends(get_current_user)])
async def get_series(
    series_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    repo = SeriesRepository(session)
    s = await repo.get_by_id(series_id)
    if s is None:
        raise HTTPException(status_code=404, detail="series not found")
    return SeriesOut.model_validate(s)


@router.patch("/{series_id}", response_model=SeriesOut, dependencies=[Depends(get_current_user)])
async def patch_series(
    series_id: int,
    body: SeriesPatch,
    session: AsyncSession = Depends(get_db_session),
):
    updates = body.model_dump(exclude_unset=True)
    if updates.get("default_filter") == "":
        updates["default_filter"] = None
    # A title change moves files: it runs in the downloader lane, so look
    # first whether this patch changes the title (an edit of anything else
    # never waits for the downloader).
    before = await SeriesRepository(session).get_by_id(series_id)
    moves = before is not None and updates.get("canonical_title", before.canonical_title) != before.canonical_title
    # One change (``mutation()``): the title check, the write and the
    # re-rename of every bangumi saved under the root see the same rows.
    async with lane_if(moves), serialized(session):
        s = await SeriesRepository(session).get_by_id(series_id)
        if s is None:
            raise HTTPException(status_code=404, detail="series not found")
        if updates.get("canonical_title", s.canonical_title) == s.canonical_title:
            _apply_patch(s, updates)
            await session.commit()
            await _reload(session, s)
            return SeriesOut.model_validate(s)

        if not moves:
            return _busy(
                "The series changed meanwhile. Please try Save again.",
                "该番剧系列已被修改，请重新保存。",
            )
        # The title names both the root folder and every episode file, so a
        # title change re-renames the series' files into the new root now.
        async with rename_lock_guard() as lock:
            if lock is None:
                return _busy(
                    "Rename is already in progress. Please try Save again shortly.",
                    "当前正在执行重命名，请稍后再试。",
                )
            renamed = await _bangumi_in_root(session, s.id)
            _apply_patch(s, updates)
            await session.commit()
            await _reload(session, s)
            downloader = create_downloader(settings)
            renamer = RenamerService(
                session, rename_method=settings.bangumi_manage.rename_method
            )
            for bangumi_id in sorted(renamed):
                await renamer.rename_bangumi(downloader, bangumi_id, retrigger=True)
                await session.commit()
            return SeriesOut.model_validate(s)


def _busy(msg_en: str, msg_zh: str) -> JSONResponse:
    return JSONResponse(status_code=409, content={"msg_en": msg_en, "msg_zh": msg_zh})


async def _bangumi_in_root(session: AsyncSession, series_id: int) -> set[int]:
    """Ids of the series' bangumi saved under its root folder, read fresh."""
    rows = await BangumiRepository(session).list_by_series(series_id, fresh=True)
    return {b.id for b in rows if not b.path_override}


async def _reload(session: AsyncSession, s) -> None:
    """Read ``s`` again after its commit. Another request can delete the
    series in between."""
    try:
        await session.refresh(s)
    except InvalidRequestError:
        raise HTTPException(status_code=404, detail="series not found") from None


def _apply_patch(s, updates: dict) -> None:
    for field, value in updates.items():
        setattr(s, field, value)
    if "canonical_title" in updates:
        # normalized_title is the fallback identity key and root_path is
        # derived from the title; neither is edited independently.
        s.normalized_title, _cour = normalize_title(updates["canonical_title"])
        s.root_path = _derive_root_path(updates["canonical_title"])
