"""Both 令和的斑小姐 releases end to end on the real schema with FakeDrive:
the torrent's root folder ``[TV版&无修版] …`` names both editions, so each
video's own ``【TV Ver.】`` tag decides; a partial download or videos whose
names tell nothing apart still wait for the owner."""

from __future__ import annotations

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import LedgerOp
from module.domain.models.series import Series
from tests.inbox_helpers import LIBRARY
from tests.test_ledger import test_u4_offline_rehearsal as rehearsal

TITLE = "令和的斑小姐"
SEASON = f"{LIBRARY}/{TITLE}/Season 1"
rh, run = rehearsal.rh, rehearsal.run
EPISODES = [(11, 752_730_106, 1_446_775_045), (12, 752_786_470, 1_448_703_267)]


def release(ep: int) -> str:
    return f"[TV版&无修版] {TITLE} - EP{ep} [简／繁] (1080p H.264 AAC SRTx2)"


async def reiwa_torrent(rh, ep: int, manifest: dict[str, int]):
    torrent = await rh.torrent(release(ep), manifest)
    series = await rh.session.get(Series, rh.series)
    series.canonical_title = series.normalized_title = TITLE
    series.root_path = f"{LIBRARY.strip('/')}/{TITLE}"
    await rh.session.commit()
    return torrent


def editions(ep: int, tv_size: int, uncut_size: int) -> dict[str, int]:
    return {f"【7月】{TITLE} {ep}【TV Ver.】.mp4": tv_size,
            f"【7月】{TITLE} {ep}【在令和时代这样没问题吗！？Ver.】.mp4": uncut_size}


@pytest.mark.parametrize("ep,tv_size,uncut_size", EPISODES)
async def test_a_complete_download_places_the_uncut_officially_and_shelves_the_tv_cut(rh, ep, tv_size, uncut_size):
    manifest = editions(ep, tv_size, uncut_size)
    torrent = await reiwa_torrent(rh, ep, manifest)
    files = {name: (size, "video/mp4") for name, size in manifest.items()}
    attempt = await run(rh, torrent, files, root_name=release(ep))
    assert (attempt.state, attempt.problem) == (AttemptState.COMPLETE, None)
    (slot,) = await rh.rows(EpisodeSlot)
    assert (slot.episode_key, slot.official_name) == (f"E{ep}", f"{TITLE} S01E{ep}")
    (official,) = [n for n in rh.drive.nodes.values() if rh.drive.path_of(n.file_id) == f"{SEASON}/{TITLE} S01E{ep}.mp4"]
    assert official.size == uncut_size
    assert rh.names(f"{SEASON}/.versions") == [f"{TITLE} S01E{ep} - TV Ver.mp4"]


@pytest.mark.parametrize("ep,tv_size,uncut_size", EPISODES)
async def test_only_the_tv_file_of_a_two_video_manifest_is_never_finished(rh, ep, tv_size, uncut_size):
    torrent = await reiwa_torrent(rh, ep, editions(ep, tv_size, uncut_size))
    attempt = await run(rh, torrent, {release(ep): (tv_size, "video/mp4")})
    assert (attempt.state, attempt.problem) == (AttemptState.INVENTORYING, AttemptProblem.UNMATCHED_FILES)
    assert not await rh.rows(EpisodeSlot)
    assert rh.drive.path_of(attempt.root_file_id).startswith(f"{LIBRARY}-inbox/a/")


async def test_videos_whose_names_tell_no_edition_in_a_folder_naming_both_wait_for_the_owner(rh):
    manifest = {f"{TITLE} 11 [A].mp4": 752_730_106, f"{TITLE} 11 [B].mp4": 1_446_775_045}
    torrent = await reiwa_torrent(rh, 11, manifest)
    files = {name: (size, "video/mp4") for name, size in manifest.items()}
    attempt = await run(rh, torrent, files, root_name=release(11))
    assert (attempt.state, attempt.problem) == (AttemptState.COMPLETE, AttemptProblem.AMBIGUOUS_EPISODE)
    assert not await rh.rows(EpisodeSlot)
    assert rh.names(SEASON) == []


async def test_a_video_named_both_tv_and_uncut_beside_a_tv_cut_waits_for_the_owner(rh):
    manifest = {f"{TITLE} 11【TV Ver.】.mp4": 752_730_106, f"{TITLE} 11【TV Ver.】[无修].mp4": 1_446_775_045}
    torrent = await reiwa_torrent(rh, 11, manifest)
    files = {name: (size, "video/mp4") for name, size in manifest.items()}
    attempt = await run(rh, torrent, files, root_name=release(11))
    assert (attempt.state, attempt.problem) == (AttemptState.COMPLETE, AttemptProblem.AMBIGUOUS_EPISODE)
    assert not await rh.rows(EpisodeSlot) and not await rh.rows(LedgerOp)
    assert rh.names(SEASON) == []
    assert all(rh.drive.path_of(n.file_id).startswith(f"{LIBRARY}-inbox/")
               for n in rh.drive.nodes.values() if not n.is_folder)
