// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiEpisodeVersions } from '@/api/episode-versions';
import {
  makeMember,
  makeOtherLineConflict,
} from '@/components/episode-versions.fixtures';
import { useVersionCenterStore } from '@/store/versionCenter';
import type { ResolveResult, VersionConflict } from '#/episode-version';

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(),
    listSwaps: vi.fn(),
    resolveConflict: vi.fn(),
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
