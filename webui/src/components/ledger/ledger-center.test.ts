// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeFile,
  makeLegacySwap,
  makeOverview,
  makeStoppedRestore,
  makeUnconfirmedOp,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  BatchReply,
  LedgerAttention,
  LedgerDecision,
  LedgerEpisode,
  LegacySwap,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;
const say = (key: string) => useMyI18n().i18n.global.t(key);

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(),
    decide: vi.fn(),
    answer: vi.fn(),
    assignEpisode: vi.fn(),
    probeSwap: vi.fn(),
    restoreSwap: vi.fn(),
  },
}));
vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(async () => []),
    listRenameConflicts: vi.fn(async () => []),
    listLeftFiles: vi.fn(async () => []),
    listSwaps: vi.fn(async () => []),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

const api = vi.mocked(apiLedger);

function serve(
  episodes: LedgerEpisode[],
  attention: Partial<LedgerAttention> = {},
  swaps: LegacySwap[] = []
) {
  api.overview.mockResolvedValue(makeOverview(episodes));
  api.attention.mockResolvedValue(makeAttention(attention));
  api.legacySwaps.mockResolvedValue(swaps);
}

async function open() {
  const wrapper = mount(LedgerCenter, {
    attachTo: document.body,
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbPopup: PopupStub },
    },
  });
  await flushPromises();
  return wrapper;
}

type Page = Awaited<ReturnType<typeof open>>;

async function go(wrapper: Page, tab: 'attention' | 'history') {
  await wrapper.get(`[data-testid="tab-${tab}"]`).trigger('click');
}

async function click(wrapper: Page, testid: string) {
  await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
  await flushPromises();
}

/** Apply the batch, confirming it when it asks. */
async function apply(wrapper: Page) {
  await click(wrapper, 'ledger-batch-apply');
  if (wrapper.find('[data-testid="ledger-confirm-send"]').exists()) {
    await click(wrapper, 'ledger-confirm-send');
  }
}

function answered(...replies: LedgerDecision[]): BatchReply {
  return {
    results: replies.map((r) => ({ ...r, http_status: r.status ? 200 : 422 })),
    summary: {} as BatchReply['summary'],
  };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('ledger version center', () => {
  it('sends several episodes at once and reports each answer', async () => {
    serve([makeEpisode(1), makeEpisode(2), makeEpisode(3)]);
    api.decide.mockResolvedValue({
      results: [
        { ...makeDecision({ slot_id: 1 }), http_status: 200 },
        {
          ...makeDecision({ slot_id: 2, result: 'waiting' }),
          http_status: 202,
        },
        {
          ...makeDecision({
            slot_id: 3,
            status: false,
            result: 'conflict',
            code: 'version_conflict',
          }),
          http_status: 409,
        },
      ],
      summary: {
        done: 1,
        waiting: 1,
        conflict: 1,
        kept: 0,
        needs_owner: 0,
        rolled_back: 0,
        refused: 0,
      },
    });
    const wrapper = await open();

    await click(wrapper, 'bulk-replace');
    expect(wrapper.get('[data-testid="ledger-batch-bar"]').text()).toContain(
      '已选 3 项'
    );
    await click(wrapper, 'ledger-batch-apply');
    expect(api.decide).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="swap-risk"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="swap-subtitles"]').text()).toBe(
      '账本没有记录的旧外挂字幕会原地留在季文件夹，不会被搬走或删除。播放器可能仍会选用它们。旧字幕和新字幕同名时，新字幕放不进去，会列在「需要处理」。'
    );
    await click(wrapper, 'ledger-confirm-send');

    expect(api.decide).toHaveBeenCalledTimes(1);
    expect(api.decide.mock.calls[0][0]).toEqual(
      [1, 2, 3].map((slot) => ({
        slot_id: slot,
        member_id: 200 + slot,
        action: 'replace',
        shown_slot_version: 2,
      }))
    );
    const results = wrapper.get('[data-testid="ledger-results"]').text();
    expect(results).toContain('送出 3 项：完成或保留 1 项，其余 2 项');
    expect(wrapper.get('[data-testid="result-2:202"]').text()).toContain(
      '等待中'
    );
    expect(wrapper.get('[data-testid="result-3:203"]').text()).toContain(
      '没有执行'
    );
    expect(wrapper.find('[data-testid="ledger-batch-bar"]').exists()).toBe(
      false
    );
  });

  it('sends keeping the current videos without a second look', async () => {
    serve([makeEpisode(1), makeEpisode(2)]);
    api.decide.mockResolvedValue({
      results: [1, 2].map((slot) => ({
        ...makeDecision({ slot_id: slot, action: 'keep', result: 'kept' }),
        http_status: 200,
      })),
      summary: {
        done: 0,
        waiting: 0,
        conflict: 0,
        kept: 2,
        needs_owner: 0,
        rolled_back: 0,
        refused: 0,
      },
    });
    const wrapper = await open();

    await click(wrapper, 'bulk-keep');
    await click(wrapper, 'ledger-batch-apply');

    expect(api.decide.mock.calls[0][0].map((item) => item.action)).toEqual([
      'keep',
      'keep',
    ]);
    expect(wrapper.get('[data-testid="ledger-results"]').text()).toContain(
      '全部完成或保留'
    );
  });

  it('drops a pick when the episode changed under it', async () => {
    serve([makeEpisode(1)]);
    const wrapper = await open();
    await click(wrapper, 'bulk-replace');

    serve([makeEpisode(1, { slot_version: 3 })]);
    await click(wrapper, 'ledger-refresh');

    expect(wrapper.find('[data-testid="ledger-batch-bar"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="dropped"]').exists()).toBe(true);
  });

  it('offers nothing but a re-read for an unconfirmed write, sent by the batch', async () => {
    const op = makeUnconfirmedOp(4);
    serve([makeEpisode(4, { busy: true, op_id: 23 })], { ops: [op] });
    api.answer.mockResolvedValue(
      answered(
        makeDecision({
          status: true,
          action: 'retry',
          result: 'needs_owner',
          code: 'write_unconfirmed',
        })
      )
    );
    const wrapper = await open();
    await go(wrapper, 'attention');

    const card = wrapper.get('[data-testid="op-23"]');
    expect(card.find('[data-testid="op-put-back"]').exists()).toBe(false);
    expect(card.find('[data-testid="op-discard"]').exists()).toBe(false);
    expect(card.get('[data-testid="unconfirmed-advice"]').text()).toContain(
      '保持原位'
    );
    expect(card.get('[data-testid="op-playable"]').text()).toContain(
      '无法确认'
    );
    expect(card.text()).not.toMatch(/请(你)?手动|可以删除|已丢失/);

    await click(wrapper, 'op-retry');
    expect(api.answer).not.toHaveBeenCalled();
    await apply(wrapper);

    expect(api.answer).toHaveBeenCalledWith([
      { kind: 'op', id: 23, action: 'retry' },
    ]);
    expect(wrapper.get('[data-testid="ledger-results"]').text()).toContain(
      say('ledger.reply.still_unconfirmed')
    );
  });

  it('reads nothing while the batch is being answered, so the card stays', async () => {
    serve([makeEpisode(4, { busy: true, op_id: 23 })], {
      ops: [makeUnconfirmedOp(4)],
    });
    let answer: (reply: BatchReply) => void = () => undefined;
    api.answer.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      })
    );
    const wrapper = await open();
    await go(wrapper, 'attention');
    await click(wrapper, 'op-retry');
    await apply(wrapper);

    expect(
      wrapper.get('[data-testid="ledger-refresh"]').attributes('disabled')
    ).toBeDefined();
    expect(wrapper.find('[data-testid="op-23"]').exists()).toBe(true);

    serve([makeEpisode(4, { busy: true, op_id: 23 })]);
    answer(answered(makeDecision({ action: 'retry', result: 'done' })));
    await flushPromises();

    expect(wrapper.find('[data-testid="op-23"]').exists()).toBe(false);
  });

  it.each(['write_in_flight', 'cannot_roll_back'])(
    'explains a rollback answered 422 %s',
    async (code) => {
      const op = {
        ...makeUnconfirmedOp(4),
        error_code: 'name_taken',
        actions: ['retry' as const, 'rollback' as const],
      };
      serve([makeEpisode(4, { busy: true, op_id: 23 })], { ops: [op] });
      api.answer.mockResolvedValue(
        answered(
          makeDecision({
            status: false,
            action: 'rollback',
            result: 'refused',
            code,
          })
        )
      );
      const wrapper = await open();
      await go(wrapper, 'attention');
      await click(wrapper, 'op-put-back');
      await apply(wrapper);

      const reply = wrapper.get('[data-testid="ledger-results"]').text();
      expect(reply).toContain(say(`ledger.code.${code}`));
      expect(reply).not.toContain('未识别');
    }
  );

  it('does not offer a second restore while one is stopped', async () => {
    const op = makeStoppedRestore(27, 2);
    const swap = makeLegacySwap(2, 27);
    serve(
      [makeEpisode(27, { busy: true, op_id: 31, awaiting: [] })],
      { ops: [op], legacy_swaps: [swap] },
      [swap]
    );
    const wrapper = await open();
    await go(wrapper, 'history');

    const card = wrapper.get('[data-testid="legacy-swap-2"]');
    expect(card.find('[data-testid="swap-probe"]').exists()).toBe(false);
    expect(card.find('[data-testid="swap-restore"]').exists()).toBe(false);
    expect(card.get('[data-testid="restore-pending"]').text()).toContain(
      '不能再开一次'
    );
  });

  it('says why a restore was answered 409 op_in_flight', async () => {
    const swap = makeLegacySwap(1, 25);
    serve([makeEpisode(25, { awaiting: [] })], { legacy_swaps: [swap] }, [
      swap,
    ]);
    api.probeSwap.mockResolvedValue({
      swap_id: 1,
      safe: true,
      reason: '',
      retired_file_id: 'F000241',
      retired_seen: 'trashed',
      retired_parent_id: null,
      retired_name: null,
      season_folder_id: 'SEASON',
      official_name: 'Re 从零开始 S01E03',
      restore_name: 'Re 从零开始 S01E03.mkv',
      holders: [],
    });
    api.restoreSwap.mockResolvedValue(
      makeDecision({
        status: false,
        action: 'restore_legacy_swap',
        result: 'conflict',
        code: 'op_in_flight',
      })
    );
    const wrapper = await open();
    await go(wrapper, 'history');
    await click(wrapper, 'swap-probe');
    await click(wrapper, 'swap-restore');

    const reply = wrapper.get('[data-testid="item-reply"]').text();
    expect(reply).toContain('没有执行');
    expect(reply).not.toContain('未识别');
  });

  it('points at the subtitle left behind by a finished video', async () => {
    serve([makeEpisode(1)], {
      subtitles: [
        {
          slot_id: 1,
          episode_key: 'E01',
          official_name: '迷宫饭 S01E01',
          files: [
            {
              ...makeFile({ file_ref: 49, kind: 'subtitle' }),
              code: 'write_refused',
              detail: null,
              blocked_by: null,
            },
          ],
          actions: ['retry_subtitles'],
        },
      ],
    });
    api.decide.mockResolvedValue({
      results: [{ ...makeDecision({ slot_id: 1 }), http_status: 200 }],
      summary: {
        done: 1,
        waiting: 0,
        conflict: 0,
        kept: 0,
        needs_owner: 0,
        rolled_back: 0,
        refused: 0,
      },
    });
    const wrapper = await open();
    await click(wrapper, 'bulk-replace');
    await click(wrapper, 'ledger-batch-apply');
    await click(wrapper, 'ledger-confirm-send');

    expect(wrapper.get('[data-testid="result-1:201"]').text()).toContain(
      '有字幕没放好'
    );
    await click(wrapper, 'results-attention');
    expect(wrapper.find('[data-testid="retry-subtitles"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="subtitle-reason"]').text()).toBe(
      'PikPak 明确拒绝了这次更改。'
    );
  });
});

describe('what the swap confirmation says about old subtitles', () => {
  async function confirmOne(
    wrapper: Page,
    member: number,
    pick: 'replace' | 'reject'
  ) {
    await wrapper
      .get(`[data-testid="awaiting-${member}"] [data-testid="pick-${pick}"]`)
      .trigger('click');
    await click(wrapper, 'ledger-batch-apply');
    return wrapper.get('[data-testid="ledger-confirm"]');
  }

  it('says it for one episode swapped from its card', async () => {
    serve([makeEpisode(1)]);
    const { default: LedgerCardPanel } =
      await import('./ledger-card-panel.vue');
    const wrapper = mount(LedgerCardPanel, {
      attachTo: document.body,
      props: { bangumiId: 1 },
      global: {
        plugins: [useMyI18n().i18n],
        stubs: { AbPopup: PopupStub },
      },
    });
    await flushPromises();
    const confirm = await confirmOne(wrapper, 201, 'replace');
    expect(confirm.get('[data-testid="swap-subtitles"]').text()).toContain(
      '账本没有记录的旧外挂字幕会原地留在季文件夹'
    );
    expect(api.decide).not.toHaveBeenCalled();
  });

  it('leaves it out when no pick swaps a video', async () => {
    serve([makeEpisode(1)]);
    const wrapper = await open();
    const confirm = await confirmOne(wrapper, 201, 'reject');
    expect(confirm.find('[data-testid="swap-risk"]').exists()).toBe(false);
    expect(confirm.find('[data-testid="swap-subtitles"]').exists()).toBe(false);
  });
});
