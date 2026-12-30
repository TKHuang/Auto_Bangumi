// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import LedgerOpCard from './ledger-op-card.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeOverview,
  makeRejected,
  makeStoppedRestore,
  makeStoppedTakeBack,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import { answerLines, wordsKey } from '@/utils/ledger';
import type { WaitingOp } from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(async () => []),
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

const api = vi.mocked(apiLedger);

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

function card(op: WaitingOp) {
  return mount(LedgerOpCard, {
    global: { plugins: [useMyI18n().i18n] },
    props: { op },
  });
}

/** Words of the restore of an old swap, which a take-back never says. */
const RESTORE_WORDS = /历史还原|旧片|旧换版|还原/;

describe('a stopped take-back on the op card', () => {
  it('says the release is still in the trash, the shelf is unchanged, and what retry does', () => {
    const view = card(makeStoppedTakeBack());

    expect(view.text()).toContain('拿回丢掉的版本');
    const note = view.get('[data-testid="op-take-back"]').text();
    expect(note).toContain('还在回收站里');
    expect(note).toContain('版本架上的这一集没有任何变化');
    expect(note).toContain('按「重试」会先读一遍');
    expect(view.get('[data-testid="op-name-taken"]').text()).toContain(
      '收件匣的下载文件夹'
    );
    expect(view.text()).not.toMatch(RESTORE_WORDS);
  });

  it('says the release is back in the inbox once it was read there', () => {
    const op = makeStoppedTakeBack({ error_code: 'ledger_write_lost' });
    op.steps[0] = {
      ...op.steps[0],
      state: 'verified',
      file: { ...op.steps[0].file, placement: 'inbox', seen: 'live' },
    };

    const view = card(op);

    expect(view.get('[data-testid="op-take-back"]').text()).toContain(
      '已经回到收件匣。'
    );
    expect(view.text()).not.toMatch(RESTORE_WORDS);
  });

  it('can be given up, in words of a take-back', async () => {
    const view = card(makeStoppedTakeBack({ actions: ['retry', 'discard'] }));

    const button = view.get('[data-testid="op-discard"]');
    expect(button.text()).toBe('放弃拿回');
    expect(view.get('[data-testid="op-give-up"]').text()).toContain(
      '这个版本留在回收站'
    );
    expect(view.text()).not.toContain('放弃这次下载');
    expect(view.text()).not.toMatch(RESTORE_WORDS);
    await button.trigger('click');
    expect(view.emitted('answer')).toEqual([['discard']]);
  });

  it('only reads an unconfirmed one again', () => {
    const view = card(
      makeStoppedTakeBack({
        error_code: 'write_unconfirmed',
        name_taken: null,
      })
    );

    expect(view.text()).toContain('这次拿回可能还在进行');
    expect(view.get('[data-testid="op-take-back"]').text()).toContain(
      '按「重新检查」'
    );
    expect(view.text()).not.toMatch(RESTORE_WORDS);
  });
});

describe('the words of a pick', () => {
  it.each([
    ['relocate', 'rollback', '把文件搬回原处'],
    ['replace', 'rollback', '放回旧片'],
    ['take_back', 'discard', '放弃拿回'],
    ['legacy_restore', 'discard', '放弃还原'],
    ['place', 'discard', '保留现有文件，放弃这次下载'],
  ] as const)('of a %s say what its %s does', (purpose, action, words) => {
    const { t } = useMyI18n();
    const [line] = answerLines(
      { 'op:31': { kind: 'op', id: 31, action } },
      makeAttention({ ops: [makeStoppedTakeBack({ purpose })] }),
      new Map()
    );
    expect(t(`ledger.action.${wordsKey(line)}`)).toBe(words);
  });
});

describe('a stopped restore of an old swap on the op card', () => {
  it('speaks of the restore, not of a take-back', () => {
    const view = card(makeStoppedRestore(27, 2));

    expect(view.text()).toContain('历史还原');
    expect(view.text()).toContain('这笔还原可能还在进行');
    expect(view.find('[data-testid="op-take-back"]').exists()).toBe(false);
  });
});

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

async function click(
  wrapper: Awaited<ReturnType<typeof open>>,
  testid: string
) {
  await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
  await flushPromises();
}

describe('moving a stopped relocate back', () => {
  it('confirms and reports the files, not an old release', async () => {
    const op = makeStoppedTakeBack({
      purpose: 'relocate',
      actions: ['retry', 'rollback'],
    });
    api.overview.mockResolvedValue(makeOverview([makeEpisode(27)]));
    api.attention.mockResolvedValue(makeAttention({ ops: [op] }));
    api.answer.mockResolvedValue({
      results: [
        {
          ...makeDecision({
            action: 'rollback',
            result: 'rolled_back',
            op_id: op.op_id,
          }),
          http_status: 200,
        },
      ],
      summary: {} as never,
    });
    const wrapper = await open();
    await click(wrapper, 'tab-attention');
    await click(wrapper, 'op-put-back');
    await click(wrapper, 'ledger-batch-apply');

    const confirm = wrapper.get('[data-testid="ledger-confirm-send"]');
    const asked = confirm.element.closest('section')!.textContent;
    expect(asked).toContain('把文件搬回原来的文件夹、改回原来的文件名');
    expect(asked).toContain('规则保留原来的标题');
    expect(asked).not.toContain('旧片');
    await click(wrapper, 'ledger-confirm-send');

    const results = wrapper.get('[data-testid="ledger-results"]').text();
    expect(results).toContain('已把文件搬回原处');
    expect(results).not.toMatch(/旧版|新版本/);
  });
});

describe('a rejected release whose download folder is gone', () => {
  it('is not offered back and says why', async () => {
    const gone = { ...makeRejected(301, false), folder_gone: true };
    api.overview.mockResolvedValue(
      makeOverview([makeEpisode(1, { awaiting: [], rejected: [gone] })])
    );
    api.attention.mockResolvedValue(makeAttention({}));
    const wrapper = await open();
    await click(wrapper, 'tab-shelf');

    const row = wrapper.get('[data-testid="rejected-301"]');
    expect(row.find('[data-testid="pick-take-back"]').exists()).toBe(false);
    expect(row.text()).toContain('文件夹已经清掉了');
  });
});
