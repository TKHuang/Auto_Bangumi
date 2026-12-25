// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it } from 'vitest';
import LedgerOpCard from './ledger-op-card.vue';
import { makeDecision, makeFile } from './ledger.fixtures';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { WaitingOp } from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

const old = makeFile({
  file_ref: 2,
  file_id: 'F000004',
  name: 'Show S01E03.mkv',
  placement: 'recovery',
});
const incoming = makeFile({
  file_ref: 3,
  file_id: 'F000009',
  name: 'Show S01E03.mkv',
  placement: 'inbox',
});

function seasonStop(overrides: Partial<WaitingOp> = {}): WaitingOp {
  return {
    op_id: 1,
    kind: 'replace',
    trigger: 'owner',
    state: 'needs_owner',
    attempt_id: 7,
    shown_slot_version: 2,
    error_code: 'left_confirmed_season',
    error_detail:
      'step 3: season_folder_moved: the Season folder the confirm of the old video F000004 approved is not where it was; no new write was sent',
    legacy_swap_id: null,
    created_at: '2026-12-05T10:00:00',
    finished_at: null,
    slots: [5],
    rolling_back: false,
    placed: false,
    in_recovery: [2],
    prepared_folder_id: null,
    recovery_folder_id: null,
    steps: [
      {
        seq: 1,
        action: 'move',
        state: 'verified',
        required: true,
        detail: null,
        to_placement: 'prepared',
        compensates: null,
        file: incoming,
      },
      {
        seq: 2,
        action: 'move',
        state: 'verified',
        required: true,
        detail: null,
        to_placement: 'recovery',
        compensates: null,
        file: old,
      },
      {
        seq: 3,
        action: 'move',
        state: 'failed',
        required: true,
        detail: null,
        to_placement: 'official',
        compensates: null,
        file: incoming,
      },
    ],
    actions: ['retry', 'rollback', 'restore'],
    ...overrides,
  };
}

describe('a season-scope stop on the op card', () => {
  beforeEach(() => setActivePinia(createPinia()));

  it('says the op is paused, not that the old video was left alone, once it is in recovery', () => {
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op: seasonStop() },
    });
    const reason = card.get('[data-testid="op-reason"]').text();
    expect(reason).toContain('这笔换版已暂停');
    expect(reason).toContain('没有再送出新的搬移');
    expect(reason).toContain('再按「重试」');
    expect(reason).not.toContain('没有动它');
    expect(reason).not.toContain('放回原处');
    expect(card.text()).toContain('旧片安全地留在暂存区');
    expect(card.find('[data-testid="op-placed-before"]').exists()).toBe(false);
  });

  it('says a new video already in the Season folder was only read back', () => {
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op: seasonStop({ placed: true, actions: ['retry'] }) },
    });
    expect(card.get('[data-testid="op-placed-before"]').text()).toContain(
      '只读回确认'
    );
    expect(card.find('[data-testid="op-put-back"]').exists()).toBe(false);
  });

  it('keeps the left-alone text while the old video is still in the library', () => {
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op: seasonStop({ in_recovery: [], actions: ['retry'] }) },
    });
    expect(card.get('[data-testid="op-reason"]').text()).toContain(
      '系统没有动它'
    );
  });

  it('answers a refused put-back with the paused text and an unreadable one with a wait', () => {
    const refused = makeDecision({
      action: 'rollback',
      result: 'refused',
      op_id: 1,
      code: 'left_confirmed_season',
    });
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: {
        op: seasonStop(),
        reply: { phase: 'answered', reply: refused },
      },
    });
    const reply = card.get('[data-testid="item-reply"]').text();
    expect(reply).toContain('这笔换版已暂停');
    expect(reply).not.toContain('没有动它');

    const unreadable = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: {
        op: seasonStop(),
        reply: {
          phase: 'answered',
          reply: { ...refused, code: 'season_unreadable' },
        },
      },
    });
    expect(unreadable.get('[data-testid="item-reply"]').text()).toContain(
      '暂时读不到你确认时的季文件夹'
    );
  });
});

describe('a refused move of the old video onto the shelf', () => {
  const shelved = makeFile({
    file_ref: 2,
    file_id: 'F000005',
    name: 'Show S01E03 - Previous.mkv',
    placement: 'recovery',
    seen_parent_id: 'D000029',
  });
  const refusedShelf = (overrides: Partial<WaitingOp> = {}) =>
    seasonStop({
      op_id: 3,
      error_code: 'write_refused',
      error_detail:
        'step 4: the move was refused (HTTP 403 refusing this move) and it still reads in D000029',
      placed: true,
      in_recovery: [2],
      prepared_folder_id: 'D000029',
      recovery_folder_id: 'D000030',
      actions: ['retry'],
      steps: [
        {
          seq: 4,
          action: 'move',
          state: 'failed',
          required: true,
          detail:
            'write_refused: the move was refused (may_land=hop:D000029,rename:D000029; open=none)',
          to_placement: 'shelf',
          compensates: null,
          file: shelved,
        },
      ],
      ...overrides,
    });
  const oldRow = (op: WaitingOp) =>
    mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op },
    })
      .get('[data-testid="op-files"] li')
      .text();

  it("shows the op's prepared folder as the last read, apart from the last verified place", () => {
    const row = oldRow(refusedShelf());
    expect(row).toContain('账本最后核实旧片暂存区');
    expect(row).toContain(
      '最后一次读到在这次操作自己的新版暂存区（收件匣的 ops/3/prepared/）'
    );
    expect(row).not.toContain('无法判断它在哪个文件夹');
  });

  it('still says it cannot tell a folder the op does not own', () => {
    const row = oldRow(
      refusedShelf({ prepared_folder_id: 'D000077', recovery_folder_id: null })
    );
    expect(row).toContain('文件读得到，但这份记录无法判断它在哪个文件夹');
    expect(row).not.toContain('ops/3/');
  });
});

describe('an op whose record the database did not save', () => {
  const lost = (overrides: Partial<WaitingOp> = {}) => {
    const op = seasonStop({
      error_code: 'ledger_write_lost',
      error_detail:
        "step 3: read back in D000008 as 'Show S01E03.mkv', but the official place of file 3 was not saved",
      actions: ['retry'],
      ...overrides,
    });
    if (!overrides.steps) {
      op.steps = op.steps.map((s) =>
        s.seq === 3 ? { ...s, state: 'sent' as const } : s
      );
    }
    return mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op },
    });
  };

  it('says it is not finished, that the new video is in place, and offers only a retry', () => {
    const card = lost();
    const note = card.get('[data-testid="op-write-lost"]').text();
    expect(note).toContain('不算完成');
    expect(note).toContain('没有视频因此丢失');
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '已经在正式位置'
    );
    const row = card.findAll('[data-testid="op-files"] li')[0].text();
    expect(row).toContain('已经到位（季文件夹正式位置）');
    expect(row).toContain('已到位，还没记下来');
    expect(row).not.toContain('结果未确认');
    expect(card.text()).toContain('旧片安全地留在暂存区');
    expect(card.get('[data-testid="op-retry"]').text()).toBe('重试');
    expect(card.find('[data-testid="op-put-back"]').exists()).toBe(false);
    expect(card.text()).toContain('已经到位的不再搬');
  });

  it('claims no file arrived when only the end of the op was not saved', () => {
    const card = lost({
      error_detail: 'op 1 freed 1 of the 2 cloud_file rows it holds',
      placed: true,
      in_recovery: [],
      steps: seasonStop().steps.map((s) => ({
        ...s,
        state: 'verified' as const,
      })),
    });
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '账本已核实新版本在正式位置'
    );
    expect(card.text()).not.toContain('还没记');
  });

  it('never says the episode plays when the lost write was a move never sent', () => {
    const card = lost({
      error_detail:
        'step 3: its move:D000008 was not noted, so it was not sent',
      steps: seasonStop().steps.map((s) =>
        s.seq === 3 ? { ...s, state: 'pending' as const } : s
      ),
    });
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '季文件夹目前没有核实过的这一集正式视频'
    );
  });
});

describe('a stopped relocate on the op card', () => {
  beforeEach(() => setActivePinia(createPinia()));

  const placed = makeFile({
    file_ref: 4,
    file_id: 'F000011',
    name: 'Show S01E03.mkv',
    placement: 'official',
  });

  function relocateStop(overrides: Partial<WaitingOp> = {}): WaitingOp {
    return seasonStop({
      kind: 'relocate',
      error_code: 'name_taken',
      error_detail: 'step 2: a file is already named Show S02E03.mkv',
      name_taken: 'Show S02E03.mkv',
      in_recovery: [],
      steps: [
        {
          seq: 1,
          action: 'move',
          state: 'failed',
          required: true,
          detail: null,
          to_placement: 'official',
          compensates: null,
          file: placed,
        },
      ],
      actions: ['retry', 'rollback'],
      relocate: {
        op_id: 1,
        state: 'needs_owner',
        error_code: 'name_taken',
        done: 1,
        total: 4,
        from: {
          title: 'Show',
          season: 1,
          year: null,
          offset: 0,
          path: '/Bangumi/Show/Season 1',
        },
        to: {
          title: 'Show',
          season: 2,
          year: null,
          offset: 0,
          path: '/Bangumi/Show/Season 2',
        },
        cleanup: null,
      },
      ...overrides,
    });
  }

  it('names the show, both folders and how far the move got', () => {
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op: relocateStop() },
    });
    expect(card.text()).toContain('搬移整季');
    expect(card.get('[data-testid="op-relocate"]').text()).toContain(
      '/Bangumi/Show/Season 1 → /Bangumi/Show/Season 2（已完成 1/4 步）'
    );
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '停在这次操作暂存区的文件'
    );
  });

  it('says the file was not moved, and offers retry or moving the files back', () => {
    const card = mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: { op: relocateStop() },
    });
    const note = card.get('[data-testid="op-name-taken"]').text();
    expect(note).toContain('Show S02E03.mkv');
    expect(note).toContain('这个文件没有搬过去');
    expect(note).not.toContain('这次下载');
    expect(card.get('[data-testid="op-retry"]').text()).toBe('重试');
    expect(card.get('[data-testid="op-put-back"]').text()).toBe(
      '把文件搬回原处'
    );
    expect(card.find('[data-testid="op-discard"]').exists()).toBe(false);
  });
});
