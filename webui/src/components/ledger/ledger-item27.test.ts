// @vitest-environment jsdom
/**
 * Item 27: one selection and one Apply for every standard answer of the
 * version center, whether one item or many; a stopped PLACE on a taken name
 * explains itself and offers to keep the existing file; an episode with no
 * official video offers "Place this", never a disabled dead end.
 */
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeNameTakenOp,
  makeOverview,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  BatchReply,
  LedgerAttention,
  LedgerDecision,
  LedgerEpisode,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;
const say = (key: string, values: Record<string, unknown> = {}) =>
  useMyI18n().i18n.global.t(key, values);

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(async () => []),
    decide: vi.fn(),
    answer: vi.fn(),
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
  attention: Partial<LedgerAttention> = {}
) {
  api.overview.mockResolvedValue(makeOverview(episodes));
  api.attention.mockResolvedValue(makeAttention(attention));
}

function replies(...decisions: LedgerDecision[]): BatchReply {
  return {
    results: decisions.map((d) => ({ ...d, http_status: 200 })),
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

async function click(wrapper: Page, selector: string) {
  await wrapper.get(selector).trigger('click');
  await flushPromises();
}

async function apply(wrapper: Page) {
  await click(wrapper, '[data-testid="ledger-batch-apply"]');
  await click(wrapper, '[data-testid="ledger-confirm-send"]');
}

/** An episode whose official video's release was deleted (prod slot 923). */
function orphaned(slotId: number) {
  return makeEpisode(slotId, { active: null, legacy_without_file_id: false });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('an episode with no official video', () => {
  it('offers Place this instead of a disabled Replace, with plain words', async () => {
    serve([orphaned(10)]);
    const wrapper = await open();

    const card = wrapper.get('[data-testid="episode-10"]');
    expect(card.find('[data-testid="pick-replace"]').exists()).toBe(false);
    const place = card.get('[data-testid="pick-place"]');
    expect(place.attributes('disabled')).toBeUndefined();
    expect(card.get('[data-testid="official-note"]').text()).toBe(
      say('ledger.official_note.none')
    );
    expect(card.text()).not.toContain('暂时不能换版');
  });

  it('places one or many episodes in one batch, with Fill all', async () => {
    serve([orphaned(10), orphaned(11)]);
    api.decide.mockResolvedValue(
      replies(
        makeDecision({ action: 'place', slot_id: 10 }),
        makeDecision({ action: 'place', slot_id: 11 })
      )
    );
    const wrapper = await open();

    await click(wrapper, '[data-testid="bulk-fill"]');
    await click(wrapper, '[data-testid="ledger-batch-apply"]');
    expect(wrapper.get('[data-testid="ledger-confirm"]').text()).toContain(
      '迷宫饭 S01E10'
    );
    await click(wrapper, '[data-testid="ledger-confirm-send"]');

    expect(api.decide).toHaveBeenCalledOnce();
    expect(
      api.decide.mock.calls[0][0].map((i) => [i.slot_id, i.action])
    ).toEqual([
      [10, 'place'],
      [11, 'place'],
    ]);
  });
});

describe('a PLACE stopped because a file already has the name', () => {
  it('says so in plain words and keeps the IDs in the diagnostics', async () => {
    const op = makeNameTakenOp(24, 2);
    serve([makeEpisode(2, { busy: true, op_id: 24, awaiting: [] })], {
      ops: [op],
    });
    const wrapper = await open();
    await click(wrapper, '[data-testid="tab-attention"]');

    const card = wrapper.get('[data-testid="op-24"]');
    const story = card.get('[data-testid="op-name-taken"]').text();
    expect(story).toContain(
      say('ledger.op.name_taken.title', { name: op.name_taken })
    );
    expect(story).toContain(say('ledger.op.name_taken.body'));
    expect(story).not.toContain('VP');
    expect(card.get('[data-testid="op-discard"]').text()).toBe(
      say('ledger.op.discard')
    );
    expect(card.get('details').text()).toContain('VPtheirs24');
  });

  it('keeps the existing files for every name conflict in one Apply', async () => {
    const ops = [24, 25, 26].map((id, i) => makeNameTakenOp(id, i + 2));
    serve(
      [2, 3, 4].map((slot, i) =>
        makeEpisode(slot, { busy: true, op_id: 24 + i, awaiting: [] })
      ),
      { ops }
    );
    api.answer.mockResolvedValue(
      replies(
        ...ops.map((op) => makeDecision({ action: 'discard', op_id: op.op_id }))
      )
    );
    const wrapper = await open();
    await click(wrapper, '[data-testid="tab-attention"]');

    await click(wrapper, '[data-testid="bulk-discard"]');
    for (const op of ops) {
      expect(
        wrapper
          .get(`[data-testid="op-${op.op_id}"] [data-testid="op-discard"]`)
          .attributes('aria-pressed')
      ).toBe('true');
    }
    await apply(wrapper);

    expect(api.answer).toHaveBeenCalledOnce();
    expect(api.answer).toHaveBeenCalledWith(
      ops.map((op) => ({ kind: 'op', id: op.op_id, action: 'discard' }))
    );
  });

  it('sends one card picked on its own the same way', async () => {
    const op = makeNameTakenOp(24, 2);
    serve([makeEpisode(2, { busy: true, op_id: 24, awaiting: [] })], {
      ops: [op],
    });
    api.answer.mockResolvedValue(replies(makeDecision({ action: 'retry' })));
    const wrapper = await open();
    await click(wrapper, '[data-testid="tab-attention"]');

    await click(wrapper, '[data-testid="op-retry"]');
    expect(api.answer).not.toHaveBeenCalled();
    await click(wrapper, '[data-testid="ledger-batch-apply"]');
    const asked = wrapper.get('[data-testid="ledger-confirm"]').text();
    expect(asked).toContain(op.steps[0].file.source_rel_path);
    expect(asked).not.toContain(op.name_taken);
    await click(wrapper, '[data-testid="ledger-confirm-send"]');

    expect(api.answer).toHaveBeenCalledWith([
      { kind: 'op', id: 24, action: 'retry' },
    ]);
  });
});

describe('one Apply for both tabs', () => {
  it('sends the episode picks and the Needs you answers together', async () => {
    const op = makeNameTakenOp(24, 2);
    serve(
      [makeEpisode(1), makeEpisode(2, { busy: true, op_id: 24, awaiting: [] })],
      {
        ops: [op],
      }
    );
    api.decide.mockResolvedValue(
      replies(makeDecision({ action: 'replace', slot_id: 1 }))
    );
    api.answer.mockResolvedValue(
      replies(makeDecision({ action: 'discard', op_id: 24 }))
    );
    const wrapper = await open();

    await click(
      wrapper,
      '[data-testid="episode-1"] [data-testid="pick-replace"]'
    );
    await click(wrapper, '[data-testid="tab-attention"]');
    await click(wrapper, '[data-testid="op-discard"]');
    expect(wrapper.get('[data-testid="ledger-batch-bar"]').text()).toContain(
      '2'
    );
    await apply(wrapper);

    expect(api.decide).toHaveBeenCalledOnce();
    expect(api.answer).toHaveBeenCalledOnce();
    const results = wrapper.get('[data-testid="ledger-results"]').text();
    expect(results).toContain(say('ledger.action.replace'));
    expect(results).toContain(say('ledger.action.discard'));
  });
});
