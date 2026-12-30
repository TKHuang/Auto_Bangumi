// @vitest-environment jsdom
/**
 * Item 25 (prod ab1e9695): nothing in New or Needs you is a dead end.
 * 令和 E01: the uncensored cut plays and its TV cut, from the same download,
 * still waited as "new". 令和 E08: the old video was gone and Needs you only
 * offered "Look again". Swap #1 failed and was superseded, yet stayed.
 */
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import rawFixture from './missing-current-fixture.json?raw';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeFile,
  makeLedgerMember,
  makeLegacySwap,
  makeOverview,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  BatchReply,
  LedgerAttention,
  LedgerDecision,
  LedgerEpisode,
  LedgerOverview,
  LegacySwap,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(),
    decide: vi.fn(),
    auditLegacy: vi.fn(),
    probeSwap: vi.fn(),
    restoreSwap: vi.fn(),
    dismissSwap: vi.fn(),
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

/** One decision answered by the batch, as `POST /ledger/decisions` does. */
function batch(reply: LedgerDecision): BatchReply {
  return {
    results: [{ ...reply, http_status: 200 }],
    summary: {} as BatchReply['summary'],
  };
}

async function open() {
  const wrapper = mount(LedgerCenter, {
    attachTo: document.body,
    global: { plugins: [useMyI18n().i18n], stubs: { AbPopup: PopupStub } },
  });
  await flushPromises();
  return wrapper;
}

type Page = Awaited<ReturnType<typeof open>>;

async function click(wrapper: Page, testid: string) {
  await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
  await flushPromises();
}

/** 令和 E01 after its fill: the uncensored cut plays, the TV cut waits. */
function extraCutEpisode(slotId: number): LedgerEpisode {
  return makeEpisode(slotId, {
    active: makeLedgerMember(100 + slotId, {
      disposition: 'kept',
      file_state: 'ready',
      is_active: true,
      edition_kind: 'uncensored',
      file: makeFile({
        file_ref: 100 + slotId,
        file_id: `A${slotId}`,
        name: `令和 S01E0${slotId}.mkv`,
        attempt_id: 7,
      }),
    }),
    awaiting: [
      makeLedgerMember(200 + slotId, {
        edition_kind: 'tv',
        extra_cut: true,
        file: makeFile({
          file_ref: 200 + slotId,
          file_id: `T${slotId}`,
          name: `令和 - 0${slotId} [TV Ver].mkv`,
          placement: 'inbox',
          seen_parent_id: 'INBOX',
          attempt_id: 7,
        }),
      }),
    ],
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  api.legacySwaps.mockResolvedValue([]);
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('an extra cut of an episode that already plays', () => {
  it('says so and leaves New with one shelve', async () => {
    const episode = extraCutEpisode(1);
    api.overview.mockResolvedValue(makeOverview([episode]));
    api.attention.mockResolvedValue(makeAttention());
    api.decide.mockResolvedValue({
      results: [
        {
          ...makeDecision({ action: 'shelve', member_id: 201 }),
          http_status: 200,
        },
      ],
      summary: {
        done: 1,
        kept: 0,
        waiting: 0,
        needs_owner: 0,
        rolled_back: 0,
        conflict: 0,
        refused: 0,
      },
    });
    const wrapper = await open();

    const row = wrapper.get('[data-testid="awaiting-201"]');
    expect(row.text()).toContain('另一个版本');
    expect(row.text()).not.toContain('新版本');
    expect(row.get('[data-testid="extra-cut-note"]').text()).toContain(
      '这一集已经有视频在用：令和 S01E01.mkv'
    );
    const shelve = row.get('[data-testid="pick-shelve"]');
    expect(shelve.text()).toBe('收进 .versions');
    expect(shelve.attributes('disabled')).toBeUndefined();

    await shelve.trigger('click');
    expect(wrapper.get('[data-testid="pick-summary"]').text()).toContain(
      '收进 .versions/：令和 - 01 [TV Ver].mkv。现用的 令和 S01E01.mkv 不变。'
    );
    await click(wrapper, 'ledger-batch-apply');
    expect(wrapper.find('[data-testid="swap-risk"]').exists()).toBe(false);
    await click(wrapper, 'ledger-confirm-send');

    expect(api.decide).toHaveBeenCalledWith([
      { slot_id: 1, member_id: 201, action: 'shelve', shown_slot_version: 2 },
    ]);
  });

  it('is shelved in bulk and never swapped in by "replace all"', async () => {
    api.overview.mockResolvedValue(
      makeOverview([extraCutEpisode(1), extraCutEpisode(2), makeEpisode(3)])
    );
    api.attention.mockResolvedValue(makeAttention());
    const wrapper = await open();

    expect(wrapper.get('[data-testid="bulk-shelve"]').text()).toContain('2');
    await click(wrapper, 'bulk-replace');
    expect(wrapper.get('[data-testid="ledger-batch-bar"]').text()).toContain(
      '换版 1'
    );
    await click(wrapper, 'ledger-batch-clear');
    await click(wrapper, 'bulk-shelve');
    expect(wrapper.get('[data-testid="ledger-batch-bar"]').text()).toContain(
      '收进 2'
    );
  });
});

describe('an old episode whose video is gone, under Needs you', () => {
  function read() {
    const parsed: { overview: LedgerOverview; attention: LedgerAttention } =
      JSON.parse(rawFixture);
    return parsed;
  }

  it('offers fill, reject and keep right there, with Look again only beside them', async () => {
    const { overview, attention } = read();
    api.overview.mockResolvedValue(overview);
    api.attention.mockResolvedValue(attention);
    const slot = overview.shows[0].episodes[0];
    const wrapper = await open();
    await click(wrapper, 'tab-attention');

    const card = wrapper.get(`[data-testid="legacy-todo-${slot.slot_id}"]`);
    expect(card.get('[data-testid="what-now-fill"]').text()).toContain(
      '旧视频在 PikPak 里已经找不到了'
    );
    expect(card.text()).toContain('Show');
    for (const member of slot.awaiting) {
      const row = card.get(`[data-testid="awaiting-${member.member_id}"]`);
      for (const action of ['pick-fill', 'pick-reject']) {
        expect(
          row.get(`[data-testid="${action}"]`).attributes('disabled')
        ).toBeUndefined();
      }
    }
    expect(
      card.get('[data-testid="keep-current"]').attributes('disabled')
    ).toBeUndefined();
    expect(card.get('[data-testid="legacy-audit"]').classes()).toContain(
      'vs-btn--ghost'
    );

    const [, uncensored] = slot.awaiting;
    const row = card.get(`[data-testid="awaiting-${uncensored.member_id}"]`);
    await row.get('[data-testid="pick-fill"]').trigger('click');
    api.decide.mockResolvedValue(
      batch(
        makeDecision({
          action: 'fill',
          slot_id: slot.slot_id,
          member_id: uncensored.member_id,
          followups: [
            makeDecision({
              action: 'shelve',
              slot_id: slot.slot_id,
              member_id: slot.awaiting[0].member_id,
            }),
          ],
        })
      )
    );
    await click(wrapper, 'ledger-batch-apply');
    await click(wrapper, 'ledger-confirm-send');

    expect(api.decide).toHaveBeenCalledOnce();
    expect(api.decide.mock.calls[0][0][0].action).toBe('fill');
    expect(wrapper.text()).toContain(
      '已补上。同一个下载里的其他版本已收进 .versions/。'
    );
  });

  it('says when an other cut could not be shelved and still waits', async () => {
    const { overview, attention } = read();
    api.overview.mockResolvedValue(overview);
    api.attention.mockResolvedValue(attention);
    const slot = overview.shows[0].episodes[0];
    const wrapper = await open();
    await click(wrapper, 'tab-attention');
    const [tv, uncensored] = slot.awaiting;
    const row = wrapper.get(`[data-testid="awaiting-${uncensored.member_id}"]`);
    await row.get('[data-testid="pick-fill"]').trigger('click');
    api.decide.mockResolvedValue(
      batch(
        makeDecision({
          action: 'fill',
          member_id: uncensored.member_id,
          followups: [
            makeDecision({
              action: 'shelve',
              result: 'waiting',
              code: 'listing_incomplete',
              member_id: tv.member_id,
            }),
          ],
        })
      )
    );
    await click(wrapper, 'ledger-batch-apply');
    await click(wrapper, 'ledger-confirm-send');

    expect(wrapper.text()).toContain('有 1 个其他版本现在没能收进 .versions/');
  });

  it('keeps the old record over both cuts in one send', async () => {
    const { overview, attention } = read();
    api.overview.mockResolvedValue(overview);
    api.attention.mockResolvedValue(attention);
    const slot = overview.shows[0].episodes[0];
    api.decide.mockResolvedValue({ results: [], summary: {} as never });
    const wrapper = await open();
    await click(wrapper, 'tab-attention');

    await click(wrapper, 'keep-current');
    await click(wrapper, 'ledger-batch-apply');

    expect(api.decide.mock.calls[0][0]).toEqual(
      slot.awaiting.map((m) => ({
        slot_id: slot.slot_id,
        member_id: m.member_id,
        action: 'keep',
        shown_slot_version: slot.slot_version,
      }))
    );
  });
});

describe('an old swap', () => {
  function serveSwaps(leftovers: LegacySwap[], history: LegacySwap[]) {
    api.overview.mockResolvedValue(makeOverview([]));
    api.attention.mockResolvedValue(
      makeAttention({ legacy_swaps: leftovers, count: leftovers.length })
    );
    api.legacySwaps.mockResolvedValue(history);
  }

  it('can be left as it is after one more look', async () => {
    const swap = makeLegacySwap(1, 191, {
      actions: ['probe', 'restore', 'dismiss'],
    });
    serveSwaps([swap], [swap]);
    api.dismissSwap.mockResolvedValue(
      makeDecision({ action: 'dismiss_legacy_swap', op_id: null })
    );
    const wrapper = await open();
    await click(wrapper, 'tab-attention');

    const card = wrapper.get('[data-testid="legacy-swap-1"]');
    expect(card.text()).toContain('「检查能否还原」只读取旧视频能不能拿回来');
    await click(wrapper, 'swap-dismiss');
    expect(api.dismissSwap).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid="swap-dismiss-asking"]').text()).toContain(
      'PikPak 里不会移动或删除任何文件'
    );
    await click(wrapper, 'swap-dismiss-confirm');

    expect(api.dismissSwap).toHaveBeenCalledWith(1);
  });

  it('superseded by a later switch shows as settled in History only', async () => {
    const settled = makeLegacySwap(1, 191, {
      leftover: false,
      actions: [],
      superseded_by: 'later_swap_done:4',
    });
    serveSwaps([], [settled]);
    const wrapper = await open();
    await click(wrapper, 'tab-attention');
    expect(wrapper.find('[data-testid="legacy-swap-1"]').exists()).toBe(false);

    await click(wrapper, 'tab-history');
    const card = wrapper.get('[data-testid="legacy-swap-1"]');
    expect(card.get('[data-testid="swap-superseded"]').text()).toContain(
      '之后的换版已经完成'
    );
    expect(card.text()).toContain('已解决');
    expect(card.find('[data-testid="swap-probe"]').exists()).toBe(false);
  });
});
