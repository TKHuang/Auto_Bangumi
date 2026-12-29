"""What a ledger tick tells the owner: each thing it left waiting for them,
once, and nothing that settles by itself."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import MemberDisposition, OpState
from module.services import notification
from module.services.ledger_runtime import ledger_tick
from tests.inbox_helpers import LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.tidy_helpers import SEASON

A3 = "[A] Show - 03 [1080p].mkv"
A3V2 = "[A] Show - 03v2 [1080p].mkv"


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "holds.db") as session:
        yield Owner(session)


@pytest.fixture
def config():
    return SimpleNamespace(
        downloader=SimpleNamespace(type="pikpak", path=LIBRARY, inbox_path=None),
        notification=SimpleNamespace(enable=True),
        bangumi_manage=SimpleNamespace(notify_version_conflict=True),
    )


@pytest.fixture
def sent(monkeypatch):
    messages: list[tuple[str, str]] = []

    async def send(title, message, _config):
        messages.append((title, message))
        return True

    monkeypatch.setattr(notification, "send_notification", send)
    return messages


async def tick(ow, config):
    with checked_entry("holds:tick"):
        await ledger_tick(ow.session, config, ow.drive)


async def waiting(ow):
    return [m for m in await ow.members() if m.disposition is MemberDisposition.AWAITING_OWNER]


async def test_a_release_that_waits_is_told_once(ow, config, sent):
    first, _ = await ow.placed(A3)
    await ow.later(first, "[A] Show - 03 [720p].mkv")
    await tick(ow, config)
    ((title, message),) = sent
    assert title.endswith("Show")
    assert message == "[A] Show - 03 [720p].mkv：E03 已經有影片，等你決定要不要換"
    await tick(ow, config)
    assert len(sent) == 1 and len(await waiting(ow)) == 1


async def test_several_releases_of_a_show_come_in_one_message(ow, config, sent):
    first, _ = await ow.placed(A3)
    second, _ = await ow.later(first, "[A] Show - 04 [1080p].mkv")
    await tick(ow, config)
    assert sent == []
    await ow.later(first, "[A] Show - 03 [720p].mkv")
    await ow.later(first, "[A] Show - 04 [720p].mkv")
    await tick(ow, config)
    ((_, message),) = sent
    assert len(message.splitlines()) == 2


async def test_a_long_message_counts_what_it_leaves_out(ow, config, sent):
    first, _ = await ow.placed(A3)
    for letter in "abcdefghijkl":
        await ow.later(first, f"[A] Show - 03 [720p][{letter * 3}].mkv")
    await tick(ow, config)
    assert len(await waiting(ow)) == 12
    ((_, message),) = sent
    assert message.splitlines()[-1] == "…另外還有 2 項，請到版本中心查看"
    assert len(message.splitlines()) == 11


async def test_an_upgrade_that_replaces_by_itself_is_not_told(ow, config, sent):
    first, _ = await ow.placed(A3)
    await ow.later(first, A3V2)
    await tick(ow, config)
    assert [op.state for op in await ow.ops()] == [OpState.COMMITTED, OpState.COMMITTED]
    assert sent == [] and await waiting(ow) == []


async def test_what_the_owner_left_waiting_on_the_page_is_not_told(ow, config, sent):
    first, _ = await ow.placed(A3)
    _, attempt = await ow.later(first, "[A] Show - 03 [720p].mkv")
    await ow.tidy_attempt(attempt)
    assert len(await waiting(ow)) == 1
    await tick(ow, config)
    assert sent == []


async def test_an_episode_the_names_disagree_on_is_told_once(ow, config, sent):
    torrent = await ow.torrent("[A] Show - 03 [1080p]", {"[A] Show - 04 [1080p].mkv": 700})
    await ow.complete(torrent, {"[A] Show - 04 [1080p].mkv": (700, MKV)}, root_name="[A] Show - 03 [1080p]")
    await tick(ow, config)
    await tick(ow, config)
    ((title, message),) = sent
    assert title.endswith("Show") and message == "[A] Show - 03 [1080p]：看不出是第幾集"


async def test_a_move_that_stopped_is_told_once(ow, config, sent):
    await ow.placed(A3)
    ow.drive.put_file(ow.folder(SEASON), "Show S01E04.mkv", 900, MKV)
    await ow.single("[A] Show - 04 [1080p].mkv", group="B")
    await tick(ow, config)
    assert (await ow.ops())[-1].state is OpState.NEEDS_OWNER
    await tick(ow, config)
    ((title, message),) = sent
    assert title.endswith("Show") and message == "搬移檔案時停下（name_taken），等你處理"


async def test_a_failed_download_is_told_once(ow, config, sent):
    torrent = await ow.torrent(A3, length=700)
    attempt = await ow.attempt(await ow.call("submit", torrent.id))
    ow.drive.fail_task(attempt.pikpak_task_id)
    await tick(ow, config)
    await tick(ow, config)
    ((title, message),) = sent
    assert title.endswith("Show") and message == f"{A3}：下載失敗"


@pytest.mark.parametrize("off", ["notification", "bangumi_manage"])
async def test_nothing_is_sent_with_either_switch_off(ow, config, sent, off):
    config.notification.enable = off != "notification"
    config.bangumi_manage.notify_version_conflict = off != "bangumi_manage"
    first, _ = await ow.placed(A3)
    await ow.later(first, "[A] Show - 03 [720p].mkv")
    await tick(ow, config)
    assert sent == [] and len(await waiting(ow)) == 1


async def test_a_channel_that_is_down_does_not_stop_the_tick(ow, config, monkeypatch):
    async def down(*_args):
        raise RuntimeError("channel down")

    monkeypatch.setattr(notification, "send_notification", down)
    first, _ = await ow.placed(A3)
    await ow.later(first, "[A] Show - 03 [720p].mkv")
    await ow.later(first, "[A] Show - 04 [1080p].mkv")
    await tick(ow, config)
    assert ow.names(SEASON) == ["Show S01E03.mkv", "Show S01E04.mkv"]
    assert len(await waiting(ow)) == 1
