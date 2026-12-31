from collections.abc import Collection
from typing import NamedTuple, Optional

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload

from module.domain.models.bangumi import Bangumi, ReadOwed
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.repositories.batching import in_chunks
from module.repositories.exceptions import ConcurrentModificationError

# Load the series in the same SELECT as the bangumi. A second query could run
# after another request deleted the series, leaving ``series`` None.
_WITH_SERIES = joinedload(Bangumi.series, innerjoin=True)


class MikanRuleRow(NamedTuple):
    """One rule of a Mikan bangumi and the feed it hangs off."""

    bangumi_id: int
    mikan_bangumi_id: int
    mikan_subgroup_id: Optional[int]
    group_name: str
    deleted: bool
    pending_review: bool
    rss_id: Optional[int]
    rss_url: Optional[str]
    rss_aggregate: Optional[bool]
    rss_enabled: Optional[bool]
    unsubscribed: bool


class BangumiPatch(BaseModel):
    """Bangumi columns to write. Only the fields passed in are written."""

    model_config = ConfigDict(extra="forbid")

    rss_id: Optional[int] = None
    group_name: Optional[str] = None
    dpi: Optional[str] = None
    source: Optional[str] = None
    subtitle: Optional[str] = None
    eps_collect: Optional[bool] = None
    read_owed: Optional[ReadOwed] = None
    offset: Optional[int] = None
    filter: Optional[str] = None
    rss_link: Optional[str] = None
    added: Optional[bool] = None
    rule_name: Optional[str] = None
    deleted: Optional[bool] = None
    active: Optional[bool] = None
    path_override: Optional[str] = None


class SeriesPatch(BaseModel):
    """Columns of the bangumi's Series to write. Only the fields passed in
    are written."""

    model_config = ConfigDict(extra="forbid")

    canonical_title: Optional[str] = None
    normalized_title: Optional[str] = None
    cour_part: Optional[str] = None
    season: Optional[int] = None
    year: Optional[int] = None
    poster_url: Optional[str] = None
    root_path: Optional[str] = None


def _apply(
    bangumi: Bangumi,
    patch: Optional[BangumiPatch],
    series: Optional[SeriesPatch],
) -> None:
    """Write ``patch`` to ``bangumi`` and ``series`` to ``bangumi.series``,
    which the caller loaded."""
    if patch is not None:
        for key, value in patch.model_dump(exclude_unset=True).items():
            setattr(bangumi, key, value)
    if series is not None:
        for key, value in series.model_dump(exclude_unset=True).items():
            setattr(bangumi.series, key, value)


def _merged_loser_ids():
    return select(BangumiMergeHistory.loser_bangumi_id).where(
        BangumiMergeHistory.undone_at.is_(None),
        BangumiMergeHistory.loser_bangumi_id.is_not(None),
    )


def buried():
    """A rule the user unsubscribed without keeping it (``bury``): disabled,
    inactive and not a merged loser. It is a tombstone the refresh respects
    and the WebUI never lists."""
    return and_(
        Bangumi.deleted == True,  # noqa: E712
        Bangumi.active == False,  # noqa: E712
        Bangumi.id.not_in(_merged_loser_ids()),
    )


class BangumiRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, id: int, fresh: bool = False) -> Optional[Bangumi]:
        """``fresh`` reads the row again even when the session already
        holds it, as a caller that waited for the bangumi's lock must."""
        stmt = (
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(Bangumi.id == id)
            .execution_options(populate_existing=fresh)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_all(self, include_deleted: bool = False) -> list[Bangumi]:
        stmt = select(Bangumi).options(_WITH_SERIES)
        if not include_deleted:
            stmt = stmt.where(Bangumi.deleted == False)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create(self, data: dict) -> Bangumi:
        if "group_name" in data and not data["group_name"]:
            data["group_name"] = "Unknown"
        if data.get("series_id") is not None:
            series = await self.session.get(Series, data["series_id"])
            if series is not None:
                _inherit_series_defaults(data, series)
        bangumi = Bangumi(**data)
        self.session.add(bangumi)
        await self.session.flush()
        await self.session.refresh(bangumi)
        return bangumi

    async def update(
        self,
        id: int,
        expected_version: int,
        patch: Optional[BangumiPatch] = None,
        series: Optional[SeriesPatch] = None,
    ) -> Bangumi:
        bangumi = await self.get_by_id(id)
        if not bangumi:
            raise ValueError(f"Bangumi with id {id} not found")

        if bangumi.version != expected_version:
            raise ConcurrentModificationError("Bangumi", id, expected_version)

        _apply(bangumi, patch, series)

        await self.session.flush()
        await self.session.refresh(bangumi)
        return bangumi

    async def soft_delete(self, id: int) -> None:
        bangumi = await self.get_by_id(id)
        if not bangumi:
            raise ValueError(f"Bangumi with id {id} not found")
        
        bangumi.deleted = True
        await self.session.flush()

    async def get_by_ids(self, ids: Collection[int]) -> dict[int, Bangumi]:
        """``get_by_id`` for many ids in one query; a missing id is absent."""
        found: dict[int, Bangumi] = {}
        for chunk in in_chunks(ids):
            result = await self.session.execute(
                select(Bangumi).options(_WITH_SERIES).where(Bangumi.id.in_(chunk))
            )
            found.update((row.id, row) for row in result.scalars())
        return found

    async def get_listed(self) -> list[Bangumi]:
        """The bangumi the WebUI lists: every saved row but those pending
        review, the losers of a merge that is not undone and buried rules.
        Disabled rows (``deleted``) stay, so their cards grey out and
        ``Enable Rule`` can reach them."""
        stmt = (
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(
                Bangumi.pending_review == False,  # noqa: E712
                Bangumi.id.not_in(_merged_loser_ids()),
                ~buried(),
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def is_merged_loser(self, id: int) -> bool:
        """True while ``id`` is the loser of a merge that is not undone."""
        result = await self.session.execute(
            select(_merged_loser_ids().where(BangumiMergeHistory.loser_bangumi_id == id).exists())
        )
        return bool(result.scalar())

    async def get_pending_review(self, rss_id: Optional[int] = None) -> list[Bangumi]:
        stmt = (
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(
                and_(
                    Bangumi.deleted == False,
                    Bangumi.pending_review == True,
                )
            )
        )
        if rss_id is not None:
            stmt = stmt.where(Bangumi.rss_id == rss_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_by_rss(self, rss_id: int) -> list[Bangumi]:
        stmt = (
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(Bangumi.rss_id == rss_id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def enable(self, id: int) -> None:
        bangumi = await self.get_by_id(id)
        if not bangumi:
            raise ValueError(f"Bangumi with id {id} not found")
        
        bangumi.pending_review = False
        await self.session.flush()

    async def disable(self, id: int) -> None:
        bangumi = await self.get_by_id(id)
        if not bangumi:
            raise ValueError(f"Bangumi with id {id} not found")
        
        bangumi.pending_review = True
        await self.session.flush()

    async def reset_all(self) -> None:
        stmt = (
            update(Bangumi)
            .where(
                Bangumi.deleted == False,
                or_(Bangumi.added == True, Bangumi.eps_collect == True),
            )
            .values(added=False, eps_collect=False, version=Bangumi.version + 1)
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def find_by_any_rss_link(self, rss_links: list[str]) -> Optional[Bangumi]:
        for rss_link in rss_links:
            if not rss_link:
                continue
            stmt = (
                select(Bangumi)
                .options(_WITH_SERIES)
                .where(and_(func.instr(Bangumi.rss_link, rss_link) > 0, Bangumi.deleted == False))
                .order_by(Bangumi.id)
                .limit(1)
            )
            result = await self.session.execute(stmt)
            found = result.scalars().first()
            if found:
                return found
        return None

    async def match_poster(self, bangumi_name: str) -> str:
        """Return poster URL for the first bangumi whose series canonical_title
        appears within bangumi_name.  Queries via the series join.
        """
        from module.domain.models.series import Series as SeriesModel
        stmt = (
            select(Bangumi)
            .join(SeriesModel, Bangumi.series_id == SeriesModel.id)
            .options(contains_eager(Bangumi.series))
            .where(func.instr(bangumi_name, SeriesModel.canonical_title) > 0)
        )
        result = await self.session.execute(stmt)
        data = result.scalar_one_or_none()
        if data is None:
            return ""
        return data.series.poster_url if data.series is not None else ""

    async def match_torrent(self, torrent_name: str) -> Optional[Bangumi]:
        """Return the first active bangumi whose series canonical_title
        appears within torrent_name.  title_raw was dropped in 0008; we fall
        back to matching on the series canonical title as the closest proxy.

        Ties (multiple rules whose canonical_title appears in the name) are
        broken by descending title length (most specific first) then ascending
        bangumi id, so the result is deterministic across requests.
        """
        from module.domain.models.series import Series as SeriesModel
        stmt = (
            select(Bangumi)
            .join(SeriesModel, Bangumi.series_id == SeriesModel.id)
            .options(contains_eager(Bangumi.series))
            .where(
                and_(
                    func.instr(torrent_name, SeriesModel.canonical_title) > 0,
                    Bangumi.deleted == False,
                    Bangumi.pending_review == False,
                )
            )
            .order_by(func.length(SeriesModel.canonical_title).desc(), Bangumi.id)
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def count_pending_by_rss_id(self, rss_id: int) -> int:
        stmt = select(func.count()).select_from(Bangumi).where(
            and_(Bangumi.rss_id == rss_id, Bangumi.pending_review == True)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def pending_counts_by_rss(self) -> dict[int, tuple[int, bool]]:
        """{rss_id: (count_pending_by_rss_id, get_by_rss is not empty)} for
        every feed that has a bangumi row, in one query."""
        stmt = (
            select(
                Bangumi.rss_id,
                func.sum(case((Bangumi.pending_review == True, 1), else_=0)),  # noqa: E712
                func.count(Series.id),
            )
            .outerjoin(Series, Series.id == Bangumi.series_id)
            .where(Bangumi.rss_id.is_not(None))
            .group_by(Bangumi.rss_id)
        )
        result = await self.session.execute(stmt)
        return {
            rss_id: (int(pending or 0), linked > 0)
            for rss_id, pending, linked in result.all()
        }

    async def count_active_by_rss_id(self, rss_id: int) -> int:
        stmt = select(func.count()).select_from(Bangumi).where(
            and_(Bangumi.rss_id == rss_id, Bangumi.pending_review == False)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def activate_pending(self, bangumi_id: int, filter_value: Optional[str] = None) -> tuple[bool, str]:
        bangumi = await self.get_by_id(bangumi_id)
        if not bangumi:
            return False, "Bangumi not found"
        if not bangumi.pending_review:
            return False, "Bangumi is not pending review"
        bangumi.pending_review = False
        bangumi.global_filter_matches = None
        bangumi.read_owed = ReadOwed.ACTIVATED
        if filter_value is not None:
            bangumi.filter = filter_value
        await self.session.flush()
        return True, "Bangumi activated successfully"

    async def owing_a_read(self, asked: Optional[int] = None) -> list[tuple[int, Optional[int]]]:
        """The cards that are on and whose own feed is still to be read for
        the first time (``read_owed``), each with its feed's ID. When the
        owner disabled that own feed the card waits until it is on again,
        unless it is the one they ``asked`` to refresh. A disabled aggregate
        feed only brings no new cards: those it brought have feeds of their
        own."""
        rows = await self.session.execute(
            select(Bangumi.id, Bangumi.rss_id)
            .outerjoin(RSSItem, RSSItem.id == Bangumi.rss_id)
            .where(
                Bangumi.read_owed.is_not(None), Bangumi.active == True,  # noqa: E712
                Bangumi.deleted == False, Bangumi.pending_review == False,  # noqa: E712
                or_(Bangumi.rss_id.is_(None), RSSItem.aggregate == True,  # noqa: E712
                    RSSItem.enabled == True, RSSItem.id == asked),  # noqa: E712
            ).order_by(Bangumi.id))
        return [(card, feed) for card, feed in rows]

    async def update_pending_review(self, bangumi_id: int, pending: bool, global_filter_matches: Optional[str] = None) -> bool:
        bangumi = await self.get_by_id(bangumi_id)
        if not bangumi:
            return False
        bangumi.pending_review = pending
        if pending and global_filter_matches:
            bangumi.global_filter_matches = global_filter_matches
        elif not pending:
            bangumi.global_filter_matches = None
        await self.session.flush()
        return True

    async def delete_one(self, id: int, gc_series: bool = True) -> bool:
        """Delete a bangumi (and its torrents) by id.

        Args:
            id: bangumi to remove.
            gc_series: when True (default — the user-initiated delete path),
                also drop the linked Series row if no remaining bangumi
                references it (mirrors RSS cascade GC). Pass False from the
                recreate-on-resubscribe path because the caller will
                immediately re-insert a new bangumi pointing at the SAME
                series — GC'ing the row mid-flight would FK-violate the
                follow-up insert.
        """
        from module.domain.models.torrent import Torrent
        target = await self.session.get(Bangumi, id)
        series_id = target.series_id if target is not None else None

        stmt = delete(Torrent).where(Torrent.bangumi_id == id)
        await self.session.execute(stmt)
        stmt = delete(Bangumi).where(Bangumi.id == id)
        result = await self.session.execute(stmt)
        await self.session.flush()

        if gc_series and result.rowcount > 0 and series_id is not None:
            await self._gc_orphan_series([series_id])

        return result.rowcount > 0

    async def delete_many(self, ids: list[int], gc_series: bool = True) -> int:
        """Delete multiple bangumi rows; see ``delete_one`` for ``gc_series``."""
        if not ids:
            return 0
        from module.domain.models.torrent import Torrent
        affected_series = await self.session.execute(
            select(Bangumi.series_id).where(Bangumi.id.in_(ids))
        )
        series_ids = {sid for sid, in affected_series.all() if sid is not None}

        await self.session.execute(delete(Torrent).where(Torrent.bangumi_id.in_(ids)))
        result = await self.session.execute(delete(Bangumi).where(Bangumi.id.in_(ids)))
        await self.session.flush()

        if gc_series and result.rowcount > 0 and series_ids:
            await self._gc_orphan_series(list(series_ids))

        return result.rowcount

    async def delete_pending_of_rss(self, rss_id: int, ids: list[int]) -> int:
        """Delete the rows of ``ids`` still pending review in feed ``rss_id``
        and skip the rest. The first statement is a write, so SQLite holds its
        write lock before the rows are picked and an activation cannot commit
        in between."""
        if not ids:
            return 0
        from module.domain.models.torrent import Torrent
        still_pending = select(Bangumi.id).where(
            Bangumi.id.in_(ids),
            Bangumi.rss_id == rss_id,
            Bangumi.pending_review == True,  # noqa: E712
            Bangumi.deleted == False,  # noqa: E712
        )
        await self.session.execute(
            delete(Torrent).where(Torrent.bangumi_id.in_(still_pending))
        )
        pending_ids = list((await self.session.execute(still_pending)).scalars())
        return await self.delete_many(pending_ids)

    async def _gc_orphan_series(self, series_ids: list[int]) -> int:
        """Delete Series rows that no remaining Bangumi references.

        Series rows are created opportunistically during RSS subscription and
        never receive their own delete endpoint. When the last bangumi
        pointing at a series is removed (whether via the user's "Delete rule"
        action or a manual cleanup script), leaving the series row behind
        means the next subscription with the same Mikan id silently re-binds
        to a stale row whose ``root_path`` may already be obsolete.
        """
        from module.domain.models.series import Series

        if not series_ids:
            return 0

        # Keep the series alive while ANY bangumi row still references it
        # (including soft-deleted ones — un-disable would otherwise break).
        still_referenced = await self.session.execute(
            select(Bangumi.series_id).where(Bangumi.series_id.in_(series_ids))
        )
        keep = {sid for sid, in still_referenced.all() if sid is not None}
        orphans = [sid for sid in series_ids if sid not in keep]

        if not orphans:
            return 0

        result = await self.session.execute(
            delete(Series).where(Series.id.in_(orphans))
        )
        await self.session.flush()
        return result.rowcount

    async def bury(self, id: int) -> None:
        """Keep the rule only as a hidden tombstone (``buried``): its torrent
        rows go, the row stays deleted and inactive so the refresh never
        builds the show again from items its feed still holds."""
        from module.domain.models.torrent import Torrent
        await self.session.execute(delete(Torrent).where(Torrent.bangumi_id == id))
        await self.session.execute(
            update(Bangumi)
            .where(Bangumi.id == id)
            .values(deleted=True, active=False, version=Bangumi.version + 1)
            .execution_options(synchronize_session=False)
        )
        await self.session.flush()

    async def tombstones_of_series(self, series_id: int) -> list[Bangumi]:
        """The series' disabled and buried rules (not merged losers), newest
        first: the rules the refresh skips."""
        result = await self.session.execute(
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(
                Bangumi.series_id == series_id,
                Bangumi.deleted == True,  # noqa: E712
                Bangumi.id.not_in(_merged_loser_ids()),
            )
            .order_by(Bangumi.id.desc())
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def disable_many(self, ids: list[int]) -> int:
        if not ids:
            return 0
        stmt = (
            update(Bangumi)
            .where(Bangumi.id.in_(ids), Bangumi.deleted == False)
            .values(deleted=True, version=Bangumi.version + 1)
        )
        result = await self.session.execute(stmt)
        await self.session.flush()
        return result.rowcount

    async def delete_all(self) -> None:
        from module.domain.models.torrent import Torrent
        await self.session.execute(delete(Torrent))
        await self.session.execute(delete(Bangumi))
        await self.session.flush()

    async def backfill_rss_id(self, rss_id: int, rss_url: str) -> int:
        stmt = select(Bangumi).where(
            and_(Bangumi.rss_id.is_(None), func.instr(Bangumi.rss_link, rss_url) > 0)
        )
        result = await self.session.execute(stmt)
        bangumi_list = list(result.scalars().all())
        for b in bangumi_list:
            b.rss_id = rss_id
        await self.session.flush()
        return len(bangumi_list)

    async def update_simple(
        self,
        id: int,
        patch: Optional[BangumiPatch] = None,
        series: Optional[SeriesPatch] = None,
    ) -> bool:
        bangumi = await self.get_by_id(id)
        if not bangumi:
            return False
        _apply(bangumi, patch, series)
        await self.session.flush()
        return True

    async def update_if_unchanged(
        self, bangumi: Bangumi, patch: BangumiPatch, series: SeriesPatch
    ) -> bool:
        """Write ``patch`` and ``series`` only if no one wrote the rows they
        go to since ``bangumi`` was loaded. A row is checked, written and
        given a new version only when its patch has fields. Returns False and
        writes nothing when a checked version moved."""
        bangumi_values = patch.model_dump(exclude_unset=True)
        series_values = series.model_dump(exclude_unset=True)
        series_unchanged = Series.version == bangumi.series.version
        if bangumi_values:
            conditions = [Bangumi.id == bangumi.id, Bangumi.version == bangumi.version]
            if series_values:
                conditions.append(
                    select(Series.version)
                    .where(Series.id == bangumi.series_id)
                    .scalar_subquery()
                    == bangumi.series.version
                )
            # The bangumi UPDATE checks both versions in one statement and
            # takes SQLite's write lock, so the series UPDATE below cannot miss.
            result = await self.session.execute(
                update(Bangumi)
                .where(*conditions)
                .values(**bangumi_values, version=Bangumi.version + 1)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 0:
                return False
        if series_values:
            result = await self.session.execute(
                update(Series)
                .where(Series.id == bangumi.series_id, series_unchanged)
                .values(**series_values, version=Series.version + 1)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 0:
                if not bangumi_values:
                    return False
                raise ConcurrentModificationError(
                    "Series", bangumi.series_id, bangumi.series.version
                )
        return True

    async def get_by_series_and_subgroup(
        self, series_id: int, mikan_subgroup_id: int
    ) -> Optional[Bangumi]:
        """Identity lookup for Mikan-sourced bangumi (spec §6.2 partial UNIQUE)."""
        stmt = select(Bangumi).options(_WITH_SERIES).where(
            and_(
                Bangumi.series_id == series_id,
                Bangumi.mikan_subgroup_id == mikan_subgroup_id,
                Bangumi.deleted == False,
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def cards_of_identity(
        self,
        series_id: int,
        mikan_subgroup_id: Optional[int],
        rss_id: Optional[int],
        *,
        exclude: int,
    ) -> list[int]:
        """Ids of the cards the WebUI shows (enabled or disabled; not buried,
        not merged losers) of one show identity: (series, subgroup), or
        (series, feed) for a rule with no Mikan subgroup."""
        if mikan_subgroup_id is not None:
            same = Bangumi.mikan_subgroup_id == mikan_subgroup_id
        elif rss_id is not None:
            same = and_(Bangumi.mikan_subgroup_id.is_(None), Bangumi.rss_id == rss_id)
        else:
            return []
        result = await self.session.execute(
            select(Bangumi.id)
            .where(
                Bangumi.series_id == series_id,
                same,
                Bangumi.id != exclude,
                ~buried(),
                Bangumi.id.not_in(_merged_loser_ids()),
            )
            .order_by(Bangumi.id)
        )
        return list(result.scalars().all())

    async def has_disabled_for_series_and_subgroup(
        self, series_id: int, mikan_subgroup_id: int
    ) -> bool:
        """True when a disabled (``deleted``) rule names this Mikan identity.

        A disabled rule is a tombstone: the refresh skips its items instead of
        creating a new rule beside it. A hard-deleted rule leaves no row, so
        the refresh may create it again."""
        stmt = select(
            select(Bangumi.id)
            .where(
                Bangumi.series_id == series_id,
                Bangumi.mikan_subgroup_id == mikan_subgroup_id,
                Bangumi.deleted == True,  # noqa: E712
            )
            .exists()
        )
        return bool((await self.session.execute(stmt)).scalar())

    async def mikan_rules(self, mikan_bangumi_ids: Collection[int]) -> list[MikanRuleRow]:
        """Every rule (but merged losers) of the series with these Mikan
        bangumi ids, with the feed it hangs off, in one query."""
        from module.domain.models.rss import RSSItem

        rows: list[MikanRuleRow] = []
        for chunk in in_chunks(list(mikan_bangumi_ids)):
            result = await self.session.execute(
                select(
                    Bangumi.id,
                    Series.mikan_bangumi_id,
                    Bangumi.mikan_subgroup_id,
                    Bangumi.group_name,
                    Bangumi.deleted,
                    Bangumi.pending_review,
                    Bangumi.rss_id,
                    RSSItem.url,
                    RSSItem.aggregate,
                    RSSItem.enabled,
                    and_(Bangumi.deleted, ~Bangumi.active),
                )
                .join(Series, Bangumi.series_id == Series.id)
                .outerjoin(RSSItem, Bangumi.rss_id == RSSItem.id)
                .where(
                    Series.mikan_bangumi_id.in_(chunk),
                    Bangumi.id.not_in(_merged_loser_ids()),
                )
                .order_by(Bangumi.id)
            )
            rows.extend(MikanRuleRow(*row) for row in result.all())
        return rows

    async def count_by_rss_ids(self, rss_ids: Collection[int]) -> dict[int, int]:
        """{rss_id: how many rules point at it}, in one query."""
        counts: dict[int, int] = {}
        for chunk in in_chunks(list(rss_ids)):
            result = await self.session.execute(
                select(Bangumi.rss_id, func.count(Bangumi.id))
                .where(Bangumi.rss_id.in_(chunk))
                .group_by(Bangumi.rss_id)
            )
            counts.update((rss_id, count) for rss_id, count in result.all())
        return counts

    async def stop_kept_many(self, ids: Collection[int]) -> int:
        """The user unsubscribed and kept the cards: no feed feeds them and
        they are disabled (tombstones the refresh respects, shown as
        disabled), with their torrents and files. A card waiting for review
        leaves the review list for the disabled one, so it stays visible."""
        if not ids:
            return 0
        result = await self.session.execute(
            update(Bangumi)
            .where(Bangumi.id.in_(list(ids)))
            .values(rss_id=None, deleted=True, pending_review=False, version=Bangumi.version + 1)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    async def detach_from_rss(self, ids: Collection[int]) -> int:
        """Set ``rss_id`` to NULL: the rule stays, no feed feeds it."""
        if not ids:
            return 0
        result = await self.session.execute(
            update(Bangumi)
            .where(Bangumi.id.in_(list(ids)))
            .values(rss_id=None, version=Bangumi.version + 1)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    async def get_by_series_and_rss(
        self, series_id: int, rss_id: Optional[int]
    ) -> Optional[Bangumi]:
        """Fallback identity for non-Mikan bangumi: (series_id, rss_id) when
        mikan_subgroup_id IS NULL. rss_id None never matches (no fallback key).
        """
        if rss_id is None:
            return None
        stmt = select(Bangumi).where(
            and_(
                Bangumi.series_id == series_id,
                Bangumi.rss_id == rss_id,
                Bangumi.mikan_subgroup_id.is_(None),
                Bangumi.deleted == False,
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_mikan_bangumi_url(
        self, mikan_bangumi_url: str
    ) -> Optional[Bangumi]:
        """Short-circuit lookup for aggregate-RSS ingestion: once an operator
        resolves a bangumi via the pending queue (binding the canonical Mikan
        bangumi-page URL), future episodes whose Mikan page maps to the same
        URL bind automatically. Returns None when no undeleted row matches.
        """
        if not mikan_bangumi_url:
            return None
        stmt = (
            select(Bangumi)
            .options(_WITH_SERIES)
            .where(
                and_(
                    Bangumi.mikan_bangumi_url == mikan_bangumi_url,
                    Bangumi.deleted == False,
                )
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def clear_path_overrides(self, series_id: int) -> None:
        """A new title, season or year moves the whole show: every card of it
        follows, so none keeps a folder of its own."""
        await self.session.execute(
            update(Bangumi).where(Bangumi.series_id == series_id, Bangumi.path_override.is_not(None))
            .values(path_override=None).execution_options(synchronize_session=False))

    async def list_by_series(
        self, series_id: int, fresh: bool = False, include_deleted: bool = False
    ) -> list[Bangumi]:
        stmt = select(Bangumi).options(_WITH_SERIES).where(
            Bangumi.series_id == series_id
        ).order_by(Bangumi.id).execution_options(populate_existing=fresh)
        if not include_deleted:
            stmt = stmt.where(Bangumi.deleted == False)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


def _inherit_series_defaults(data: dict, series: Series) -> None:
    """Fill filter and offset from the series when the bangumi still has the
    global defaults (spec §5: series defaults, overridable per bangumi)."""
    from module.conf import settings

    global_filter = ",".join(settings.rss_parser.filter)
    if series.default_filter and data.get("filter") in (None, "", global_filter):
        data["filter"] = series.default_filter
    if series.default_offset and not data.get("offset"):
        data["offset"] = series.default_offset
