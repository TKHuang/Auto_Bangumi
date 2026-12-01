// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiEpisodeVersions } from '@/api/episode-versions';
import {
  makeMember,
  makeOtherLineConflict,
} from '@/components/episode-versions.fixtures';
import { useVersionCenterStore } from '@/store/versionCenter';
import type {
  ApiMessage,
  RenameConflict,
  ResolveResult,
  VersionConflict,
} from '#/episode-version';

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(),
    listSwaps: vi.fn(),
    resolveConflict: vi.fn(),
    listRenameConflicts: vi.fn(),
    retryRenameConflict: vi.fn(),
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
      makeMember({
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
    await store.refresh();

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
  };
}

describe('the skipped renames beside the held versions', () => {
  it('counts both lists in the badge', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21)]);
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2, 2)]);
    const store = useVersionCenterStore();

    expect(await store.refreshConflicts()).toBe(true);

    expect(store.conflictCount).toBe(3);
    expect(store.loadFailed).toBe(false);
  });

  it('keeps the list it read when the other one fails, and says the load failed', async () => {
    api.listConflicts.mockResolvedValue([heldBy(21)]);
    api.listRenameConflicts.mockResolvedValue([skipped(1)]);
    const store = useVersionCenterStore();
    await store.refresh();

    api.listConflicts.mockRejectedValue(new Error('offline'));
    api.listRenameConflicts.mockResolvedValue([skipped(1), skipped(2)]);
    expect(await store.refreshConflicts()).toBe(false);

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

    expect(outcome).toEqual({ done: 4, failed: 1 });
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
    });
    replies.forEach((reply) => reply({ msg_en: '', msg_zh: '' }));
    await first;

    expect(api.retryRenameConflict.mock.calls).toEqual([[1]]);
  });
});
