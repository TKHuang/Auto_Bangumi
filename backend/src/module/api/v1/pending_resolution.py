"""/api/v1/pending-resolution/* — inspect + manually retry the pending queue."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.database.engine import get_db_session
from module.mikan.parser import parse_canonical_bangumi_url
from module.services.mikan_resolver import open_mikan_resolver
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pending_resolve import (
    Busy,
    Gone,
    PendingChanged,
    QueuedRow,
    Resolved,
    StillPending,
    resolve_pending_row,
    resolve_with_mikan_url,
)
from module.services.pipeline.rss_pipeline import StoreOutcome

router = APIRouter(prefix="/pending-resolution", tags=["pending-resolution"])

_WHY_NOT_DOWNLOADED = {
    StoreOutcome.HELD_FOR_REVIEW: "the bangumi waits for review; it downloads once you activate it",
    StoreOutcome.EXCLUDED_BY_FILTER: "the bangumi's filter excludes this torrent",
    StoreOutcome.RULE_DISABLED: "the bangumi's rule is disabled",
    StoreOutcome.DESELECTED: "you deselected or dropped this torrent before",
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class PendingItem(BaseModel):
    info_hash: str
    raw_name: str
    homepage: Optional[str] = None
    url: str
    rss_id: int
    first_seen_at: Optional[str] = None
    attempt_count: int
    last_error: Optional[str] = None
    last_attempt_at: Optional[str] = None


class PendingList(BaseModel):
    items: list[PendingItem]
    total: int


class RetryResponse(BaseModel):
    info_hash: str
    #: The torrent is stored under its bangumi; ``outcome`` says whether it
    #: downloads, or why it is not stored.
    resolved: bool
    outcome: StoreOutcome | Literal["still_pending", "gone", "busy"]
    mikan_bangumi_id: Optional[int] = None
    mikan_subgroup_id: Optional[int] = None
    error: Optional[str] = None


class ResolveRequest(BaseModel):
    mikan_bangumi_url: str
    title: str
    season: int = 1
    # The queued row the owner looked at (``PendingItem.rss_id`` and
    # ``first_seen_at``); another row under the same hash, or a request
    # without them (a page loaded before they existed), answers 409.
    rss_id: Optional[int] = None
    first_seen_at: Optional[str] = None


class ResolveResponse(BaseModel):
    info_hash: str
    bangumi_id: int
    mikan_bangumi_url: str
    short_circuited: bool
    outcome: StoreOutcome


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/", response_model=PendingList, dependencies=[Depends(get_current_user)])
async def list_pending(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> PendingList:
    svc = PendingEnrichmentService(session)
    all_items = await svc.list_pending()
    total = len(all_items)
    window = all_items[offset : offset + limit]
    return PendingList(
        items=[
            PendingItem(
                info_hash=i.info_hash,
                raw_name=i.raw_name,
                homepage=i.homepage or None,
                url=i.url,
                rss_id=i.rss_id,
                first_seen_at=i.first_seen_at.isoformat() if i.first_seen_at else None,
                attempt_count=i.attempt_count,
                last_error=i.last_error,
                last_attempt_at=(
                    i.last_attempt_at.isoformat() if i.last_attempt_at else None
                ),
            )
            for i in window
        ],
        total=total,
    )


@router.post(
    "/{info_hash}/retry",
    response_model=RetryResponse,
    dependencies=[Depends(get_current_user)],
)
async def retry_pending(
    info_hash: str,
    session: AsyncSession = Depends(get_db_session),
) -> RetryResponse:
    """Resolve one queued torrent now, as the scheduled drain does."""
    row = await PendingEnrichmentService(session).get(info_hash)
    if row is None:
        raise HTTPException(404, f"pending info_hash {info_hash!r} not found")
    async with open_mikan_resolver(session) as resolver:
        result = await resolve_pending_row(session, QueuedRow.of(row), mikan_resolver=resolver)
    match result:
        case Resolved(mikan_bangumi_id, mikan_subgroup_id, outcome):
            return RetryResponse(
                info_hash=info_hash,
                resolved=outcome in (StoreOutcome.STORED, StoreOutcome.HELD_FOR_REVIEW),
                outcome=outcome,
                mikan_bangumi_id=mikan_bangumi_id,
                mikan_subgroup_id=mikan_subgroup_id,
                error=_WHY_NOT_DOWNLOADED.get(outcome),
            )
        case StillPending(error):
            return RetryResponse(
                info_hash=info_hash, resolved=False, outcome="still_pending", error=error
            )
        case Gone():
            return RetryResponse(
                info_hash=info_hash, resolved=False, outcome="gone",
                error="this torrent left the pending list, or another feed queued it again, meanwhile",
            )
        case Busy():
            return RetryResponse(
                info_hash=info_hash, resolved=False, outcome="busy",
                error="its feed is being refreshed or re-created; try again when that is done",
            )


@router.post(
    "/{info_hash}/resolve",
    response_model=ResolveResponse,
    dependencies=[Depends(get_current_user)],
)
async def resolve_pending(
    info_hash: str,
    body: ResolveRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ResolveResponse:
    """Operator-supplied bangumi identity for a torrent the parser gave up on.

    Spec §8.3 human-in-the-loop flow:
    - Operator pastes the canonical Mikan bangumi-page URL
      (``https://mikanani.me/Home/Bangumi/<bid>#<sid>``) and a title override.
    - The show's card (the one bound to the URL, its enabled card, its
      tombstone brought back on, or a new one) takes the torrent, and the
      pending row goes (``resolve_with_mikan_url``). ``outcome`` says what
      became of the torrent, as a retry does.
    """
    if parse_canonical_bangumi_url(body.mikan_bangumi_url) is None:
        raise HTTPException(
            400,
            "mikan_bangumi_url must contain /Home/Bangumi/<id>#<sub>",
        )
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "title is required")

    if body.rss_id is None or body.first_seen_at is None:
        raise HTTPException(
            409,
            "This page is out of date: reload the pending list and resolve the torrent again.",
        )
    result = await resolve_with_mikan_url(
        session, info_hash, body.mikan_bangumi_url, title, body.season,
        expect_rss_id=body.rss_id, expect_first_seen_at=body.first_seen_at,
    )
    if isinstance(result, PendingChanged):
        raise HTTPException(
            409,
            f"pending info_hash {info_hash!r} is now queued from feed {result.rss_id}; "
            "reload the list and check it",
        )
    if result is None:
        raise HTTPException(404, f"pending info_hash {info_hash!r} not found")
    return ResolveResponse(
        info_hash=info_hash,
        bangumi_id=result.bangumi_id,
        mikan_bangumi_url=result.mikan_bangumi_url,
        short_circuited=result.short_circuited,
        outcome=result.outcome,
    )
