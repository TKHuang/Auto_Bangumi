import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { axios } from '@/utils/axios';

vi.mock('@/utils/axios', () => ({ axios: { get: vi.fn(), post: vi.fn() } }));

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
});

describe('apiEpisodeVersions', () => {
  it('sends the slot version a switch was decided on', async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { msg_en: '', msg_zh: '', data: { swap_id: 1, slot_version: 3 } },
    });

    const reply = await apiEpisodeVersions.switchVersion({
      slotId: 7,
      memberId: 2,
      slotVersion: 2,
    });

    expect(vi.mocked(axios.post).mock.calls[0]).toEqual([
      'api/v1/bangumi/episodes/7/switch',
      { member_id: 2, slot_version: 2 },
      { suppressErrorMessage: true },
    ]);
    expect(reply.data).toEqual({ swap_id: 1, slot_version: 3 });
  });

  it('follows the latest with the slot version', async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: {
        msg_en: '',
        msg_zh: '',
        data: { swap_id: null, slot_version: 5 },
      },
    });

    await apiEpisodeVersions.followLatest({ slotId: 7, slotVersion: 4 });

    expect(vi.mocked(axios.post).mock.calls[0].slice(0, 2)).toEqual([
      'api/v1/bangumi/episodes/7/follow-latest',
      { slot_version: 4 },
    ]);
  });

  it('unwraps the swap and conflict lists', async () => {
    vi.mocked(axios.get).mockResolvedValueOnce({
      data: { swaps: [{ swap_id: 1 }] },
    });
    vi.mocked(axios.get).mockResolvedValueOnce({
      data: { conflicts: [{ slot_id: 2 }] },
    });

    expect(
      await apiEpisodeVersions.listSwaps({ trigger: 'auto_upgrade' })
    ).toEqual([{ swap_id: 1 }]);
    expect(await apiEpisodeVersions.listConflicts()).toEqual([{ slot_id: 2 }]);
    expect(vi.mocked(axios.get).mock.calls[0]).toEqual([
      'api/v1/bangumi/version-swaps',
      { params: { limit: 20, trigger: 'auto_upgrade', bangumi_id: undefined } },
    ]);
  });

  it('posts the chosen action with the member it is for', async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { msg_en: '', msg_zh: '' },
    });

    await apiEpisodeVersions.resolveConflict(3, {
      action: 'assign_episode',
      member_id: 9,
      episode_key: 'E04',
    });

    expect(vi.mocked(axios.post).mock.calls[0].slice(0, 2)).toEqual([
      'api/v1/bangumi/version-conflicts/3/resolve',
      { action: 'assign_episode', member_id: 9, episode_key: 'E04' },
    ]);
  });

  it('lists the skipped renames', async () => {
    const skipped = {
      torrent_id: 3,
      bangumi_id: 1,
      bangumi_title: '幼女戰記 第二季',
      torrent_name: '[LoliHouse] Youjo Senki II - 02.mp4',
      torrent_hash: 'abc',
      conflict_target: '幼女战记 第二季 S01E02.mp4',
      status: 'conflict',
      error: null,
    };
    const failed = {
      ...skipped,
      torrent_id: 4,
      conflict_target: null,
      status: 'error',
      error: 'no_media',
    };
    vi.mocked(axios.get).mockResolvedValue({
      data: { conflicts: [skipped, failed] },
    });

    expect(await apiEpisodeVersions.listRenameConflicts()).toEqual([
      skipped,
      failed,
    ]);
    expect(vi.mocked(axios.get).mock.calls[0]).toEqual([
      'api/v1/bangumi/rename-conflicts',
    ]);
  });

  it('retries one skipped rename by its torrent, not the whole bangumi', async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { msg_en: 'cleared', msg_zh: '已清除' },
    });

    const reply = await apiEpisodeVersions.retryRenameConflict(42);

    expect(vi.mocked(axios.post).mock.calls).toEqual([
      [
        'api/v1/bangumi/rename-conflicts/42/retry',
        null,
        { suppressErrorMessage: true },
      ],
    ]);
    expect(reply).toEqual({ msg_en: 'cleared', msg_zh: '已清除' });
  });

  it('lets go of one torrent', async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { msg_en: 'let go', msg_zh: '不再管' },
    });

    const reply = await apiEpisodeVersions.letGoOfTorrent(42);

    expect(vi.mocked(axios.post).mock.calls).toEqual([
      [
        'api/v1/bangumi/rename-conflicts/42/let-go',
        null,
        { suppressErrorMessage: true },
      ],
    ]);
    expect(reply).toEqual({ msg_en: 'let go', msg_zh: '不再管' });
  });

  const loginPage = '<!DOCTYPE html><title>Sign in</title>';

  it('refuses a rename-conflict list that is not one', async () => {
    for (const data of [
      loginPage,
      {},
      { conflicts: 'none' },
      { conflicts: [{ torrent_id: '3', torrent_name: 'a' }] },
      {
        conflicts: [
          {
            torrent_id: 3,
            bangumi_id: null,
            bangumi_title: '',
            torrent_name: 'a',
            torrent_hash: null,
            conflict_target: null,
            status: 'done',
          },
        ],
      },
    ]) {
      vi.mocked(axios.get).mockResolvedValueOnce({ data });
      await expect(apiEpisodeVersions.listRenameConflicts()).rejects.toThrow(
        'Unexpected reply'
      );
    }
  });

  it('accepts a skipped rename with no bangumi, hash, target or status', async () => {
    const orphan = {
      torrent_id: 3,
      bangumi_id: null,
      bangumi_title: '',
      torrent_name: 'a.mkv',
      torrent_hash: null,
      conflict_target: null,
    };
    vi.mocked(axios.get).mockResolvedValue({ data: { conflicts: [orphan] } });

    expect(await apiEpisodeVersions.listRenameConflicts()).toEqual([
      { ...orphan, status: 'conflict', error: null },
    ]);
  });

  it('refuses a retry answered with anything but a receipt', async () => {
    for (const data of [loginPage, null, {}, { msg_en: 1 }]) {
      vi.mocked(axios.post).mockResolvedValueOnce({ data });
      await expect(apiEpisodeVersions.retryRenameConflict(4)).rejects.toThrow(
        'Unexpected reply'
      );
    }
  });
});
