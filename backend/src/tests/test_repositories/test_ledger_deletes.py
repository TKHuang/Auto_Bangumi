"""The ledger never blocks what the app deleted before it: a card's delete
(its last rule takes its series and slots), a bury, a feed's cascade.

SQLite foreign keys are on, as in the app. A deleted torrent leaves its
attempts (``torrent_id`` NULL) and lets go of its members' official videos;
a deleted slot leaves its official files ``gone`` with no slot, and the
CHECK that an official video has a slot still holds."""

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.domain.ledger_states import AttemptState, CloudOrigin, FileKind, Placement
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.bangumi import BangumiRepository
from module.repositories.ledger import LedgerRepository
from module.repositories.rss import RSSRepository


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'deletes.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


async def seed(session, *, rules: int = 1) -> dict:
    """A feed, a series with ``rules`` rules, two torrents of the first rule,
    their attempts, and the first episode's official video, official
    subtitle and shelved TV edition in the ledger."""
    feed = RSSItem(name="feed", url="https://mikan/feed", parser="mikan")
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi/Show")
    session.add_all([feed, series])
    await session.flush()
    cards = [Bangumi(series_id=series.id, rss_id=feed.id, group_name=f"G{i}", mikan_subgroup_id=str(i))
             for i in range(rules)]
    session.add_all(cards)
    await session.flush()
    torrents = [Torrent(bangumi_id=cards[0].id, rss_id=feed.id, name=f"[G0] Show - 0{n}", hash=f"{n}" * 40)
                for n in (1, 2)]
    slot = EpisodeSlot(series_id=series.id, season=1, episode_key="E01", official_name="Show S01E01")
    session.add_all([*torrents, slot])
    await session.flush()
    member = SlotMember(slot_id=slot.id, torrent_id=torrents[0].id, file_path="Show S01E01.mkv", title_key="show",
                        group_key="g0", shape="single", first_seen_at=datetime(2026, 12, 3))
    session.add(member)
    await session.flush()
    slot.active_member_id = member.id
    repo = LedgerRepository(session)
    attempts = [await repo.create_attempt(torrent_id=t.id, info_hash=t.hash, account_key="acct") for t in torrents]
    await repo.advance_attempt(attempts[0].id, AttemptState.SUBMITTING, AttemptState.FAILED)
    files = {}
    for name, kind, placement in (("video", FileKind.VIDEO, Placement.OFFICIAL),
                                  ("subtitle", FileKind.SUBTITLE, Placement.OFFICIAL),
                                  ("tv", FileKind.VIDEO, Placement.SHELF)):
        files[name] = (await repo.record_file(account_key="acct", file_id=f"id-{name}", origin=CloudOrigin.ATTEMPT,
                                              kind=kind, placement=placement, attempt_id=attempts[0].id,
                                              source_rel_path=name, slot_id=slot.id)).id
    member.file_ref = files["video"]
    await session.commit()
    return {"feed": feed.id, "series": series.id, "cards": [c.id for c in cards], "slot": slot.id,
            "torrents": [t.id for t in torrents], "attempts": [a.id for a in attempts], "files": files}


async def ledger_files(session) -> dict[str, tuple]:
    rows = await session.execute(select(CloudFile.file_id, CloudFile.placement, CloudFile.slot_id)
                                 .execution_options(populate_existing=True))
    return {file_id: (placement, slot_id) for file_id, placement, slot_id in rows}


async def attempts(session) -> list[tuple]:
    rows = await session.execute(select(DownloadAttempt.id, DownloadAttempt.torrent_id, DownloadAttempt.info_hash)
                                 .order_by(DownloadAttempt.id).execution_options(populate_existing=True))
    return [tuple(r) for r in rows]


async def count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


def released() -> dict[str, tuple]:
    return {"id-video": (Placement.GONE, None), "id-subtitle": (Placement.GONE, None),
            "id-tv": (Placement.SHELF, None)}


@pytest.mark.integration
async def test_deleting_a_series_last_card_keeps_the_ledger_and_releases_its_official_files(session):
    ids = await seed(session)
    assert await BangumiRepository(session).delete_one(ids["cards"][0]) is True
    await session.commit()
    assert (await count(session, Series), await count(session, EpisodeSlot), await count(session, Torrent)) == (0, 0, 0)
    assert await attempts(session) == [(ids["attempts"][0], None, "1" * 40), (ids["attempts"][1], None, "2" * 40)]
    assert await ledger_files(session) == released()
    assert (await session.execute(text("PRAGMA foreign_key_check"))).all() == []


@pytest.mark.integration
async def test_deleting_one_of_two_cards_of_a_series_releases_only_the_deleted_releases_official_video(session):
    """The deleted card held the episode's active member: its official video
    leaves the slot (``ledger_member_release``, Item 27), or the episode would
    hold an official video with no member (prod slot 923). The slot, its
    subtitle and the shelved edition stay."""
    ids = await seed(session, rules=2)
    assert await BangumiRepository(session).delete_one(ids["cards"][0]) is True
    await session.commit()
    assert await count(session, EpisodeSlot) == 1
    assert [a[1] for a in await attempts(session)] == [None, None]
    assert await ledger_files(session) == {"id-video": (Placement.GONE, None),
                                           "id-subtitle": (Placement.OFFICIAL, ids["slot"]),
                                           "id-tv": (Placement.SHELF, ids["slot"])}


@pytest.mark.integration
async def test_burying_a_card_deletes_its_torrents_and_keeps_their_attempts(session):
    ids = await seed(session)
    await BangumiRepository(session).bury(ids["cards"][0])
    await session.commit()
    assert await count(session, Torrent) == 0 and await count(session, EpisodeSlot) == 1
    assert [a[1] for a in await attempts(session)] == [None, None]
    assert (await ledger_files(session))["id-video"] == (Placement.GONE, None)


@pytest.mark.integration
async def test_deleting_a_feed_with_its_cards_keeps_the_ledger(session):
    ids = await seed(session)
    assert await RSSRepository(session).cascade_delete(ids["feed"]) is True
    await session.commit()
    assert (await count(session, Series), await count(session, Bangumi), await count(session, RSSItem)) == (0, 0, 0)
    assert [a[1] for a in await attempts(session)] == [None, None]
    assert await ledger_files(session) == released()


@pytest.mark.integration
async def test_a_released_video_still_cannot_be_official_without_a_slot(session):
    ids = await seed(session)
    await BangumiRepository(session).delete_one(ids["cards"][0])
    await session.commit()
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        await session.execute(text("UPDATE cloud_file SET placement = 'official' WHERE file_id = 'id-video'"))
    await session.rollback()


@pytest.mark.integration
async def test_a_new_attempt_may_start_once_the_torrent_of_an_old_live_one_is_gone(session):
    ids = await seed(session)
    await BangumiRepository(session).bury(ids["cards"][0])
    await session.commit()
    live = await session.scalar(select(func.count()).select_from(DownloadAttempt)
                                .where(DownloadAttempt.state == AttemptState.SUBMITTING))
    assert live == 1
    card = await session.get(Bangumi, ids["cards"][0])
    again = Torrent(bangumi_id=card.id, name="[G0] Show - 02", hash="2" * 40)
    session.add(again)
    await session.flush()
    assert await LedgerRepository(session).create_attempt(torrent_id=again.id, info_hash=again.hash,
                                                          account_key="acct") is not None
