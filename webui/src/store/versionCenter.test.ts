// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiEpisodeVersions } from '@/api/episode-versions';
import {
  makeHeld,
  makeOtherLineConflict,
  makeSwap,
} from '@/components/episode-versions.fixtures';
import { CONFLICTS_TTL, useVersionCenterStore } from '@/store/versionCenter';
import { noteWrite } from '@/utils/fresh-read';
import type {
  ApiMessage,
  RenameConflict,
  ResolveResult,
  VersionConflict,
  VersionSwapRecord,
} from '#/episode-version';

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(),
    listSwaps: vi.fn(),
    resolveConflict: vi.fn(),
    listRenameConflicts: vi.fn(),
    retryRenameConflict: vi.fn(),
    listLeftFiles: vi.fn(),
    dismissLeftFiles: vi.fn(),
  },
}));

const api = vi.mocked(apiEpisodeVersions);
const OK: ResolveResult = { msg_en: '', msg_zh: '' };
const REFUSED = {
  error_type: 'retire_refused',
  msg_en: 'file was not removed',
  msg_zh: '檔案沒有被移除',
};

function heldBy(...memberIds: number[]): VersionConflict {
  return makeOtherLineConflict({
    held: memberIds.map((member_id) =>
      makeHeld({
        member_id,
        hold_reason: 'other_group',
        hold_kind: 'other_line',
        file_state: 'ready',
      })
    ),
  });
}

function sentBodies() {
  return api.resolveConflict.mock.calls.map((call) => call[1]);
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  api.listSwaps.mockResolvedValue([]);
  api.listRenameConflicts.mockResolvedValue([]);
  api.listLeftFiles.mockResolvedValue([]);
});

describe('a decision for every held release', () => {
  it('still sends the later releases when an earlier one is refused, and keeps the pick for the rest', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21, 22)]);
    api.resolveConflict.mockImplementation(async (_slot, body) => {
      if ('member_id' in body && body.member_id === 21) throw REFUSED;
      return OK;
    });
    const store = useVersionCenterStore();
    await store.refresh();
    store.decide(store.conflicts[0], { kind: 'keep_current' });
    api.listConflicts.mockResolvedValue([heldBy(21)]);

    const first = await store.applyDecisions(() => '');

    expect(sentBodies()).toEqual([
      { action: 'keep_current', member_id: 21 },
      { action: 'keep_current', member_id: 22 },
    ]);
    expect(first).toMatchObject({ done: 0, failed: 1 });
    expect(Object.values(store.runs)).toEqual([
      {
        phase: 'failed',
        error: {
          errorType: 'retire_refused',
          msg_en: 'file was not removed',
          msg_zh: '檔案沒有被移除',
        },
      },
    ]);
    expect(store.selected.map((item) => item.decision)).toEqual([
      { kind: 'keep_current' },
    ]);

    api.resolveConflict.mockClear();
    await store.applyDecisions(() => '');

    expect(sentBodies()).toEqual([{ action: 'keep_current', member_id: 21 }]);
  });
});

describe('picks after the conflicts are read again', () => {
  it('drops a pick of a release that is no longer held and keeps the others', async () => {
    const second = { ...heldBy(21, 22), slot_id: 9 };
    api.listConflicts.mockResolvedValue([heldBy(21, 22), second]);
    const store = useVersionCenterStore();
    await store.refresh();
    store.decide(store.conflicts[0], { kind: 'use_this', memberId: 22 });
    store.decide(store.conflicts[1], { kind: 'keep_current' });

    api.listConflicts.mockResolvedValue([
      heldBy(21),
      { ...heldBy(21), slot_id: 9 },
    ]);
    await store.refresh({ force: true });

    expect(
      store.selected.map((item) => [item.conflict.slot_id, item.decision])
    ).toEqual([[9, { kind: 'keep_current' }]]);
  });
});

function skipped(torrent_id: number, bangumi_id = 1): RenameConflict {
  return {
    torrent_id,
    bangumi_id,
    bangumi_title: bangumi_id === 1 ? '幼女戰記 第二季' : '碧藍之海 第三季',
    torrent_name: `torrent ${torrent_id}`,
    torrent_hash: `hash${torrent_id}`,
    conflict_target: '幼女战记 第二季 S01E02.mp4',
    status: 'conflict',
    error: null,
  };
}

describe('the skipped renames beside the held versions', () => {
  it('counts every list in the badge', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21)]);
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2, 2)]);
    api.listLeftFiles.mockResolvedValue([
      { info_hash: 'a', name: 'x', files: ['/d/x.mkv'], left_at: null },
    ]);
    const store = useVersionCenterStore();

    await store.refreshConflicts();

    expect(store.conflictCount).toBe(4);
    expect(store.loadFailed).toBe(false);
    expect(store.allClear).toBe(false);
  });

  it('keeps the list it read when the other one fails, and says the load failed', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21)]);
    api.listRenameConflicts.mockResolvedValue([skipped(1)]);
    const store = useVersionCenterStore();
    await store.refresh();

    api.listConflicts.mockRejectedValue(new Error('offline'));
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2)]);
    await store.refreshConflicts({ force: true });

    expect(store.conflicts).toHaveLength(1);
    expect(store.renameConflicts.map((c) => c.torrent_id)).toEqual([1, 2]);
    expect(store.conflictCount).toBe(3);
    expect(store.loadFailed).toBe(true);

    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockRejectedValue(new Error('offline'));
    await store.refresh();

    expect(store.conflicts).toEqual([]);
    expect(store.renameConflicts).toHaveLength(2);
    expect(store.loadFailed).toBe(true);

    api.listRenameConflicts.mockResolvedValue([]);
    await store.refresh();
    expect(store.loadFailed).toBe(false);
  });
});

describe('retrying skipped renames', () => {
  it('sends every retry when one fails, three at a time, and reads the list once at the end', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue(
      [1, 2, 3, 4, 5].map((id) => skipped(id))
    );
    const store = useVersionCenterStore();
    await store.refreshConflicts();
    const readsBefore = api.listRenameConflicts.mock.calls.length;
    let running = 0;
    let mostAtOnce = 0;
    const notFound = { msg_en: 'Torrent 2 not found.', msg_zh: '找不到' };
    api.retryRenameConflict.mockImplementation(async (id) => {
      running += 1;
      mostAtOnce = Math.max(mostAtOnce, running);
      await new Promise((resolve) => setTimeout(resolve, 0));
      running -= 1;
      return id === 2 ? Promise.reject(notFound) : { msg_en: '', msg_zh: '' };
    });
    api.listRenameConflicts.mockResolvedValue([skipped(2)]);

    const outcome = await store.retryRenameConflicts([1, 2, 3, 4, 5]);

    expect(outcome).toEqual({ done: 4, failed: 1, gone: 0 });
    expect(
      api.retryRenameConflict.mock.calls.map((call) => call[0]).sort()
    ).toEqual([1, 2, 3, 4, 5]);
    expect(mostAtOnce).toBe(3);
    expect(api.listRenameConflicts.mock.calls.length).toBe(readsBefore + 1);
    expect(store.conflictCount).toBe(1);
    expect(store.renameRuns).toEqual({
      2: {
        phase: 'error',
        error: {
          errorType: null,
          msg_en: 'Torrent 2 not found.',
          msg_zh: '找不到',
        },
      },
    });
    expect(store.retrying).toBe(false);
  });

  it('ignores a second press while a retry is running', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2)]);
    const store = useVersionCenterStore();
    await store.refreshConflicts();
    const replies: Array<(reply: ApiMessage) => void> = [];
    api.retryRenameConflict.mockImplementation(
      () => new Promise<ApiMessage>((resolve) => replies.push(resolve))
    );

    const first = store.retryRenameConflicts([1]);
    expect(store.renameRuns[1]).toEqual({ phase: 'running' });
    expect(await store.retryRenameConflicts([1, 2])).toEqual({
      done: 0,
      failed: 0,
      gone: 0,
    });
    replies.forEach((reply) => reply({ msg_en: '', msg_zh: '' }));
    await first;

    expect(api.retryRenameConflict.mock.calls).toEqual([[1]]);
  });
});

function deferred<T>() {
  let settle: (value: T) => void = () => undefined;
  const promise = new Promise<T>((resolve) => {
    settle = resolve;
  });
  return { promise, resolve: settle };
}

describe('reads that overtake each other', () => {
  it('drops an older read that answers after a newer one', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([skipped(42)]);
    const store = useVersionCenterStore();
    await store.refresh();

    const slowVersions = deferred<VersionConflict[]>();
    api.listConflicts.mockReturnValueOnce(slowVersions.promise);
    const sidebarRead = store.refreshConflicts({ force: true });

    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([]);
    api.retryRenameConflict.mockResolvedValue({ msg_en: '', msg_zh: '' });
    await store.retryRenameConflicts([42]);
    expect(store.conflictCount).toBe(0);

    api.listConflicts.mockRejectedValue(new Error('not asked again'));
    slowVersions.resolve([heldBy(21)]);
    await sidebarRead;

    expect(store.conflictCount).toBe(0);
    expect(store.renameConflicts).toEqual([]);
    expect(store.conflicts).toEqual([]);
    expect(store.loadFailed).toBe(false);
  });
});

function swapRecord(swap_id: number): VersionSwapRecord {
  return {
    ...makeSwap({ swap_id }),
    bangumi_id: 1,
    bangumi_title: '幼女戰記 第二季',
    episode_key: 'E06',
    episode_label: '第 6 集',
  };
}

describe('switch lists that answer out of order', () => {
  it('keeps the newer list when the older read answers last', async () => {
    api.listConflicts.mockResolvedValue([]);
    const store = useVersionCenterStore();
    const older = deferred<VersionSwapRecord[]>();
    const newer = deferred<VersionSwapRecord[]>();
    api.listSwaps
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    const leave = store.refresh();
    const back = store.refresh({ force: true });
    newer.resolve([swapRecord(2), swapRecord(1)]);
    await back;
    expect(store.loading).toBe(false);

    older.resolve([swapRecord(1)]);
    await leave;

    expect(store.swaps.map((swap) => swap.swap_id)).toEqual([2, 1]);
    expect(store.loadFailed).toBe(false);
    expect(store.loading).toBe(false);
  });

  it('does not take a late failure of the older read as the state', async () => {
    api.listConflicts.mockResolvedValue([]);
    const store = useVersionCenterStore();
    let failOlder: (reason: unknown) => void = () => undefined;
    api.listSwaps
      .mockReturnValueOnce(
        new Promise((_resolve, reject) => {
          failOlder = reject;
        })
      )
      .mockResolvedValueOnce([swapRecord(3)]);

    const leave = store.refresh();
    await store.refresh({ force: true });
    failOlder(new Error('503'));
    await leave;

    expect(store.swaps.map((swap) => swap.swap_id)).toEqual([3]);
    expect(store.loadFailed).toBe(false);
  });

  it('stays loading when the older read ends first and the newer one still runs', async () => {
    api.listConflicts.mockResolvedValue([]);
    const store = useVersionCenterStore();
    const older = deferred<VersionSwapRecord[]>();
    const newer = deferred<VersionSwapRecord[]>();
    api.listSwaps
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    const leave = store.refresh();
    const back = store.refresh({ force: true });
    older.resolve([swapRecord(1)]);
    await leave;

    expect(store.loading).toBe(true);

    newer.resolve([swapRecord(2), swapRecord(1)]);
    await back;

    expect(store.loading).toBe(false);
    expect(store.swaps.map((swap) => swap.swap_id)).toEqual([2, 1]);
  });

  it('keeps the switches read after applying when a read sent before it answers later', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21)]);
    api.resolveConflict.mockResolvedValue(OK);
    const store = useVersionCenterStore();
    await store.refresh();
    store.decide(store.conflicts[0], { kind: 'keep_current' });
    const beforeApply = deferred<VersionSwapRecord[]>();
    api.listSwaps.mockReturnValueOnce(beforeApply.promise);
    const revisit = store.refresh();
    api.listConflicts.mockResolvedValue([]);
    api.listSwaps.mockResolvedValueOnce([swapRecord(7)]);

    const outcome = await store.applyDecisions(() => '');
    expect(outcome).toMatchObject({ done: 1, failed: 0 });
    expect(store.swaps.map((swap) => swap.swap_id)).toEqual([7]);

    beforeApply.resolve([]);
    await revisit;

    expect(store.swaps.map((swap) => swap.swap_id)).toEqual([7]);
    expect(store.conflicts).toEqual([]);
    expect(store.loading).toBe(false);
    expect(store.loadFailed).toBe(false);
  });
});

describe('when the version center says nothing is left', () => {
  it('waits for the first read of both lists', async () => {
    const renames = deferred<RenameConflict[]>();
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockReturnValueOnce(renames.promise);
    const store = useVersionCenterStore();

    const load = store.refresh();
    expect(store.allClear).toBe(false);
    renames.resolve([]);
    await load;

    expect(store.allClear).toBe(true);
  });

  it('does not say so while a list could not be read', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockRejectedValue(new Error('503'));
    const store = useVersionCenterStore();

    await store.refresh();

    expect(store.loadFailed).toBe(true);
    expect(store.allClear).toBe(false);
  });
});

describe('the run shown on each skipped rename', () => {
  it('drops a done mark when the reread still lists the torrent, and keeps an error', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2)]);
    const store = useVersionCenterStore();
    await store.refresh();
    const refused = { msg_en: 'busy', msg_zh: '忙碌' };
    api.retryRenameConflict.mockImplementation((id) =>
      id === 2
        ? Promise.reject(refused)
        : Promise.resolve({ msg_en: '', msg_zh: '' })
    );

    const outcome = await store.retryRenameConflicts([1, 2]);

    expect(outcome).toEqual({ done: 1, failed: 1, gone: 0 });
    expect(store.renameRuns[1]).toBeUndefined();
    expect(store.renameRuns[2]).toMatchObject({ phase: 'error' });
  });

  it('counts a failure whose row is gone after the reread as gone, not failed', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2)]);
    const store = useVersionCenterStore();
    await store.refresh();
    const notFound = { status: 404, msg_en: 'gone', msg_zh: '找不到' };
    const broken = { status: 500, msg_en: 'oops', msg_zh: '出錯' };
    api.retryRenameConflict.mockImplementation((id) =>
      Promise.reject(id === 1 ? notFound : broken)
    );
    api.listRenameConflicts.mockResolvedValue([skipped(2)]);

    const outcome = await store.retryRenameConflicts([1, 2]);

    expect(outcome).toEqual({ done: 0, failed: 1, gone: 1 });
    expect(Object.keys(store.renameRuns)).toEqual(['2']);
  });

  it('counts an unreadable receipt as a failure', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue([skipped(1)]);
    const store = useVersionCenterStore();
    await store.refresh();
    api.retryRenameConflict.mockRejectedValue(
      new Error('Unexpected reply: not a JSON object')
    );

    expect(await store.retryRenameConflicts([1])).toEqual({
      done: 0,
      failed: 1,
      gone: 0,
    });
    expect(store.renameRuns[1]).toMatchObject({ phase: 'error' });
  });
});

describe('sharing and reusing a read of the conflicts', () => {
  it('shares one read between the sidebar and the page', async () => {
    const versions = deferred<VersionConflict[]>();
    api.listConflicts.mockReturnValueOnce(versions.promise);
    const store = useVersionCenterStore();

    const sidebar = store.refreshConflicts();
    const page = store.refresh();
    versions.resolve([heldBy(21)]);
    await Promise.all([sidebar, page]);

    expect(api.listConflicts).toHaveBeenCalledTimes(1);
    expect(api.listRenameConflicts).toHaveBeenCalledTimes(1);
    expect(store.conflictCount).toBe(1);
  });

  it('reuses a recent read, and reads again when it is old or forced', async () => {
    vi.useFakeTimers();
    try {
      api.listConflicts.mockResolvedValue([]);
      const store = useVersionCenterStore();
      await store.refreshConflicts();
      await store.refreshConflicts();
      await store.refresh();
      expect(api.listConflicts).toHaveBeenCalledTimes(1);

      await store.refreshConflicts({ force: true });
      expect(api.listConflicts).toHaveBeenCalledTimes(2);

      vi.advanceTimersByTime(CONFLICTS_TTL);
      await store.refreshConflicts();
      expect(api.listConflicts).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it('reads again after a write went out', async () => {
    api.listConflicts.mockResolvedValue([]);
    const store = useVersionCenterStore();
    await store.refreshConflicts();
    noteWrite();
    await store.refreshConflicts();
    expect(api.listConflicts).toHaveBeenCalledTimes(2);
  });

  it('reads again after a failed read', async () => {
    api.listConflicts.mockRejectedValueOnce(new Error('offline'));
    api.listConflicts.mockResolvedValue([]);
    const store = useVersionCenterStore();
    await store.refreshConflicts();
    await store.refreshConflicts();
    expect(api.listConflicts).toHaveBeenCalledTimes(2);
    expect(store.loadFailed).toBe(false);
  });
});
