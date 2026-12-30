"""Mikan account, catalog, subscription and poster routes (design §4.2, v3).

Every route needs the AutoBangumi login. The poster route reads the same
HttpOnly ``token`` cookie the WebUI sends with an ``<img>`` request.
Errors answer ``{status: false, error_code, msg_en, msg_zh, ...}``; a Mikan
login problem is 409, never 401 (a 401 logs the WebUI out of AutoBangumi).
"""
from typing import Optional

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.api.response import error_response
from module.database.engine import get_db_session
from module.mikan.account_client import get_mikan_account
from module.services import mikan_account, mikan_catalog, mikan_poster, subscription
from module.services.mikan_errors import ServiceError
from module.services.shown import Shown

router = APIRouter(prefix="/mikan", tags=["mikan"], dependencies=[Depends(get_current_user)])


class SubscribeBody(BaseModel):
    mikan_bangumi_id: int = Field(gt=0)
    subgroup_id: Optional[int] = Field(default=None, gt=0)
    language: int = Field(default=0, ge=0, le=2)
    trigger_refresh: bool = True
    subgroup_name: Optional[str] = Field(default=None, max_length=200)


class UnsubscribeBody(BaseModel):
    mikan_bangumi_id: int = Field(gt=0)
    subgroup_id: Optional[int] = Field(default=None, gt=0)
    keep_bangumi: bool = True
    # The subgroup's ``ab_shown`` from the show's detail.
    shown: Optional[Shown] = None


async def _call(coro):
    try:
        return await coro
    except ServiceError as error:
        return error_response(error)


@router.get("/account/status")
async def account_status(session: AsyncSession = Depends(get_db_session)):
    return await mikan_account.account_status(session, get_mikan_account())


@router.post("/account/login")
async def account_login(request: Request, session: AsyncSession = Depends(get_db_session)):
    # Read the body by hand: FastAPI's 422 for a model echoes the input,
    # which would put the password in the response.
    try:
        body = await request.json()
    except ValueError:
        body = None
    return await _call(mikan_account.login(session, get_mikan_account(), body))


@router.post("/account/test")
async def account_test(session: AsyncSession = Depends(get_db_session)):
    return await _call(mikan_account.test(session, get_mikan_account()))


@router.post("/account/logout")
async def account_logout(session: AsyncSession = Depends(get_db_session)):
    return await mikan_account.logout(session, get_mikan_account())


@router.post("/account/bind-rss")
async def account_bind_rss(session: AsyncSession = Depends(get_db_session)):
    return await _call(mikan_account.bind_rss(session, get_mikan_account()))


@router.post("/open-commands/{command_id}/stop")
async def stop_following(command_id: int, session: AsyncSession = Depends(get_db_session)):
    """Take a subscribe or unsubscribe that no longer finishes by itself off
    the list of open ones. Answers the account's status."""
    return await _call(mikan_account.stop_following(session, get_mikan_account(), command_id))


@router.get("/catalog")
async def catalog(
    year: Optional[int] = Query(default=None),
    season: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    return await _call(mikan_catalog.catalog(session, get_mikan_account(), year, season))


@router.get("/search")
async def search(q: str = Query(default=""), session: AsyncSession = Depends(get_db_session)):
    return await _call(mikan_catalog.search(session, get_mikan_account(), q))


@router.get("/bangumi/{mikan_bangumi_id}")
async def bangumi_detail(
    mikan_bangumi_id: int,
    full_episodes: bool = Query(default=True),
    session: AsyncSession = Depends(get_db_session),
):
    return await _call(mikan_catalog.detail(session, get_mikan_account(), mikan_bangumi_id, full_episodes))


@router.get("/bangumi/{mikan_bangumi_id}/episodes")
async def bangumi_episodes(
    mikan_bangumi_id: int,
    subgroup_id: int = Query(gt=0),
    take: int = Query(default=mikan_catalog.FULL_EPISODES_TAKE, ge=1, le=500),
):
    return await _call(mikan_catalog.episodes(get_mikan_account(), mikan_bangumi_id, subgroup_id, take))


@router.post("/subscribe")
async def subscribe(body: SubscribeBody, session: AsyncSession = Depends(get_db_session)):
    return await _call(subscription.mikan_subscribe(
        session, get_mikan_account(),
        mikan_bangumi_id=body.mikan_bangumi_id, subgroup_id=body.subgroup_id,
        language=body.language, trigger_refresh=body.trigger_refresh,
        subgroup_name=body.subgroup_name,
    ))


@router.post("/unsubscribe")
async def unsubscribe(
    body: UnsubscribeBody = Body(...), session: AsyncSession = Depends(get_db_session)
):
    return await _call(subscription.mikan_unsubscribe(
        session, get_mikan_account(),
        mikan_bangumi_id=body.mikan_bangumi_id, subgroup_id=body.subgroup_id,
        keep_bangumi=body.keep_bangumi,
        shown=body.shown,
    ))


@router.get("/poster")
async def poster(path: str = Query(default="")):
    try:
        target, media_type = await mikan_poster.poster_file(get_mikan_account(), path)
    except ServiceError as error:
        return error_response(error)
    return FileResponse(
        target, media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )
