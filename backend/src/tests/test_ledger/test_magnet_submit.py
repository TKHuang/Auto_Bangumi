"""Item 26: PikPak gets the magnet of the info-hash, never the ``.torrent`` link.

Given an http(s) ``.torrent`` link, PikPak's ``UPLOAD_TYPE_URL`` sometimes
saved the 24 KB ``<hash>.torrent`` file into the attempt's folder instead of
the torrent's contents (production, torrent 2e9bab53…). Every send of the
inbox (first send, recovery, resend after a duplicate or a finished task the
drive answered) gives the drive ``magnet:?xt=urn:btih:<info_hash>``; the
manifest is still fetched from the row's own link, and a row whose link is
already a magnet is sent as it is."""

import pytest

from module.domain.ledger_states import AttemptState
from module.domain.torrent_manifest import offline_link
from module.services.downloader.pikpak.tasks import task_hash
from tests.inbox_helpers import Inbox, ledger_session
from tests.test_ledger.test_u3_review_round1 import completed, start
from tests.test_ledger.test_u3_review_round3 import duplicate_until_forgotten
from tests.test_services.test_inbox_recovery import crashed_submit

EP = "[A] Show - 11 [1080p].mkv"
HASH = "2e9bab5358cb38225dc5c6636e0a1b833cc06ab0"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "magnet.db") as session:
        yield Inbox(session)


def sent_urls(ib):
    return [args[0] for op, args in ib.drive.calls if op == "submit"]


def magnet(info_hash):
    return f"magnet:?xt=urn:btih:{info_hash}"


class TestOfflineLink:
    def test_a_torrent_link_becomes_the_magnet_of_its_hash(self):
        url = f"https://mikanani.me/Download/20261206/{HASH}.torrent"
        assert offline_link(url, HASH) == magnet(HASH)

    @pytest.mark.parametrize("url", [
        f"magnet:?xt=urn:btih:{HASH}&tr=udp%3A%2F%2Ftracker.example%3A80&dn=Show",
        f"MAGNET:?xt=urn:btih:{HASH.upper()}",
    ])
    def test_a_magnet_is_sent_as_it_is(self, url):
        assert offline_link(url, HASH) == url

    def test_without_a_hash_the_link_is_kept(self):
        assert offline_link("https://example.invalid/a.torrent", None) == "https://example.invalid/a.torrent"

    def test_the_task_of_the_magnet_reads_as_its_hash(self):
        assert task_hash({"params": {"url": offline_link(f"https://x.invalid/{HASH}.torrent", HASH)}}) == HASH


class TestInboxSendsTheMagnet:
    async def test_a_submit_sends_the_magnet_and_fetches_the_manifest_from_the_torrent_link(self, ib):
        torrent = await ib.torrent(EP, length=700)
        assert torrent.url.startswith("https://")
        attempt = await start(ib, torrent)
        assert attempt.state is AttemptState.DOWNLOADING
        assert sent_urls(ib) == [magnet(attempt.info_hash)]
        assert ib.drive.tasks[attempt.pikpak_task_id].url == magnet(attempt.info_hash)
        assert ib.fetches == [torrent.url]

    async def test_a_magnet_with_trackers_is_sent_as_it_is(self, ib):
        torrent = await ib.torrent(EP, length=700, magnet=True)
        torrent.url += "&tr=udp%3A%2F%2Ftracker.example%3A80&dn=Show"
        await ib.session.commit()
        await start(ib, torrent)
        assert sent_urls(ib) == [torrent.url]

    @pytest.mark.parametrize("calls", [1, 2, 3])
    async def test_recovery_sends_the_magnet(self, ib, calls):
        _, attempt = await crashed_submit(ib, calls)
        assert sent_urls(ib) == []
        await ib.call("recover_submitting")
        assert (await ib.attempt(attempt.id)).state is AttemptState.DOWNLOADING
        assert sent_urls(ib) == [magnet(attempt.info_hash)]

    @pytest.mark.parametrize("reply", ["duplicate", "task"], ids=["duplicate_task", "stale_finished_task"])
    async def test_the_resend_after_forgetting_the_old_task_sends_the_magnet(self, ib, monkeypatch, reply):
        torrent = await ib.torrent(EP, length=700)
        old = await completed(ib, torrent)
        duplicate_until_forgotten(ib, monkeypatch, old.pikpak_task_id, reply)
        attempt = await start(ib, torrent)
        assert attempt.state is AttemptState.DOWNLOADING and attempt.pikpak_task_id != old.pikpak_task_id
        assert sent_urls(ib) == [magnet(torrent.hash)] * 3
