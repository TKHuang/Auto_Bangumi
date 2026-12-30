// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import LedgerCenter from './ledger-center.vue';
import { makeAttention, makeDecision, makeOverview } from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { WaitingAttempt } from '#/ledger';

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

/** Prod attempt 1041: PikPak no longer lists the task of episode 49. */
function taskGone(state: 'failed' | 'downloading'): WaitingAttempt {
  return {
    attempt_id: 1041,
    torrent_id: 12183,
    torrent_name: '[ANi] 夜樱家大作战 第二季 - 49 [1080P]',
    bangumi_id: 100,
    state,
    unwanted: false,
    problem: 'task_gone',
    message:
      'task_gone: task VP8iagojj8 has been missing from PikPak’s task list',
    duplicate_unverified: false,
    missing: [],
    foreign: [],
    downloading: [],
    lost: [],
    confirmable: false,
    assigned_episode: null,
    candidates: null,
    next_check_at: null,
    created_at: null,
    files: [],
    actions: ['abandon'],
    expected_files: [],
    seen_files: [],
    checks_stopped: false,
  };
}

async function opened(attempt: WaitingAttempt) {
  api.overview.mockResolvedValue(makeOverview([]));
  api.attention.mockResolvedValue(makeAttention({ attempts: [attempt] }));
  api.legacySwaps.mockResolvedValue([]);
  const wrapper = mount(LedgerCenter, { attachTo: document.body, global });
  await flushPromises();
  await wrapper.get('[data-testid="tab-attention"]').trigger('click');
  return wrapper;
}

describe('a download whose PikPak task is gone, under Needs you', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  it('says the system ended it and how to download the episode again', async () => {
    const wrapper = await opened(taskGone('failed'));

    const card = wrapper.get('[data-testid="attempt-1041"]').text();
    expect(card).toContain('PikPak 的离线任务列表里已经没有这个下载的任务');
    expect(wrapper.get('[data-testid="task-gone-hint"]').text()).toContain(
      '系统已结束这次下载'
    );
    expect(wrapper.find('[data-testid="attempt-recheck"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="attempt-abandon"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it('asks the owner to abandon one still downloading, through the same batch as every answer', async () => {
    api.answer.mockResolvedValue({
      results: [
        {
          ...makeDecision({
            action: 'abandon',
            result: 'done',
            op_id: null,
          }),
          http_status: 200,
        },
      ],
      summary: {} as never,
    });
    const wrapper = await opened(taskGone('downloading'));

    expect(wrapper.get('[data-testid="task-gone-hint"]').text()).toContain(
      '系统不会自行结束'
    );
    await wrapper.get('[data-testid="attempt-abandon"]').trigger('click');
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
    await flushPromises();

    expect(api.answer.mock.calls).toEqual([
      [[{ kind: 'attempt', id: 1041, action: 'abandon' }]],
    ]);
    wrapper.unmount();
  });

  it('says that the files of a removed card go too, and offers no download again', async () => {
    const wrapper = await opened({
      ...taskGone('downloading'),
      torrent_id: null,
      bangumi_id: null,
      unwanted: true,
    });

    const card = wrapper.get('[data-testid="attempt-1041"]');
    expect(card.get('[data-testid="unwanted"]').text()).toContain(
      '文件会移到回收站'
    );
    expect(card.text()).toContain('请先在 PikPak 删除它的任务');
    expect(card.find('[data-testid="task-gone-hint"]').exists()).toBe(false);
    await wrapper.get('[data-testid="attempt-abandon"]').trigger('click');
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    expect(wrapper.text()).toContain('账本记下的文件会移到回收站');
    expect(wrapper.text()).not.toContain('文件留在原处。这个动作无法复原');
    wrapper.unmount();
  });
});
