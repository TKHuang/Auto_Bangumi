// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { KeepAlive, defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import VersionCenter from './version-center.vue';
import {
  makeConflict,
  makeMember,
  makeOtherLineConflict,
  makeSwap,
} from '@/components/episode-versions.fixtures';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { useMyI18n } from '@/hooks/useMyI18n';
import { useVersionCenterStore } from '@/store/versionCenter';
import type {
  ResolveResult,
  VersionConflict,
  VersionSwapRecord,
} from '#/episode-version';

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

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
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
      stubs: { AbEpisodeVersions: EpisodePanelStub, AbPopup: PopupStub },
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

function fourConflicts(): VersionConflict[] {
  return [
    makeOtherLineConflict({ slot_id: 8 }),
    makeOtherLineConflict({
      slot_id: 9,
      bangumi_title: 'Re:Zero 第三季',
      active: makeMember({
        member_id: 40,
        group_name: 'DHR动研字幕组&LoliHouse',
        file_state: 'ready',
      }),
      held: [
        makeMember({
          member_id: 41,
          group_name: 'ANi',
          label: '初版 #1',
          file_state: 'pending',
        }),
      ],
    }),
    makeOtherLineConflict({
      slot_id: 10,
      bangumi_title: '純潔龐克',
      reason: 'pre_existing',
      hold_kind: 'same_line',
      held: [makeMember({ member_id: 51, label: 'v2', file_state: 'ready' })],
    }),
    makeConflict({ slot_id: 11 }),
  ];
}

const OK: ResolveResult = { msg_en: '', msg_zh: '' };

async function pickFour(wrapper: ReturnType<typeof mountPage>) {
  await wrapper
    .get('[data-testid="conflict-8-other_group"] [data-action="keep_current"]')
    .trigger('click');
  await wrapper
    .get('[data-testid="conflict-9-other_group"] [data-action="use_this"]')
    .trigger('click');
  await wrapper
    .get(
      '[data-testid="conflict-10-pre_existing"] [data-action="keep_current"]'
    )
    .trigger('click');
  await wrapper
    .get('[data-testid="conflict-11-multi_candidates"] [data-action="reparse"]')
    .trigger('click');
}

describe('picking decisions and applying them together', () => {
  beforeEach(() => {
    api.listSwaps.mockResolvedValue([]);
  });

  it('picks with no request and sums the picks in the batch bar', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    const wrapper = mountPage();
    await flushPromises();
    expect(wrapper.find('[data-testid="batch-bar"]').exists()).toBe(false);

    await pickFour(wrapper);

    expect(api.resolveConflict).not.toHaveBeenCalled();
    const bar = wrapper.get('[data-testid="batch-bar"]').text();
    expect(bar).toContain('已選 4 項：');
    expect(bar).toContain('2 筆保留左側、1 筆改用右側、1 筆重新解析');
    expect(wrapper.get('[data-testid="batch-apply"]').text()).toBe(
      '一次執行已選 (4)'
    );
  });

  it('unpicks with the same choice and switches with another', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    const wrapper = mountPage();
    await flushPromises();
    const card = '[data-testid="conflict-8-other_group"]';

    await wrapper.get(`${card} [data-action="keep_current"]`).trigger('click');
    await wrapper.get(`${card} [data-action="use_this"]`).trigger('click');
    expect(
      wrapper.get(`${card} [data-testid="conflict-picked"]`).text()
    ).toContain('改用右側');
    await wrapper.get(`${card} [data-action="use_this"]`).trigger('click');

    expect(
      wrapper.find(`${card} [data-testid="conflict-picked"]`).exists()
    ).toBe(false);
    expect(wrapper.find('[data-testid="batch-bar"]').exists()).toBe(false);
  });

  it('clears every pick at once', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    const wrapper = mountPage();
    await flushPromises();
    await pickFour(wrapper);

    await wrapper.get('[data-testid="batch-clear"]').trigger('click');

    expect(wrapper.find('[data-testid="batch-bar"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="conflict-picked"]').exists()).toBe(
      false
    );
  });

  it('asks once for everything that removes a file, then runs it all and reloads once', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    api.resolveConflict.mockResolvedValue(OK);
    const wrapper = mountPage();
    await flushPromises();
    await pickFour(wrapper);

    await wrapper.get('[data-testid="batch-apply"]').trigger('click');

    expect(api.resolveConflict).not.toHaveBeenCalled();
    const lines = wrapper
      .findAll('[data-testid="batch-confirm"] li')
      .map((li) => li.text());
    expect(lines).toEqual([
      '悲劇 BOSS 第二季 第 1 集 → 保留左側「LoliHouse · 初版 #1」，右側「弗里吉亚宫内厅字幕组&LoliHouse · 初版 #1」移到 PikPak 回收站',
      'Re:Zero 第三季 第 1 集 → 改用右側「ANi · 初版 #1」並鎖定；新檔確認沒問題後，左側「DHR动研字幕组&LoliHouse · 初版 #1」才移到 PikPak 回收站（會先重新下載）',
      '純潔龐克 第 1 集 → 保留左側「LoliHouse · 初版 #1」，右側「今晚月色真美 · v2」移到 PikPak 回收站',
      '碧藍之海 第三季 第 3 集 → 重新解析，不刪檔',
    ]);
    const loadsBefore = api.listConflicts.mock.calls.length;

    await wrapper.get('[data-testid="batch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(api.resolveConflict.mock.calls).toEqual(
      expect.arrayContaining([
        [8, { action: 'keep_current', member_id: 21 }],
        [9, { action: 'use_this', member_id: 41 }],
        [10, { action: 'keep_current', member_id: 51 }],
        [11, { action: 'reparse' }],
      ])
    );
    expect(api.resolveConflict).toHaveBeenCalledTimes(4);
    expect(api.listConflicts.mock.calls.length).toBe(loadsBefore + 1);
    expect(api.listSwaps).toHaveBeenCalledTimes(2);
  });

  it('runs choices that remove nothing without asking', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    api.resolveConflict.mockResolvedValue(OK);
    const wrapper = mountPage();
    await flushPromises();

    await wrapper
      .get('[data-testid="conflict-8-other_group"] [data-action="keep_both"]')
      .trigger('click');
    await wrapper.get('[data-testid="batch-apply"]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid="batch-confirm"]').exists()).toBe(false);
    expect(api.resolveConflict).toHaveBeenCalledWith(8, {
      action: 'keep_both',
      member_id: 21,
    });
  });

  it('sends exactly what the confirm dialog listed, even if the conflicts were read again meanwhile', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    api.resolveConflict.mockResolvedValue(OK);
    const wrapper = mountPage();
    await flushPromises();
    await wrapper
      .get(
        '[data-testid="conflict-8-other_group"] [data-action="keep_current"]'
      )
      .trigger('click');
    await wrapper.get('[data-testid="batch-apply"]').trigger('click');
    const listed = wrapper
      .findAll('[data-testid="batch-confirm"] li')
      .map((li) => li.text());

    const [slot8, ...rest] = fourConflicts();
    const grown = {
      ...slot8,
      held: [
        ...slot8.held,
        makeMember({
          member_id: 23,
          group_name: '後來才出現',
          hold_reason: 'other_group',
          hold_kind: 'other_line',
          file_state: 'ready',
        }),
      ],
    };
    api.listConflicts.mockResolvedValue([grown, ...rest]);
    await useVersionCenterStore().refresh();
    await flushPromises();

    expect(
      wrapper.findAll('[data-testid="batch-confirm"] li').map((li) => li.text())
    ).toEqual(listed);
    await wrapper.get('[data-testid="batch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(api.resolveConflict.mock.calls).toEqual([
      [8, { action: 'keep_current', member_id: 21 }],
    ]);
  });

  it('shows each card queued, working, then done or failed, and keeps the failed pick', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    const pending: Array<() => void> = [];
    const refused = { error_type: 'retire_refused', msg_zh: '檔案沒有被移除' };
    api.resolveConflict.mockImplementation(
      (slotId) =>
        new Promise((resolve, reject) => {
          pending.push(() => (slotId === 9 ? reject(refused) : resolve(OK)));
        })
    );
    const wrapper = mountPage();
    await flushPromises();
    await pickFour(wrapper);
    await wrapper.get('[data-testid="batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="batch-confirm-submit"]').trigger('click');
    await flushPromises();

    const status = (slot: string) =>
      wrapper
        .get(`[data-testid="${slot}"] [data-testid="conflict-run"]`)
        .text();
    expect(status('conflict-8-other_group')).toBe('處理中…');
    expect(status('conflict-11-multi_candidates')).toBe('排隊中…');
    expect(wrapper.get('[data-testid="batch-bar"]').text()).toContain(
      '處理中 0/4…'
    );
    expect(api.listConflicts).toHaveBeenCalledTimes(1);

    api.listConflicts.mockResolvedValue([fourConflicts()[1]]);
    while (pending.length > 0) {
      pending.shift()?.();
      await flushPromises();
    }

    expect(api.listConflicts).toHaveBeenCalledTimes(2);
    expect(status('conflict-9-other_group')).toContain(
      '✕ 失敗：檔案沒有被移除'
    );
    expect(wrapper.get('[data-testid="batch-bar"]').text()).toContain(
      '已選 1 項：'
    );
  });
});
