// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it } from 'vitest';
import LedgerOpCard from './ledger-op-card.vue';
import { makeDecision, makeFile, makeStop } from './ledger.fixtures';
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
    purpose: 'replace',
    trigger: 'owner',
    state: 'needs_owner',
    attempt_id: 7,
    shown_slot_version: 2,
    error_code: 'left_confirmed_season',
    error_detail: null,
    stop: makeStop(3),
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
        open_write: null,
        from_parent_id: null,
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
        open_write: null,
        from_parent_id: null,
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
        open_write: null,
        from_parent_id: null,
        to_placement: 'official',
        compensates: null,
        file: incoming,
      },
    ],
    actions: ['retry', 'rollback'],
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
      stop: makeStop(4),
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
          detail: null,
          open_write: null,
          from_parent_id: null,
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
      stop: makeStop(3, { read_in_place: true }),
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
      stop: makeStop(null),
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
      stop: makeStop(3),
      steps: seasonStop().steps.map((s) =>
        s.seq === 3 ? { ...s, state: 'pending' as const } : s
      ),
    });
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '季文件夹目前没有核实过的这一集正式视频'
    );
  });

  const shelfStep: WaitingOp['steps'][number] = {
    seq: 4,
    action: 'move',
    state: 'sent',
    required: true,
    detail: null,
    open_write: null,
    from_parent_id: null,
    to_placement: 'shelf',
    compensates: null,
    file: old,
  };
  const verified = (state: 'verified' = 'verified') =>
    seasonStop().steps.map((s) => ({ ...s, state }));

  it('does not leave the old video in the holding folder once it was read on the shelf', () => {
    const card = lost({
      stop: makeStop(4, { read_in_place: true }),
      placed: true,
      steps: [...verified(), shelfStep],
    });
    expect(card.text()).not.toContain('旧片安全地留在暂存区');
    const row = card.findAll('[data-testid="op-files"] li')[1].text();
    expect(row).toContain('已经到位（版本架 .versions/）');
    expect(card.text()).toContain('会先重新读取文件');
  });

  it('does not leave the old video in the holding folder once it was read back in the season', () => {
    const card = lost({
      stop: makeStop(4, { read_in_place: true }),
      rolling_back: true,
      steps: [
        ...seasonStop().steps,
        { ...shelfStep, to_placement: 'official', compensates: 2 },
      ],
    });
    expect(card.text()).not.toContain('旧片安全地留在暂存区');
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '已经在正式位置'
    );
  });

  it.each([
    ['the op', false, verified()],
    [
      'the rollback',
      true,
      [
        ...seasonStop().steps,
        {
          ...shelfStep,
          state: 'verified' as const,
          to_placement: 'official' as const,
          compensates: 2,
        },
      ],
    ],
  ])(
    'promises no new read when only the end of %s is missing',
    (_, rolling_back, steps) => {
      const card = lost({
        stop: makeStop(null),
        placed: !rolling_back,
        rolling_back,
        in_recovery: [],
        steps,
      });
      const actions = card.get('.lg-card__actions').text();
      expect(actions).toContain('只补上结尾的记录');
      expect(actions).not.toContain('先重新读取');
    }
  );
});

describe('an op whose next write of a file was not noted, so never sent', () => {
  const at = (file: typeof old, seen_parent_id: string) => ({
    ...file,
    seen_parent_id,
  });
  const held = at(old, 'D000030');
  const prepared = at({ ...incoming, placement: 'prepared' }, 'D000029');
  const placed = at({ ...incoming, placement: 'official' }, 'D000008');
  const step = (
    seq: number,
    file: typeof old,
    to_placement: WaitingOp['steps'][number]['to_placement'],
    state: WaitingOp['steps'][number]['state'],
    over: Partial<WaitingOp['steps'][number]> = {}
  ): WaitingOp['steps'][number] => ({
    seq,
    action: 'move',
    state,
    required: true,
    detail: null,
    open_write: null,
    from_parent_id: null,
    to_placement,
    compensates: null,
    file,
    ...over,
  });
  const card = (overrides: Partial<WaitingOp>) =>
    mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: {
        op: seasonStop({
          error_code: 'ledger_write_lost',
          prepared_folder_id: 'D000029',
          recovery_folder_id: 'D000030',
          actions: ['retry'],
          ...overrides,
        }),
      },
    });
  const row = (shown: ReturnType<typeof card>, name: number) =>
    shown.findAll('[data-testid="op-files"] li')[name].text();
  const UNKNOWN = '目前位置无法确认，按「重试」会重新读取';

  it('claims no place for the old video when its next write to the shelf was not noted', () => {
    const shown = card({
      stop: makeStop(4),
      placed: true,
      steps: [
        step(1, placed, 'prepared', 'verified'),
        step(2, held, 'recovery', 'verified'),
        step(3, placed, 'official', 'verified'),
        step(4, held, 'shelf', 'sent'),
      ],
    });
    expect(row(shown, 1)).toContain(UNKNOWN);
    expect(row(shown, 1)).not.toContain('ops/1/');
    expect(row(shown, 0)).not.toContain(UNKNOWN);
    expect(shown.text()).not.toContain('旧片安全地留在暂存区');
    expect(shown.get('[data-testid="op-write-lost"]').text()).not.toContain(
      '每个文件的位置列在下面'
    );
    // The new video is verified and has no write under way.
    expect(shown.get('[data-testid="op-playable"]').text()).toContain(
      '账本已核实新版本在正式位置'
    );
  });

  it('claims no place for the old video when its next write back was not noted', () => {
    const shown = card({
      stop: makeStop(4),
      rolling_back: true,
      steps: [
        step(1, prepared, 'prepared', 'verified'),
        step(2, held, 'recovery', 'verified'),
        step(3, prepared, 'official', 'failed'),
        step(4, held, 'official', 'sent', { compensates: 2 }),
      ],
    });
    expect(row(shown, 1)).toContain(UNKNOWN);
    expect(shown.text()).not.toContain('旧片安全地留在暂存区');
    const playable = shown.get('[data-testid="op-playable"]').text();
    expect(playable).toContain('有视频的位置还没有确认');
    expect(playable).not.toContain('季文件夹');
    expect(playable).not.toContain('暂存区');
  });

  it('claims no place for the new video, and keeps the old one in use', () => {
    const shown = card({
      stop: makeStop(1),
      in_recovery: [],
      steps: [
        step(1, at(incoming, 'D000020'), 'prepared', 'sent'),
        step(
          2,
          at({ ...old, placement: 'official' }, 'D000008'),
          'recovery',
          'pending'
        ),
      ],
    });
    expect(row(shown, 0)).toContain(UNKNOWN);
    expect(row(shown, 1)).toContain('和账本最后核实的位置相同');
    expect(shown.get('[data-testid="op-playable"]').text()).toContain(
      '现用视频仍在正式位置'
    );
  });

  it('does not say whether the episode plays from where the new video was last read', () => {
    const shown = card({
      stop: makeStop(3),
      steps: [
        step(1, prepared, 'prepared', 'verified'),
        step(2, held, 'recovery', 'verified'),
        step(3, prepared, 'official', 'sent'),
      ],
    });
    expect(row(shown, 0)).toContain(UNKNOWN);
    expect(shown.get('[data-testid="op-playable"]').text()).toContain(
      '有视频的位置还没有确认'
    );
    // Nothing of the old video is under way: it is where it was verified.
    expect(shown.text()).toContain('旧片安全地留在暂存区');
  });

  it('claims no place for the new video on its way back to the inbox', () => {
    const shown = card({
      stop: makeStop(4),
      rolling_back: true,
      steps: [
        step(1, prepared, 'prepared', 'verified'),
        step(2, held, 'recovery', 'verified'),
        step(3, prepared, 'official', 'failed'),
        step(4, prepared, 'inbox', 'sent', { compensates: 1 }),
        step(5, held, 'official', 'pending', { compensates: 2 }),
      ],
    });
    expect(row(shown, 0)).toContain(UNKNOWN);
    expect(shown.get('[data-testid="op-playable"]').text()).toContain(
      '有视频的位置还没有确认'
    );
    // The old video's way back was not sent: it is where it was verified.
    expect(shown.text()).toContain('旧片安全地留在暂存区');
  });

  it('keeps the verified place of a file whose step was never sent', () => {
    const shown = card({
      stop: makeStop(4),
      placed: true,
      steps: [
        step(2, held, 'recovery', 'verified'),
        step(3, placed, 'official', 'verified'),
        step(4, held, 'shelf', 'pending'),
      ],
    });
    expect(row(shown, 0)).toContain('和账本最后核实的位置相同（旧片暂存区）');
    expect(shown.text()).toContain('旧片安全地留在暂存区');
    expect(shown.text()).toContain('每个文件的位置列在下面');
    expect(shown.text()).not.toContain(UNKNOWN);
  });
});

describe('an old video read outside the holding folder', () => {
  const stop = (facts: WaitingOp['stop'], file = old) =>
    mount(LedgerOpCard, {
      global: { plugins: [useMyI18n().i18n] },
      props: {
        op: seasonStop({
          error_code: 'file_lost',
          stop: facts,
          recovery_folder_id: 'D000030',
          steps: seasonStop().steps.map((s) =>
            s.seq === 2 ? { ...s, file } : s
          ),
        }),
      },
    }).text();

  it('is not said to be there when the last read found it in the trash', () => {
    const card = stop(makeStop(2, { dead_read: 'trashed' }));
    expect(card).not.toContain('旧片安全地留在暂存区');
    expect(card).not.toContain('旧片在暂存区，没有被删除');
    expect(card).toContain('旧片最后读到的位置');
  });

  it('is said to be there when the last read found it there', () => {
    const card = stop(makeStop(3), {
      ...old,
      seen_parent_id: 'D000030',
    });
    expect(card).toContain('旧片安全地留在暂存区');
    expect(card).toContain('旧片在暂存区，没有被删除');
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
      purpose: 'relocate',
      error_code: 'name_taken',
      stop: makeStop(2),
      name_taken: 'Show S02E03.mkv',
      in_recovery: [],
      steps: [
        {
          seq: 1,
          action: 'move',
          state: 'failed',
          required: true,
          detail: null,
          open_write: null,
          from_parent_id: null,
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

  it('says of a moved Season folder only what this operation can answer', () => {
    const reasonOf = (op: WaitingOp) =>
      mount(LedgerOpCard, {
        global: { plugins: [useMyI18n().i18n] },
        props: { op },
      })
        .get('[data-testid="op-reason"]')
        .text();
    const error_code = 'destination_moved';
    const move = reasonOf(relocateStop({ error_code }));
    const place = reasonOf(
      seasonStop({ purpose: 'place', error_code, actions: ['retry'] })
    );
    expect(move).toContain('把文件搬回原处');
    expect(place).toContain('请把文件夹放回原处，再按“重试”');
    expect(place).not.toContain('搬回');
  });
});

describe('a write no read could prove before the stop', () => {
  beforeEach(() => setActivePinia(createPinia()));

  it.each([
    ['earlier_build', true],
    ['proof_lost', false],
    [null, false],
  ] as const)(
    'blames an earlier build only for a write of it (%s)',
    (unprovable, said) => {
      const card = mount(LedgerOpCard, {
        global: { plugins: [useMyI18n().i18n] },
        props: {
          op: seasonStop({
            error_code: 'write_unconfirmed',
            stop: makeStop(3, { unprovable }),
            actions: ['retry'],
          }),
        },
      });
      const headline = card.get('[data-testid="unconfirmed-headline"]').text();
      expect(headline.includes('这是旧版程序留下的记录')).toBe(said);
    }
  );
});
