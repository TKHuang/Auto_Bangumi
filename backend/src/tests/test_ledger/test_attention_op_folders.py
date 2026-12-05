"""A stopped op in ``/ledger/attention`` names its own ``prepared/`` and
``recovery/`` folders, so the page can tell where a file was last read."""

from module.services.downloader.cloud_drive import DriveError
from tests.inbox_helpers import INBOX
from tests.test_ledger.test_rc01_rc14_u5a import waiting_release
from tests.test_ledger.test_u5a_api import api, episodes, ow  # noqa: F401
from tests.test_ledger.test_u5a_fix1 import act
from tests.tidy_helpers import SEASON

API = '/api/v1/ledger'


async def test_a_refused_shelf_move_names_the_op_folder_the_old_video_reads_in(ow, api, monkeypatch):  # noqa: F811
    await waiting_release(ow)
    shown = (await episodes(api))['E03']
    old_id = shown['active']['file']['file_id']
    original = ow.drive.move

    async def move(file_id, parent):
        if file_id == old_id and ow.drive.path_of(parent) == f'{SEASON}/.versions':
            raise DriveError('HTTP 403 refusing this move')
        await original(file_id, parent)

    monkeypatch.setattr(ow.drive, 'move', move)
    decision = (await act(api, shown, 'replace', shown['awaiting'][0])).json()
    assert (decision['result'], decision['code']) == ('needs_owner', 'write_refused')
    ow.session.expire_all()

    (op,) = (await api.get(f'{API}/attention')).json()['ops']
    old = next(s for s in op['steps'] if s['state'] == 'failed')['file']
    prepared = ow.folder(f'{INBOX}/ops/{op["op_id"]}/prepared')
    recovery = ow.folder(f'{INBOX}/ops/{op["op_id"]}/recovery')
    assert prepared != recovery
    assert (op['prepared_folder_id'], op['recovery_folder_id']) == (prepared, recovery)
    assert (old['file_id'], old['placement'], old['seen_parent_id']) == (old_id, 'recovery', prepared)
