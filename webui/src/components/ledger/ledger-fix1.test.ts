// @vitest-environment jsdom
import { KeepAlive, defineComponent, h, nextTick, onMounted, ref } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeLedgerMember,
  makeOverview,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import { useMessage } from '@/hooks/useMessage';
import type {
  LedgerAttention,
  LedgerEpisode,
  LedgerOverview,
  WaitingAttempt,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(),
    decide: vi.fn(),
    answer: vi.fn(),
    confirmFiles: vi.fn(),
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
const global = {
  plugins: [useMyI18n().i18n],
  stubs: { AbPopup: PopupStub },
};

function serve(
  episodes: LedgerEpisode[],
  attention: Partial<LedgerAttention> = {}
) {
  api.overview.mockResolvedValue(makeOverview(episodes));
  api.attention.mockResolvedValue(makeAttention(attention));
  api.legacySwaps.mockResolvedValue([]);
}

async function open() {
  const wrapper = mount(LedgerCenter, { attachTo: document.body, global });
  await flushPromises();
  return wrapper;
}

function attempt(overrides: Partial<WaitingAttempt> = {}): WaitingAttempt {
  return {
    attempt_id: 47,
    torrent_id: 9,
    torrent_name: '[A] 败犬女主太多了 - 03 [磁力]',
    bangumi_id: 1,
    state: 'inventorying',
    unwanted: false,
    problem: 'manifest_missing',
    message: '',
    duplicate_unverified: false,
    missing: [],
    foreign: [],
    downloading: [],
    lost: [],
    confirmable: true,
    assigned_episode: null,
    candidates: {
      fingerprint: 'fp-47',
      count: 2,
      total_size: 1536,
      files: [
        { path: '败犬 - 03/败犬女主太多了 - 03.mkv', size: 1024 },
        { path: '败犬 - 03/败犬女主太多了 - 03.ass', size: 512 },
      ],
    },
    next_check_at: null,
    created_at: null,
    files: [],
    actions: ['confirm_files', 'recheck'],
    expected_files: [],
    seen_files: [],
    checks_stopped: false,
    ...overrides,
  };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('confirming the files of a download with no manifest', () => {
  it('lists the candidates and confirms exactly that batch', async () => {
    serve([], { attempts: [attempt()] });
    api.confirmFiles.mockResolvedValue(
      makeDecision({ action: 'confirm_files', slot_id: null, member_id: null })
    );
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');

    const listed = wrapper.get('[data-testid="attempt-candidates"]').text();
    expect(listed).toContain('败犬 - 03/败犬女主太多了 - 03.mkv');
    expect(listed).toContain('败犬 - 03/败犬女主太多了 - 03.ass');
    expect(listed).toContain('2 个文件');
    const button = wrapper.get('[data-testid="attempt-confirm_files"]');
    expect(button.text()).toContain('这 2 个文件就是全部');
    await button.trigger('click');
    expect(wrapper.get('[data-testid="asking"]').text()).toContain('2 个文件');
    await wrapper.get('[data-testid="attempt-confirm_files"]').trigger('click');
    await flushPromises();
    expect(api.confirmFiles).toHaveBeenCalledWith(47, 'fp-47');
    expect(api.answer).not.toHaveBeenCalled();
  });

  it('offers only a check again while no list was read twice the same', async () => {
    serve([], {
      attempts: [
        attempt({ confirmable: false, candidates: null, actions: ['recheck'] }),
      ],
    });
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');
    expect(wrapper.find('[data-testid="attempt-confirm_files"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="no-candidates"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="attempt-recheck"]').exists()).toBe(true);
  });

  it('a confirm whose files changed says so and is not finished', async () => {
    serve([], { attempts: [attempt()] });
    api.confirmFiles.mockResolvedValue(
      makeDecision({
        action: 'confirm_files',
        status: false,
        result: 'conflict',
        code: 'listing_changed',
      })
    );
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');
    await wrapper.get('[data-testid="attempt-confirm_files"]').trigger('click');
    await wrapper.get('[data-testid="attempt-confirm_files"]').trigger('click');
    await flushPromises();
    const reply = wrapper.get('[data-testid="item-reply"]').text();
    expect(reply).toContain('没有确认任何文件');
    expect(vi.mocked(useMessage()).success).not.toHaveBeenCalled();
  });
});

describe('a download PikPak calls a duplicate', () => {
  it('says how to clear it on that download only', async () => {
    serve([], {
      attempts: [
        attempt({ duplicate_unverified: true }),
        attempt({ attempt_id: 48 }),
      ],
    });
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');
    const hint = '[data-testid="duplicate-hint"]';
    expect(wrapper.get('[data-testid="attempt-47"]').find(hint).exists()).toBe(
      true
    );
    expect(wrapper.get('[data-testid="attempt-48"]').find(hint).exists()).toBe(
      false
    );
  });
});

describe('a confirm or check again is not called finished before it is', () => {
  it.each([
    [
      'recheck',
      'still_inventorying',
      'no_media',
      '仍在清点这个下载',
      '下载里没有视频',
    ],
    [
      'confirm_files',
      'ambiguous_episode',
      '',
      '认不出这些视频是哪一集',
      '请你指定',
    ],
  ] as const)(
    '%s answering %s',
    async (action, code, detail, says, problem) => {
      serve([], { attempts: [attempt()] });
      const reply = makeDecision({
        action,
        result: code === 'still_inventorying' ? 'waiting' : 'needs_owner',
        code,
        detail,
        op_id: null,
      });
      api.answer.mockResolvedValue({
        results: [{ ...reply, http_status: 202 }],
        summary: {} as never,
      });
      api.confirmFiles.mockResolvedValue(reply);
      const wrapper = await open();
      await wrapper.get('[data-testid="tab-attention"]').trigger('click');
      const testid = `attempt-${action}`;
      await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
      if (action === 'confirm_files') {
        await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
      } else {
        await wrapper
          .get('[data-testid="ledger-batch-apply"]')
          .trigger('click');
        await wrapper
          .get('[data-testid="ledger-confirm-send"]')
          .trigger('click');
      }
      await flushPromises();
      const text = wrapper
        .get(
          action === 'confirm_files'
            ? '[data-testid="item-reply"]'
            : '[data-testid="ledger-results"]'
        )
        .text();
      expect(text).toContain(says);
      expect(text).toContain(problem);
      expect(api.answer.mock.calls).toEqual(
        action === 'confirm_files'
          ? []
          : [[[{ kind: 'attempt', id: 47, action: 'recheck' }]]]
      );
      expect(text).not.toContain('已完成');
      expect(wrapper.find('.lg-reply .lg-tone--ok').exists()).toBe(false);
      expect(vi.mocked(useMessage()).success).not.toHaveBeenCalled();
    }
  );
});

describe('keep current', () => {
  it('sends one keep for each release the page showed, and a reject beside it', async () => {
    const two = makeEpisode(1, {
      awaiting: [makeLedgerMember(201), makeLedgerMember(202)],
    });
    serve([two]);
    api.decide.mockResolvedValue({ results: [], summary: {} as never });
    const wrapper = await open();
    await wrapper.get('[data-testid="keep-current"]').trigger('click');
    await wrapper
      .get('[data-testid="awaiting-202"] [data-testid="pick-reject"]')
      .trigger('click');
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
    await flushPromises();
    const items = api.decide.mock.calls[0][0];
    expect(items).toEqual([
      { slot_id: 1, member_id: 201, action: 'keep', shown_slot_version: 2 },
      { slot_id: 1, member_id: 202, action: 'reject', shown_slot_version: 2 },
    ]);
  });

  it('lists a set-aside release on the shelf where it can still be used', async () => {
    const aside = makeLedgerMember(203, {
      kept_current_at: '2026-12-05T01:00:00',
    });
    serve([makeEpisode(1, { awaiting: [], set_aside: [aside] })]);
    api.decide.mockResolvedValue({ results: [], summary: {} as never });
    const wrapper = await open();
    expect(wrapper.find('[data-testid="set-aside-203"]').exists()).toBe(false);
    await wrapper.get('[data-testid="tab-shelf"]').trigger('click');
    const row = wrapper.get('[data-testid="set-aside-203"]');
    expect(row.text()).toContain('先不换');
    await row.get('[data-testid="pick-replace"]').trigger('click');
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
    await flushPromises();
    expect(api.decide.mock.calls[0][0]).toEqual([
      { slot_id: 1, member_id: 203, action: 'replace', shown_slot_version: 2 },
    ]);
  });
});

describe('the filter', () => {
  it('shows only on the tabs it filters', async () => {
    serve([makeEpisode(1)]);
    const wrapper = await open();
    expect(wrapper.find('[data-testid="ledger-search"]').exists()).toBe(true);
    for (const tab of ['attention', 'history']) {
      await wrapper.get(`[data-testid="tab-${tab}"]`).trigger('click');
      expect(wrapper.find('[data-testid="ledger-search"]').exists()).toBe(
        false
      );
    }
    await wrapper.get('[data-testid="tab-shelf"]').trigger('click');
    expect(wrapper.find('[data-testid="ledger-search"]').exists()).toBe(true);
  });
});

describe('coming back to the page', () => {
  /** The center mounts after its page, as it does once the mode is known. */
  function mountKept() {
    const Late = defineComponent({
      setup() {
        const ready = ref(false);
        onMounted(() => (ready.value = true));
        return () => (ready.value ? h(LedgerCenter) : null);
      },
    });
    const Other = defineComponent({ render: () => h('div', 'home') });
    const page = ref<'late' | 'other'>('late');
    const Host = defineComponent({
      setup() {
        return () =>
          h(KeepAlive, null, [h(page.value === 'late' ? Late : Other)]);
      },
    });
    return { wrapper: mount(Host, { attachTo: document.body, global }), page };
  }

  it('reads everything again and sends nothing picked before until it checked', async () => {
    serve([makeEpisode(1)]);
    const { wrapper, page } = mountKept();
    await flushPromises();
    await wrapper
      .get('[data-testid="awaiting-201"] [data-testid="pick-replace"]')
      .trigger('click');
    expect(wrapper.find('[data-testid="ledger-batch-bar"]').exists()).toBe(
      true
    );

    page.value = 'other';
    await flushPromises();
    let answer!: (value: LedgerOverview) => void;
    api.overview.mockReturnValue(new Promise((done) => (answer = done)));
    const reads = api.overview.mock.calls.length;
    page.value = 'late';
    await nextTick();
    await nextTick();
    expect(api.overview.mock.calls.length).toBe(reads + 1);
    const apply = wrapper.get('[data-testid="ledger-batch-apply"]');
    expect(apply.attributes('disabled')).toBeDefined();
    expect(
      wrapper.find('[data-testid="ledger-batch-verifying"]').exists()
    ).toBe(true);

    answer(makeOverview([makeEpisode(1, { slot_version: 3 })]));
    await flushPromises();
    expect(wrapper.find('[data-testid="ledger-batch-bar"]').exists()).toBe(
      false
    );
    expect(wrapper.get('[data-testid="dropped"]').text()).toContain('1');
    expect(api.decide).not.toHaveBeenCalled();
  });
});

describe('a download whose files match no entry of its list', () => {
  const hash = '2539c0677abc2dc0fbcd72764c466aa912053b5b';
  const unmatched = () =>
    attempt({
      attempt_id: 1014,
      problem: 'unmatched_files',
      confirmable: false,
      candidates: null,
      foreign: [hash],
      expected_files: [
        {
          path: '[Sub] Show - 05 [1080p][CHT].mp4',
          size: 139425227,
          kind: 'video',
        },
      ],
      seen_files: [{ path: hash, size: 139425226 }],
      checks_stopped: true,
      actions: ['recheck', 'abandon'],
    });

  it('shows the promised files beside what PikPak shows, with sizes and what to do', async () => {
    serve([], { attempts: [unmatched()] });
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');

    const compare = wrapper.get('[data-testid="unmatched-files"]').text();
    expect(compare).toContain('种子文件清单应有');
    expect(compare).toContain('[Sub] Show - 05 [1080p][CHT].mp4');
    expect(compare).toContain('PikPak 实际看到');
    expect(compare).toContain(hash);
    expect(compare).toContain('139,425,227 字节');
    expect(compare).toContain('139,425,226 字节');
    expect(compare).toContain('请比对大小');
    expect(wrapper.get('[data-testid="checks-stopped"]').text()).toContain(
      '已停止自动检查'
    );
  });

  it('checks it again in the batch, as every attempt answer of a card', async () => {
    serve([], { attempts: [unmatched()] });
    api.answer.mockResolvedValue({
      results: [
        {
          ...makeDecision({
            action: 'recheck',
            result: 'waiting',
            code: 'still_inventorying',
            detail: 'unmatched_files',
            op_id: null,
          }),
          http_status: 202,
        },
      ],
      summary: {} as never,
    });
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');
    await wrapper.get('[data-testid="attempt-recheck"]').trigger('click');
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
    await flushPromises();
    expect(api.answer.mock.calls).toEqual([
      [[{ kind: 'attempt', id: 1014, action: 'recheck' }]],
    ]);
  });

  it('shows no comparison for another problem', async () => {
    serve([], { attempts: [attempt()] });
    const wrapper = await open();
    await wrapper.get('[data-testid="tab-attention"]').trigger('click');
    expect(wrapper.find('[data-testid="unmatched-files"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="checks-stopped"]').exists()).toBe(false);
  });
});
