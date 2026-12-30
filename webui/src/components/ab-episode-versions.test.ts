// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AbEpisodeVersions from './ab-episode-versions.vue';
import {
  makeDetail,
  makeMember,
  makeSlot,
  makeSwap,
} from './episode-versions.fixtures';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { useMessage } from '@/hooks/useMessage';
import { useMyI18n } from '@/hooks/useMyI18n';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;
const scrollIntoView = vi.fn();
Element.prototype.scrollIntoView = scrollIntoView;

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listEpisodes: vi.fn(),
    getEpisode: vi.fn(),
    switchVersion: vi.fn(),
    followLatest: vi.fn(),
    retrySwap: vi.fn(),
    cancelSwap: vi.fn(),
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
  const message = {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
  };
  return { useMessage: () => message };
});

const PopupStub = defineComponent({
  props: { show: Boolean, title: String },
  setup(props, { slots }) {
    return () =>
      props.show
        ? h('section', { 'data-popup': props.title }, slots.default?.())
        : null;
  },
});

const api = vi.mocked(apiEpisodeVersions);
const message = useMessage();

function mountPanel(props: Record<string, unknown> = {}) {
  return mount(AbEpisodeVersions, {
    attachTo: document.body,
    props: { show: true, bangumiId: 1, title: '女友的朋友', ...props },
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbPopup: PopupStub },
    },
  });
}

async function expandFirst(wrapper: ReturnType<typeof mountPanel>) {
  await flushPromises();
  await wrapper.get('[data-testid="slot-row-1"]').trigger('click');
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = '';
});

describe('episode versions list', () => {
  it('shows each episode with its plain-language state', async () => {
    api.listEpisodes.mockResolvedValue([
      makeSlot(),
      makeSlot({
        slot_id: 2,
        label: '第 7 集',
        state: 'pinned',
        pinned_member_id: 5,
        active: { member_id: 5, label: '初版 #1' },
        newer_available: true,
        needs_attention: true,
      }),
    ]);

    const wrapper = mountPanel();
    await flushPromises();

    const first = wrapper.get('[data-testid="slot-row-1"]').text();
    expect(first).toContain('第 6 集');
    expect(first).toContain('自动最新 · 修正版 #2');
    expect(first).toContain('女友的朋友 S01E06');
    expect(first).toContain('2 个版本 · 1 个的文件已移除');
    const second = wrapper.get('[data-testid="slot-row-2"]').text();
    expect(second).toContain('📌 手动锁定 · 初版 #1');
    expect(second).toContain('有较新版本');
    expect(second).toContain('有异常');
    expect(wrapper.text()).toContain('2 集 · 1 集手动锁定 · 1 集需要确认');
  });

  it('drops the newer-version chip while the episode is switching', async () => {
    api.listEpisodes.mockResolvedValue([
      makeSlot({
        state: 'pinned_swapping',
        pinned_member_id: 1,
        newer_available: true,
        swap: {
          swap_id: 5,
          step: 'fetching',
          trigger: 'manual_switch',
          error_code: null,
          error_detail: null,
        },
      }),
    ]);
    const wrapper = mountPanel();
    await flushPromises();

    const row = wrapper.get('[data-testid="slot-row-1"]').text();
    expect(row).toContain('换版中');
    expect(row).not.toContain('有较新版本');
  });

  it('says a custom-path rule has no version management, without asking the API', async () => {
    const wrapper = mountPanel({ customPath: true });
    await flushPromises();

    expect(wrapper.get('[data-testid="custom-path-notice"]').text()).toContain(
      '此规则使用自定义路径，不支持版本管理'
    );
    expect(api.listEpisodes).not.toHaveBeenCalled();
  });

  it('explains an empty list', async () => {
    api.listEpisodes.mockResolvedValue([]);
    const wrapper = mountPanel();
    await flushPromises();
    expect(wrapper.find('[data-testid="episodes-empty"]').exists()).toBe(true);
  });
});

describe('switching a version', () => {
  it('offers a switch only where the API allows it and confirms before sending', async () => {
    api.listEpisodes.mockResolvedValue([makeSlot()]);
    api.getEpisode.mockResolvedValueOnce(makeDetail());
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    expect(
      wrapper
        .find('[data-testid="member-2"] [data-testid="member-switch"]')
        .exists()
    ).toBe(false);
    const member = wrapper.get('[data-testid="member-1"]');
    expect(member.text()).toContain('11/09');
    expect(member.text()).toContain('123.78 MiB');
    expect(member.text()).toContain('下载中');

    await member.get('[data-testid="member-switch"]').trigger('click');
    const dialog = wrapper.get('[data-testid="switch-confirm"]').text();
    expect(dialog).toContain('第 6 集目前用的是「修正版 #2」');
    expect(dialog).toContain('等「初版 #1」下载完成');
    expect(dialog).toContain('才依设置把「修正版 #2」永久删除');
    expect(dialog).toContain('改名为 女友的朋友 S01E06');
    expect(dialog).toContain('什么都不删');
    expect(api.switchVersion).not.toHaveBeenCalled();

    const swapping = makeSlot({
      slot_version: 3,
      state: 'pinned_swapping',
      pinned_member_id: 1,
      swap: {
        swap_id: 5,
        step: 'requested',
        trigger: 'manual_switch',
        error_code: null,
        error_detail: null,
      },
    });
    api.switchVersion.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: 5, slot_version: 3 },
    });
    api.getEpisode.mockResolvedValueOnce(makeDetail(swapping, [makeSwap()]));
    vi.useFakeTimers();
    await wrapper.get('[data-testid="switch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(api.switchVersion).toHaveBeenCalledWith({
      slotId: 1,
      memberId: 1,
      slotVersion: 2,
    });
    expect(wrapper.find('[data-testid="switch-confirm"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="slot-row-1"]').text()).toContain(
      '📌 手动锁定 · 换版中'
    );
    const progress = wrapper.get('[data-testid="swap-progress"]');
    expect(progress.text()).toContain('正在切换到「初版 #1」');
    expect(
      progress
        .findAll('[data-step-status]')
        .map((s) => s.attributes('data-step-status'))
    ).toEqual(['active', 'waiting', 'waiting']);
    expect(wrapper.find('[data-testid="swap-cancel"]').exists()).toBe(true);

    const staged = makeSlot({
      ...swapping,
      swap: {
        swap_id: 5,
        step: 'staged',
        trigger: 'manual_switch',
        error_code: null,
        error_detail: null,
      },
    });
    api.getEpisode.mockResolvedValueOnce(
      makeDetail(staged, [makeSwap({ step: 'staged' })])
    );
    vi.advanceTimersByTime(3000);
    await flushPromises();
    expect(api.getEpisode).toHaveBeenCalledTimes(3);
    expect(
      wrapper
        .findAll('[data-step-status]')
        .map((s) => s.attributes('data-step-status'))
    ).toEqual(['done', 'active', 'waiting']);
    expect(wrapper.find('[data-testid="swap-cancel"]').exists()).toBe(false);

    const done = makeSlot({
      slot_version: 4,
      state: 'pinned',
      pinned_member_id: 1,
      active: { member_id: 1, label: '初版 #1' },
    });
    api.getEpisode.mockResolvedValueOnce(
      makeDetail(done, [
        makeSwap({ step: 'done', finished_at: '2026-11-30T09:47:00' }),
      ])
    );
    vi.advanceTimersByTime(3000);
    await flushPromises();
    expect(message.success).toHaveBeenLastCalledWith(
      '切换完成：第 6 集现在是「初版 #1」'
    );
    expect(wrapper.get('[data-testid="slot-row-1"]').text()).toContain(
      '📌 手动锁定 · 初版 #1'
    );
    expect(wrapper.find('[data-testid="pinned-notice"]').exists()).toBe(true);

    vi.advanceTimersByTime(9000);
    await flushPromises();
    expect(api.getEpisode).toHaveBeenCalledTimes(4);
    wrapper.unmount();
  });

  it('promises only what applies when the release is already in the folder', async () => {
    const slot = makeSlot({ active: { member_id: 1, label: '初版 #1' } });
    api.listEpisodes.mockResolvedValue([slot]);
    api.getEpisode.mockResolvedValue({
      slot,
      members: [
        makeMember({ file_state: 'ready', is_active: true, can_switch: false }),
        makeMember({
          member_id: 2,
          torrent_id: 1258,
          label: 'v2',
          file_state: 'ready',
          release_version: 2,
          version_marked: true,
          is_lineage: false,
        }),
      ],
      swaps: [],
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    await wrapper
      .get('[data-testid="member-2"] [data-testid="member-switch"]')
      .trigger('click');
    const dialog = wrapper.get('[data-testid="switch-confirm"]').text();
    expect(dialog).toContain('文件还在文件夹里，不用重新下载');
    expect(dialog).toContain(
      '确认「v2」的文件没问题后，才依设置把「初版 #1」永久删除'
    );
    expect(dialog).toContain('文件没通过确认：什么都不删，继续用「初版 #1」');
    expect(dialog).not.toContain('下载完成');
    expect(dialog).not.toContain('下载失败');
  });

  it('says a file is removed only once it is gone from the disk', async () => {
    const slot = makeSlot();
    const putAway = makeMember({ file_state: 'trashed', can_switch: false });
    api.listEpisodes.mockResolvedValue([slot]);
    api.getEpisode.mockResolvedValue({
      slot,
      members: [
        { ...putAway, member_id: 1, removing: true },
        { ...putAway, member_id: 3, is_pinned: true },
        { ...putAway, member_id: 4, file_stayed: true },
      ],
      swaps: [],
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    const text = (id: number) =>
      wrapper.get(`[data-testid="member-${id}"]`).text();
    expect(text(1)).toContain('文件还在删除中');
    expect(text(1)).not.toContain('文件已移除');
    expect(text(3)).toContain('文件已移除');
    expect(text(4)).toContain('文件还在磁盘上');
    expect(text(4)).not.toContain('文件已移除');
  });

  it('says which setting is in the way of a switch it does not offer', async () => {
    const slot = makeSlot();
    api.listEpisodes.mockResolvedValue([slot]);
    api.getEpisode.mockResolvedValue({
      slot,
      members: [
        makeMember({
          file_state: 'ready',
          can_switch: false,
          switch_block: 'retire_action',
        }),
      ],
      swaps: [],
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    const member = wrapper.get('[data-testid="member-1"]');
    expect(member.find('[data-testid="member-switch"]').exists()).toBe(false);
    expect(member.get('[data-testid="member-blocked"]').text()).toContain(
      '要换版，请改选「直接永久删除」'
    );
  });

  it('reloads the episode when the page was stale (409)', async () => {
    api.listEpisodes.mockResolvedValue([makeSlot()]);
    api.getEpisode.mockResolvedValue(makeDetail());
    api.switchVersion.mockRejectedValue({
      status: 409,
      msg_en: 'The episode changed meanwhile; reload it',
      msg_zh: '这一集刚被改过，请刷新',
      error_type: 'version_conflict',
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    await wrapper
      .get('[data-testid="member-1"] [data-testid="member-switch"]')
      .trigger('click');
    await wrapper.get('[data-testid="switch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(message.warning).toHaveBeenCalledWith(
      '这一集刚被别处更新，已重新加载最新状态，请再确认一次。'
    );
    expect(message.error).not.toHaveBeenCalled();
    expect(api.getEpisode).toHaveBeenCalledTimes(2);
    expect(wrapper.find('[data-testid="switch-confirm"]').exists()).toBe(false);
  });

  it('cancels a switch that is still downloading', async () => {
    const swapping = makeSlot({
      state: 'pinned_swapping',
      pinned_member_id: 1,
      swap: {
        swap_id: 5,
        step: 'fetching',
        trigger: 'manual_switch',
        error_code: null,
        error_detail: null,
      },
    });
    api.listEpisodes.mockResolvedValue([swapping]);
    api.getEpisode.mockResolvedValueOnce(
      makeDetail(swapping, [makeSwap({ step: 'fetching' })])
    );
    api.cancelSwap.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: 5, step: 'cancelled' },
    });
    api.getEpisode.mockResolvedValueOnce(
      makeDetail(
        makeSlot({ pinned_member_id: 1, state: 'pinned_unfinished' }),
        [makeSwap({ step: 'cancelled' })]
      )
    );
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    await wrapper.get('[data-testid="swap-cancel"]').trigger('click');
    await flushPromises();

    expect(api.cancelSwap).toHaveBeenCalledWith(5);
    expect(message.info).toHaveBeenCalledWith('已取消换版，没有动任何文件');
    expect(wrapper.find('[data-testid="swap-progress"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it('explains a failed switch and retries it', async () => {
    const failed = makeSlot({
      state: 'pinned_unfinished',
      pinned_member_id: 1,
      swap: {
        swap_id: 5,
        step: 'failed',
        trigger: 'manual_switch',
        error_code: 'name_taken',
        error_detail: null,
      },
    });
    api.listEpisodes.mockResolvedValue([failed]);
    api.getEpisode.mockResolvedValue(
      makeDetail(failed, [
        makeSwap({
          step: 'failed',
          error_code: 'name_taken',
          retired_file_id: 'hash:0',
          retired_action: 'delete',
        }),
      ])
    );
    api.retrySwap.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: 6 },
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    const panel = wrapper.get('[data-testid="swap-failed"]').text();
    expect(panel).toContain('上一次切换没有完成');
    expect(panel).toContain('旧文件已经永久删除');
    expect(panel).not.toContain('没有删除任何文件');

    await wrapper.get('[data-testid="swap-retry"]').trigger('click');
    await flushPromises();
    expect(api.retrySwap).toHaveBeenCalledWith(5);
    expect(message.success).toHaveBeenCalledWith('已重新开始切换');
    wrapper.unmount();
  });

  it.each([
    ['source_lost', 'missing', '重新下载任一个版本', false],
    ['in_use_not_held', 'ready', '请先重新下载使用中的版本', true],
    ['in_use_not_in_place', 'ready', '「未改名的文件」', true],
    ['cannot_see_disk', 'ready', '升级到 5.0', true],
    ['same_file', 'ready', '还有另一个种子用的是同一个文件', true],
  ] as const)(
    'says what the owner can do after %s',
    async (error_code, file_state, text, retries) => {
      const failed = makeSlot({
        state: error_code === 'source_lost' ? 'empty' : 'auto',
        active: null,
        swap: {
          swap_id: 5,
          step: 'failed',
          trigger: 'auto_upgrade',
          error_code,
          error_detail: null,
        },
      });
      const detail = makeDetail(failed, [
        makeSwap({ step: 'failed', error_code, to_member_id: 2 }),
      ]);
      detail.members = detail.members.map((m) =>
        m.member_id === 2 ? { ...m, file_state } : m
      );
      api.listEpisodes.mockResolvedValue([failed]);
      api.getEpisode.mockResolvedValue(detail);
      const wrapper = mountPanel();
      await expandFirst(wrapper);

      expect(wrapper.get('[data-testid="swap-failed"]').text()).toContain(text);
      expect(wrapper.find('[data-testid="swap-retry"]').exists()).toBe(retries);
      wrapper.unmount();
    }
  );

  it('says plainly when the downloader cannot do the switch', async () => {
    const failed = makeSlot({
      state: 'pinned_unfinished',
      pinned_member_id: 1,
      swap: {
        swap_id: 5,
        step: 'failed',
        trigger: 'manual_switch',
        error_code: 'unsupported',
        error_detail: null,
      },
    });
    api.listEpisodes.mockResolvedValue([failed]);
    api.getEpisode.mockResolvedValue(
      makeDetail(failed, [makeSwap({ step: 'failed' })])
    );
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    const panel = wrapper.get('[data-testid="swap-failed"]').text();
    expect(panel).toContain('没办法做这次切换');
    expect(panel).toContain('没有删除任何文件');
  });

  it('says a disabled rule stopped the switch before removing anything', async () => {
    const failed = makeSlot({
      swap: {
        swap_id: 5,
        step: 'failed',
        trigger: 'auto_upgrade',
        error_code: 'rule_disabled',
        error_detail: 'the rule is disabled',
      },
    });
    api.listEpisodes.mockResolvedValue([failed]);
    api.getEpisode.mockResolvedValue(
      makeDetail(failed, [makeSwap({ step: 'failed' })])
    );
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    const panel = wrapper.get('[data-testid="swap-failed"]').text();
    expect(panel).toContain('这个规则已停用');
    expect(panel).toContain('没有删除任何文件');
  });

  it('follows the latest again from a pinned episode', async () => {
    const pinned = makeSlot({
      slot_version: 6,
      state: 'pinned',
      pinned_member_id: 2,
      newer_available: true,
    });
    api.listEpisodes.mockResolvedValue([pinned]);
    api.getEpisode.mockResolvedValue(makeDetail(pinned));
    api.followLatest.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: null, slot_version: 7 },
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    expect(wrapper.get('[data-testid="pinned-notice"]').text()).toContain(
      '有较新版本'
    );
    await wrapper.get('[data-testid="follow-latest"]').trigger('click');
    await flushPromises();

    expect(api.followLatest).toHaveBeenCalledWith({
      slotId: 1,
      slotVersion: 6,
    });
    expect(message.success).toHaveBeenCalledWith('已恢复自动追踪最新');
  });

  it('warns when following the latest cannot download the newest version', async () => {
    const pinned = makeSlot({
      slot_version: 6,
      state: 'pinned',
      pinned_member_id: 2,
      newer_available: true,
    });
    api.listEpisodes.mockResolvedValue([pinned]);
    api.getEpisode.mockResolvedValue(makeDetail(pinned));
    api.followLatest.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: null, slot_version: 7, cannot_stage: true },
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    await wrapper.get('[data-testid="follow-latest"]').trigger('click');
    await flushPromises();

    expect(message.warning).toHaveBeenCalledWith(
      '已恢复自动追踪最新；目前的下载器无法重新下载最新的版本，暂不切换'
    );
    expect(message.success).not.toHaveBeenCalledWith('已恢复自动追踪最新');
  });

  it('says what stops the switch when following the latest changes nothing yet', async () => {
    const pinned = makeSlot({
      slot_version: 6,
      state: 'pinned',
      pinned_member_id: 2,
      newer_available: true,
    });
    api.listEpisodes.mockResolvedValue([pinned]);
    api.getEpisode.mockResolvedValue(makeDetail(pinned));
    api.followLatest.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { swap_id: null, slot_version: 7, switch_block: 'rule_disabled' },
    });
    const wrapper = mountPanel();
    await expandFirst(wrapper);

    await wrapper.get('[data-testid="follow-latest"]').trigger('click');
    await flushPromises();

    expect(message.warning).toHaveBeenCalledWith(
      '已恢复自动追踪最新，但现在不会换上。这个版本或使用中版本的规则已停用。'
    );
    expect(message.success).not.toHaveBeenCalled();
  });

  it('opens the confirm for the old version when asked to switch back', async () => {
    api.listEpisodes.mockResolvedValue([makeSlot()]);
    api.getEpisode.mockResolvedValue(makeDetail());
    const wrapper = mountPanel({ focusSlotId: 1, switchToMemberId: 1 });
    await flushPromises();
    await flushPromises();

    expect(wrapper.find('[data-testid="slot-detail-1"]').exists()).toBe(true);
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'center' });
    expect(wrapper.get('[data-testid="switch-confirm"]').text()).toContain(
      '改用「初版 #1」'
    );
  });
});
