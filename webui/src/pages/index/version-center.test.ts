// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { KeepAlive, defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import VersionCenter from './version-center.vue';
import { makeConflict, makeSwap } from '@/components/episode-versions.fixtures';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { VersionSwapRecord } from '#/episode-version';

localStorage.setItem('lang', 'zh-CN');

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(),
    listSwaps: vi.fn(),
    resolveConflict: vi.fn(),
  },
}));
vi.mock('@/api/config', () => ({
  apiConfig: { getConfig: vi.fn(() => new Promise(() => undefined)) },
}));
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const EpisodePanelStub = defineComponent({
  props: {
    show: Boolean,
    bangumiId: Number,
    focusSlotId: Number,
    switchToMemberId: Number,
  },
  setup(props) {
    return () =>
      props.show
        ? h('div', {
            'data-testid': 'panel',
            'data-bangumi': props.bangumiId,
            'data-slot': props.focusSlotId,
            'data-member': props.switchToMemberId ?? 'none',
          })
        : null;
  },
});

const api = vi.mocked(apiEpisodeVersions);

function record(overrides: Partial<VersionSwapRecord> = {}): VersionSwapRecord {
  return {
    ...makeSwap({
      swap_id: 1,
      trigger: 'auto_upgrade',
      rule: 'silent_repost',
      step: 'done',
      from_member_id: 1,
      to_member_id: 2,
      from_label: '初版 #1',
      to_label: '修正版 #2',
      retired_file_id: 'VN1',
      retired_action: 'trash',
      finished_at: '2026-11-09T04:18:00',
    }),
    bangumi_id: 4,
    bangumi_title: '女友的朋友',
    episode_key: 'E06',
    episode_label: '第 6 集',
    ...overrides,
  };
}

function mountPage() {
  const Host = defineComponent({
    setup() {
      return () => h(KeepAlive, null, [h(VersionCenter)]);
    },
  });
  return mount(Host, {
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbEpisodeVersions: EpisodePanelStub },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe('version center', () => {
  it('lists held releases and recent switches with plain reasons', async () => {
    api.listConflicts.mockResolvedValue([makeConflict()]);
    api.listSwaps.mockResolvedValue([
      record(),
      record({
        swap_id: 2,
        trigger: 'manual_switch',
        rule: 'manual',
        step: 'failed',
        error_code: 'source_dead',
        retired_file_id: null,
        retired_action: null,
      }),
    ]);
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.text()).toContain('需要你確認的異常');
    expect(wrapper.text()).toContain('碧藍之海 第三季');
    const auto = wrapper.get('[data-testid="swap-1"]').text();
    expect(auto).toContain('自動');
    expect(auto).toContain('初版 #1');
    expect(auto).toContain('修正版 #2');
    expect(auto).toContain('同字幕組同名重發');
    expect(auto).toContain('舊檔在 PikPak 回收站');
    const failed = wrapper.get('[data-testid="swap-2"]').text();
    expect(failed).toContain('失敗');
    expect(failed).toContain('種子已失效');
    expect(
      wrapper
        .find('[data-testid="swap-2"] [data-testid="swap-switch-back"]')
        .exists()
    ).toBe(false);
  });

  it('opens the episode panel at that episode, ready to switch back', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listSwaps.mockResolvedValue([record()]);
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(true);
    await wrapper.get('[data-testid="swap-switch-back"]').trigger('click');
    const panel = wrapper.get('[data-testid="panel"]');
    expect(panel.attributes('data-bangumi')).toBe('4');
    expect(panel.attributes('data-slot')).toBe('1');
    expect(panel.attributes('data-member')).toBe('1');
  });

  it('views an episode without asking to switch', async () => {
    api.listConflicts.mockResolvedValue([]);
    api.listSwaps.mockResolvedValue([
      record({ trigger: 'manual_switch', rule: 'manual' }),
    ]);
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.find('[data-testid="swap-switch-back"]').exists()).toBe(
      false
    );
    await wrapper.get('[data-testid="swap-view"]').trigger('click');
    expect(wrapper.get('[data-testid="panel"]').attributes('data-member')).toBe(
      'none'
    );
  });
});
