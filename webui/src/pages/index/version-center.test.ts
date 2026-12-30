// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { KeepAlive, defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import VersionCenter from './version-center.vue';
import {
  makeConflict,
  makeHeld,
  makeMember,
  makeOtherLineConflict,
  makeSwap,
} from '@/components/episode-versions.fixtures';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { useMessage } from '@/hooks/useMessage';
import { useMyI18n } from '@/hooks/useMyI18n';
import { useVersionCenterStore } from '@/store/versionCenter';
import type {
  RenameConflict,
  ResolveResult,
  VersionConflict,
  VersionSwapRecord,
} from '#/episode-version';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(),
    listSwaps: vi.fn(),
    resolveConflict: vi.fn(),
    listRenameConflicts: vi.fn(),
    retryRenameConflict: vi.fn(),
    listLeftFiles: vi.fn(),
    dismissLeftFiles: vi.fn(),
    letGoOfTorrent: vi.fn(),
  },
}));
vi.mock('@/api/ledger', () => ({
  apiLedger: {
    attention: vi.fn(async () => ({
      ledger_enabled: false,
      count: 0,
      ops: [],
      attempts: [],
      subtitles: [],
      legacy_swaps: [],
      legacy_bindings: [],
    })),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});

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
  api.listRenameConflicts.mockResolvedValue([]);
  api.listLeftFiles.mockResolvedValue([]);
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

    expect(wrapper.text()).toContain('需要你确认的异常');
    expect(wrapper.text()).toContain('碧藍之海 第三季');
    const auto = wrapper.get('[data-testid="swap-1"]').text();
    expect(auto).toContain('自动');
    expect(auto).toContain('初版 #1');
    expect(auto).toContain('修正版 #2');
    expect(auto).toContain('同字幕组同名重发');
    expect(auto).toContain('旧文件在 PikPak 回收站');
    const failed = wrapper.get('[data-testid="swap-2"]').text();
    expect(failed).toContain('失败');
    expect(failed).toContain('文件已经不在这部番的文件夹里');
    expect(failed).toContain('没有删除任何文件');
    expect(wrapper.get('.vc-stats').text()).not.toContain('回收站');
    expect(
      wrapper
        .find('[data-testid="swap-2"] [data-testid="swap-switch-back"]')
        .exists()
    ).toBe(false);
  });

  it('says why a switch the owner never cancelled was called off', async () => {
    api.listConflicts.mockResolvedValue([]);
    const cancelled = {
      step: 'cancelled' as const,
      retired_file_id: null,
      retired_action: null,
    };
    api.listSwaps.mockResolvedValue([
      record({ ...cancelled, error_code: 'withdrawn' }),
      record({ ...cancelled, swap_id: 2, error_code: null }),
    ]);
    const wrapper = mountPage();
    await flushPromises();

    const calledOff = wrapper.get('[data-testid="swap-1"]').text();
    expect(calledOff).toContain('已取消');
    expect(calledOff).toContain('AutoBangumi 在动任何文件之前收回了这次换版');
    expect(wrapper.get('[data-testid="swap-2"]').text()).not.toContain('收回');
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
        makeHeld({
          member_id: 41,
          group_name: 'ANi',
          label: '初版 #1',
          file_state: 'pending',
        }),
      ],
    }),
    makeOtherLineConflict({
      slot_id: 10,
      bangumi_title: '纯洁庞克',
      reason: 'pre_existing',
      hold_kind: 'same_line',
      held: [makeHeld({ member_id: 51, label: 'v2', file_state: 'ready' })],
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
    expect(bar).toContain('已选 4 项：');
    expect(bar).toContain('2 条保留左侧、1 条改用右侧、1 条重新解析');
    expect(wrapper.get('[data-testid="batch-apply"]').text()).toBe(
      '一次执行已选 (4)'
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
    ).toContain('改用右侧');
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
      '悲劇 BOSS 第二季 第 1 集 → 保留左侧「LoliHouse · 初版 #1」，右侧「弗里吉亚宫内厅字幕组&LoliHouse · 初版 #1」永久删除',
      'Re:Zero 第三季 第 1 集 → 改用右侧「ANi · 初版 #1」并锁定；新文件确认没问题后，左侧「DHR动研字幕组&LoliHouse · 初版 #1」才永久删除（会先等它下载完）',
      '纯洁庞克 第 1 集 → 保留左侧「LoliHouse · 初版 #1」，右侧「今晚月色真美 · v2」永久删除',
      '碧藍之海 第三季 第 3 集 → 重新解析，不删档',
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

  it('says what of a release that was put away is still open', async () => {
    api.listConflicts.mockResolvedValue(fourConflicts());
    api.resolveConflict.mockResolvedValue({
      msg_en: 'Kept the version in use. It is put away.',
      msg_zh: '已保留使用中的版本。qBittorrent 还没有确认删除。',
      data: { action: 'keep_current', removal: 'pending' },
    });
    const wrapper = mountPage();
    await flushPromises();

    await wrapper
      .get(
        '[data-testid="conflict-8-other_group"] [data-action="keep_current"]'
      )
      .trigger('click');
    await wrapper.get('[data-testid="batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="batch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(useMessage().success).toHaveBeenCalledWith(
      '已保留使用中的版本。qBittorrent 还没有确认删除。'
    );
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
        makeHeld({
          member_id: 23,
          group_name: '后来才出现',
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
    const refused = { error_type: 'retire_refused', msg_zh: '文件没有被移除' };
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
    expect(status('conflict-8-other_group')).toBe('处理中…');
    expect(status('conflict-11-multi_candidates')).toBe('排队中…');
    expect(wrapper.get('[data-testid="batch-bar"]').text()).toContain(
      '处理中 0/4…'
    );
    expect(api.listConflicts).toHaveBeenCalledTimes(1);

    api.listConflicts.mockResolvedValue([fourConflicts()[1]]);
    while (pending.length > 0) {
      pending.shift()?.();
      await flushPromises();
    }

    expect(api.listConflicts).toHaveBeenCalledTimes(2);
    expect(status('conflict-9-other_group')).toContain(
      '✕ 失败：文件没有被移除'
    );
    expect(wrapper.get('[data-testid="batch-bar"]').text()).toContain(
      '已选 1 项：'
    );
  });
});

function skippedRenames(): RenameConflict[] {
  const youjo = (torrent_id: number, episode: string): RenameConflict => ({
    torrent_id,
    bangumi_id: 1,
    bangumi_title: '幼女戰記 第二季',
    torrent_name: `[LoliHouse] Youjo Senki II - ${episode} [1080p].mkv`,
    torrent_hash: `y${torrent_id}`,
    conflict_target: '幼女战记 第二季 S01E02.mp4',
    status: 'conflict',
    error: null,
  });
  const blue = (torrent_id: number, episode: string): RenameConflict => ({
    torrent_id,
    bangumi_id: 2,
    bangumi_title: '碧藍之海 第三季',
    torrent_name: `[ANi] Grand Blue S3 - ${episode} [1080p].mp4`,
    torrent_hash: `b${torrent_id}`,
    conflict_target: '碧蓝之海 第三季 S01E03.mp4',
    status: 'conflict',
    error: null,
  });
  return [
    youjo(11, '02'),
    youjo(12, '03'),
    youjo(13, '04'),
    blue(21, '03'),
    blue(22, '04'),
  ];
}

describe('files that stayed after their torrent went', () => {
  const left = {
    info_hash: 'a'.repeat(40),
    name: '[G] Show - 01',
    files: ['/downloads/Show/Season 1/Show S01E01.mkv'],
    left_at: '2026-12-30T10:00:00',
  };

  beforeEach(() => {
    api.listConflicts.mockResolvedValue([]);
    api.listSwaps.mockResolvedValue([]);
    api.listLeftFiles.mockResolvedValue([left]);
  });

  it('names each file, counts it and asks the owner to delete it', async () => {
    const wrapper = mountPage();
    await flushPromises();

    const section = wrapper.get('[data-testid="left-files"]');
    expect(section.text()).toContain(left.files[0]);
    expect(section.text()).toContain('请自行删除');
    expect(wrapper.get('.vc-stat__num--warn').text()).toBe('1');
    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
      false
    );
  });

  it('takes a torrent off the list once the owner says so', async () => {
    api.dismissLeftFiles.mockResolvedValue({
      msg_en: 'Taken off the list.',
      msg_zh: '已从列表移除，文件没有改动。',
    });
    const wrapper = mountPage();
    await flushPromises();
    api.listLeftFiles.mockResolvedValue([]);

    await wrapper.get('[data-testid="left-files-dismiss"]').trigger('click');
    await flushPromises();

    expect(api.dismissLeftFiles.mock.calls).toEqual([[left.info_hash]]);
    expect(wrapper.find('[data-testid="left-files"]').exists()).toBe(false);
    expect(useMessage().success).toHaveBeenCalledWith(
      '已从列表移除，文件没有改动。'
    );
  });
});

describe('skipped renames', () => {
  beforeEach(() => {
    api.listConflicts.mockResolvedValue([]);
    api.listSwaps.mockResolvedValue([]);
    api.listRenameConflicts.mockResolvedValue(skippedRenames());
    api.retryRenameConflict.mockResolvedValue({ msg_en: '', msg_zh: '' });
  });

  it('lists them by bangumi with what they collided with, and no empty state', async () => {
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.get('.vc-stat__num--warn').text()).toBe('5');
    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
      false
    );
    const section = wrapper.get('[data-testid="rename-conflicts"]');
    expect(section.text()).toContain('未改名的文件');
    expect(section.text()).toContain('不会删除任何文件');
    const youjo = wrapper.get('[data-testid="rename-group-1"]');
    expect(youjo.text()).toContain('幼女戰記 第二季');
    expect(youjo.get('[data-testid="rename-group-count"]').text()).toBe('3 条');
    expect(youjo.text()).toContain('幼女战记 第二季 S01E02.mp4');
    expect(
      youjo
        .findAll('[data-testid^="rename-conflict-"]')
        .map((row) => row.attributes('data-testid'))
    ).toEqual([
      'rename-conflict-11',
      'rename-conflict-12',
      'rename-conflict-13',
    ]);
    const blue = wrapper.get('[data-testid="rename-group-2"]');
    expect(blue.findAll('[data-testid="rename-retry"]')).toHaveLength(2);
    expect(blue.get('[data-testid="rename-retry-group"]').text()).toBe(
      '整部重试 (2)'
    );
    expect(wrapper.get('[data-testid="rename-retry-all"]').text()).toBe(
      '全部重试 (5)'
    );
    const labels = section.findAll('button').map((button) => button.text());
    expect(labels.some((label) => /刪|移除|delete|trash/i.test(label))).toBe(
      false
    );
  });

  it('retries one torrent and reads the list again', async () => {
    const wrapper = mountPage();
    await flushPromises();
    api.listRenameConflicts.mockResolvedValue(skippedRenames().slice(1));

    await wrapper
      .get('[data-testid="rename-conflict-11"] [data-testid="rename-retry"]')
      .trigger('click');
    await flushPromises();

    expect(api.retryRenameConflict.mock.calls).toEqual([[11]]);
    expect(wrapper.find('[data-testid="rename-conflict-11"]').exists()).toBe(
      false
    );
    expect(wrapper.get('.vc-stat__num--warn').text()).toBe('4');
  });

  it('retries a whole bangumi', async () => {
    const wrapper = mountPage();
    await flushPromises();

    await wrapper
      .get('[data-testid="rename-group-1"] [data-testid="rename-retry-group"]')
      .trigger('click');
    await flushPromises();

    expect(api.retryRenameConflict.mock.calls.map((call) => call[0])).toEqual([
      11, 12, 13,
    ]);
  });

  it('retries everything, reads once at the end and then shows nothing left', async () => {
    const wrapper = mountPage();
    await flushPromises();
    const readsBefore = api.listRenameConflicts.mock.calls.length;
    api.listRenameConflicts.mockResolvedValue([]);

    await wrapper.get('[data-testid="rename-retry-all"]').trigger('click');
    await flushPromises();

    expect(
      api.retryRenameConflict.mock.calls.map((call) => call[0]).sort()
    ).toEqual([11, 12, 13, 21, 22]);
    expect(api.listRenameConflicts.mock.calls.length).toBe(readsBefore + 1);
    expect(wrapper.find('[data-testid="rename-conflicts"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(true);
    expect(wrapper.get('.vc-stat__num--warn').text()).toBe('0');
  });

  it('keeps a failed retry on its row with the reason', async () => {
    const notFound = {
      msg_en: 'Torrent 12 not found.',
      msg_zh: '找不到 torrent 12。',
    };
    api.retryRenameConflict.mockImplementation((id) =>
      id === 12
        ? Promise.reject(notFound)
        : Promise.resolve({ msg_en: '', msg_zh: '' })
    );
    const wrapper = mountPage();
    await flushPromises();
    api.listRenameConflicts.mockResolvedValue([skippedRenames()[1]]);

    await wrapper.get('[data-testid="rename-retry-all"]').trigger('click');
    await flushPromises();

    expect(
      wrapper
        .get('[data-testid="rename-conflict-12"] [data-testid="rename-run"]')
        .text()
    ).toBe('✕ 失败：找不到 torrent 12。（可再按一次重试）');
    expect(wrapper.find('[data-testid="rename-retry-all"]').exists()).toBe(
      false
    );
  });

  it('shows the held versions and the skipped renames together', async () => {
    api.listConflicts.mockResolvedValue([makeConflict()]);
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.get('.vc-stat__num--warn').text()).toBe('6');
    expect(wrapper.text()).toContain('需要你确认的异常');
    expect(wrapper.find('[data-testid="rename-conflicts"]').exists()).toBe(
      true
    );
  });

  it('says nothing is left only once both lists were read', async () => {
    let answer: (list: RenameConflict[]) => void = () => undefined;
    api.listRenameConflicts.mockReturnValue(
      new Promise<RenameConflict[]>((resolve) => {
        answer = resolve;
      })
    );
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
      false
    );
    answer(skippedRenames());
    await flushPromises();

    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
      false
    );
    expect(wrapper.find('[data-testid="rename-conflict-11"]').exists()).toBe(
      true
    );
  });

  it('shows only the load error when the skipped renames cannot be read', async () => {
    api.listRenameConflicts.mockRejectedValue({ status: 503 });
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.find('.vc-error').exists()).toBe(true);
    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
      false
    );
  });

  it('shows no queued mark on a torrent that collided again', async () => {
    const wrapper = mountPage();
    await flushPromises();
    const [first, ...rest] = skippedRenames();
    api.listRenameConflicts.mockResolvedValue([
      { ...first, conflict_target: '幼女战记 第二季 S01E03.mp4' },
      ...rest,
    ]);

    await wrapper
      .get('[data-testid="rename-conflict-11"] [data-testid="rename-retry"]')
      .trigger('click');
    await flushPromises();

    const row = wrapper.get('[data-testid="rename-conflict-11"]');
    expect(row.text()).toContain('幼女战记 第二季 S01E03.mp4');
    expect(row.find('[data-testid="rename-run"]').exists()).toBe(false);
  });

  it.each([
    ['success', false],
    ['warning', true],
  ] as const)(
    'lets a lost file go, shows the answer as a %s and reads the list again',
    async (tone, refused) => {
      const lost = {
        ...skippedRenames()[0],
        conflict_target: null,
        error: 'not_held',
      };
      api.listRenameConflicts.mockResolvedValue([lost]);
      const answer = { msg_en: 'answer', msg_zh: '回答' };
      if (refused) api.letGoOfTorrent.mockRejectedValue(answer);
      else api.letGoOfTorrent.mockResolvedValue(answer);
      const wrapper = mountPage();
      await flushPromises();
      api.listRenameConflicts.mockResolvedValue([]);

      await wrapper.get('[data-testid="rename-let-go"]').trigger('click');
      await flushPromises();

      expect(api.letGoOfTorrent.mock.calls).toEqual([[11]]);
      expect(useMessage()[tone]).toHaveBeenCalledWith('回答');
      expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(
        true
      );
    }
  );

  it('says once that torrents removed elsewhere are no longer listed', async () => {
    const notFound = { status: 404, msg_en: 'gone', msg_zh: '找不到' };
    api.retryRenameConflict.mockRejectedValue(notFound);
    const wrapper = mountPage();
    await flushPromises();
    api.listRenameConflicts.mockResolvedValue([]);

    await wrapper.get('[data-testid="rename-retry-all"]').trigger('click');
    await flushPromises();

    expect(useMessage().warning).toHaveBeenCalledTimes(1);
    expect(useMessage().warning).toHaveBeenCalledWith(
      '已排入 0 条；5 条已不在冲突列表（可能已被处理或删除），列表已刷新'
    );
    expect(wrapper.find('[data-testid="conflicts-empty"]').exists()).toBe(true);
  });

  it('asks to retry again only for failures still listed', async () => {
    const notFound = { status: 404, msg_en: 'gone', msg_zh: '找不到' };
    const broken = { status: 500, msg_en: 'oops', msg_zh: '出错' };
    api.retryRenameConflict.mockImplementation((id) =>
      id === 11
        ? Promise.reject(notFound)
        : id === 12
          ? Promise.reject(broken)
          : Promise.resolve({ msg_en: '', msg_zh: '' })
    );
    const wrapper = mountPage();
    await flushPromises();
    api.listRenameConflicts.mockResolvedValue([skippedRenames()[1]]);

    await wrapper.get('[data-testid="rename-retry-all"]').trigger('click');
    await flushPromises();

    expect(useMessage().warning).toHaveBeenCalledWith(
      '已排入 3 条，1 条失败（失败的可再按一次重试）；1 条已不在冲突列表，列表已刷新'
    );
    expect(
      wrapper
        .get('[data-testid="rename-conflict-12"] [data-testid="rename-retry"]')
        .attributes('disabled')
    ).toBeUndefined();
  });
});
