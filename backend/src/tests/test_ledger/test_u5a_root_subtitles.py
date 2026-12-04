"""U4 review round 3: a cut's video at the torrent's root (the folder every
cut shares) owns no folder. A subtitle in a shared ``Subs/`` follows the
official video, one in ``Subs/TV/`` stays the TV cut's, whichever cut sits
at the root."""

from __future__ import annotations

import pytest

from module.domain.editions import EditionKind
from module.domain.file_classify import AttemptFile, classify_attempt
from module.domain.ledger_states import FileKind, OpState, Placement
from tests.inbox_helpers import ledger_session
from tests.tidy_helpers import SEASON, Tidier

STEM = "[A] Show - 03"

LAYOUTS = [
    pytest.param(f"{STEM} [TV].mkv", f"Uncensored/{STEM} [1080p].mkv", f"Subs/{STEM}.tc.ass",
                 Placement.OFFICIAL, None, id="shared-subs-with-tv-at-root"),
    pytest.param(f"TV/{STEM} [1080p].mkv", f"{STEM} [Uncensored].mkv", f"Subs/TV/{STEM}.tc.ass",
                 Placement.INBOX, EditionKind.TV, id="marked-tv-subs-with-uncensored-at-root"),
    pytest.param(f"TV/{STEM} [TV].mkv", f"{STEM} [Uncensored].mkv", f"Subs/{STEM}.tc.ass",
                 Placement.OFFICIAL, None, id="shared-subs-with-uncensored-at-root"),
    pytest.param(f"{STEM} [TV].mkv", f"Uncensored/{STEM} [1080p].mkv", f"Uncensored/Subs/{STEM}.tc.ass",
                 Placement.OFFICIAL, None, id="subs-in-the-uncensored-folder-with-tv-at-root"),
]


@pytest.fixture
async def td(tmp_path):
    async with ledger_session(tmp_path / "u5a-root.db") as session:
        yield Tidier(session)


@pytest.mark.parametrize(("tv", "uncensored", "subtitle", "placed", "edition"), LAYOUTS)
def test_a_video_at_the_common_root_owns_no_folder(tv, uncensored, subtitle, placed, edition):
    files = [AttemptFile(1, f"{STEM}/{tv}", 800, FileKind.VIDEO),
             AttemptFile(2, f"{STEM}/{uncensored}", 900, FileKind.VIDEO),
             AttemptFile(3, f"{STEM}/{subtitle}", 11, FileKind.SUBTITLE)]
    verdicts = {v.file_ref: v for v in classify_attempt(files, STEM, {3: 1}, season=1).verdicts}
    sub = verdicts[3]
    assert sub.conflict is None
    if "Uncensored/Subs" in subtitle:
        assert sub.video_ref == 2
    elif edition is EditionKind.TV:
        assert (sub.edition, sub.video_ref) == (EditionKind.TV, 1)
    else:
        assert (sub.edition, sub.video_ref) == (None, None)


@pytest.mark.parametrize(("tv", "uncensored", "subtitle", "placed", "edition"), LAYOUTS)
async def test_the_tidy_places_a_shared_subtitle_with_the_official_cut(td, tv, uncensored, subtitle, placed,
                                                                        edition):
    files = {tv: 800, uncensored: 900, subtitle: 11}
    torrent = await td.torrent(STEM, files)
    attempt_id = await td.complete(torrent, files, root_name=STEM)
    await td.tidy_attempt(attempt_id)
    rows = {r.source_rel_path.split("/", 1)[1]: r for r in await td.ledger(attempt_id)}
    (op,) = await td.ops()
    assert op.state is OpState.COMMITTED
    assert td.drive.path_of(rows[uncensored].file_id) == f"{SEASON}/Show S01E03.mkv"
    assert rows[subtitle].placement is placed
    if placed is Placement.OFFICIAL:
        assert td.drive.path_of(rows[subtitle].file_id) == f"{SEASON}/Show S01E03.tc.ass"
    else:
        assert "Show S01E03.tc.ass" not in td.names(SEASON)
