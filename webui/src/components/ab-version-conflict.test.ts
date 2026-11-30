// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AbVersionConflict from './ab-version-conflict.vue';
import { makeConflict, makeMember } from './episode-versions.fixtures';
import { apiEpisodeVersions } from '@/api/episode-versions';
import { useMessage } from '@/hooks/useMessage';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { VersionConflict } from '#/episode-version';

localStorage.setItem('lang', 'zh-CN');

vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: { resolveConflict: vi.fn() },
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
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

const api = vi.mocked(apiEpisodeVersions);
const message = useMessage();

const FILE_REMOVING = ['keep_current', 'use_this'];

function mountConflict(
  conflict: VersionConflict,
  replacedAction: 'trash' | 'delete' = 'trash'
) {
  return mount(AbVersionConflict, {
    props: { conflict, replacedAction },
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbPopup: PopupStub },
    },
  });
}

function actionsShown(wrapper: ReturnType<typeof mountConflict>) {
  return wrapper
    .findAll('[data-action]')
    .map((b) => b.attributes('data-action'));
}

function otherGroup(overrides: Partial<VersionConflict> = {}) {
  return makeConflict({
    slot_id: 8,
    bangumi_title: '悲劇 BOSS 第二季',
    episode_label: '第 1 集',
    official_name: '悲劇 BOSS S02E01',
    reason: 'other_group',
    hold_kind: 'other_line',
    removes_files: true,
    held: [
      makeMember({
        member_id: 21,
        label: '初版 #1',
        group_name: '弗里吉亞宮內廳字幕組&LoliHouse',
        torrent_name: '[弗里吉亚宫内厅字幕组&LoliHouse] S2 - 01',
        hold_reason: 'other_group',
        hold_kind: 'other_line',
        file_state: 'ready',
      }),
    ],
    actions: ['keep_both', 'keep_current', 'use_this'],
    ...overrides,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('a misread-episode hold', () => {
  it.each(['multi_candidates', 'parse_disagree', 'token_mismatch'] as const)(
    '%s offers only the API actions and never a file-removing one',
    (reason) => {
      const wrapper = mountConflict(makeConflict({ reason }));

      expect(actionsShown(wrapper)).toEqual([
        'reparse',
        'assign_episode',
        'dismiss',
      ]);
      expect(
        actionsShown(wrapper).some((a) => FILE_REMOVING.includes(a ?? ''))
      ).toBe(false);
      expect(wrapper.text()).toContain('重新解析（推薦）');
      expect(wrapper.text()).toContain('這類異常不提供刪檔按鈕');
      expect(wrapper.text()).not.toContain('回收站');
    }
  );

  it('explains in plain words and lists the files on demand', async () => {
    const wrapper = mountConflict(makeConflict());

    expect(wrapper.text()).toContain(
      '有 2 個檔案都被算成第 3 集，都想改名成 碧藍之海 S03E03。'
    );
    expect(wrapper.text()).not.toContain('[ANi] 碧藍之海 第三季 - 3 - 04');
    await wrapper.get('.vs-conflict__toggle').trigger('click');
    expect(wrapper.text()).toContain('[ANi] 碧藍之海 第三季 - 3 - 04');
  });

  it('reparses the whole group and reports where each file goes', async () => {
    api.resolveConflict.mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: {
        action: 'reparse',
        torrents: [
          { torrent_id: 11, torrent_name: 'A - 3 - 04', episode_key: 'E04' },
          { torrent_id: 12, torrent_name: 'A - 3 - 05', episode_key: null },
        ],
      },
    });
    const wrapper = mountConflict(makeConflict());

    await wrapper.get('[data-action="reparse"]').trigger('click');
    await flushPromises();

    expect(api.resolveConflict).toHaveBeenCalledWith(3, { action: 'reparse' });
    expect(message.success).toHaveBeenCalledWith(
      '下次改名時會重新解析：A - 3 - 04 → E04、A - 3 - 05 → 未知集數'
    );
    expect(wrapper.emitted('resolved')).toHaveLength(1);
  });

  it('assigns an episode only after a valid key is typed', async () => {
    api.resolveConflict.mockResolvedValue({ msg_en: '', msg_zh: '放好了' });
    const wrapper = mountConflict(makeConflict());

    await wrapper.get('[data-action="assign_episode"]').trigger('click');
    await wrapper
      .get('[data-testid="assign-episode-input"]')
      .setValue('S01E04');
    await wrapper.get('[data-testid="assign-form"]').trigger('submit');
    expect(wrapper.find('[data-testid="assign-invalid"]').exists()).toBe(true);
    expect(api.resolveConflict).not.toHaveBeenCalled();

    await wrapper.findAll('input[type="radio"]')[1].setValue(true);
    await wrapper.get('[data-testid="assign-episode-input"]').setValue('e4');
    await wrapper.get('[data-testid="assign-form"]').trigger('submit');
    await flushPromises();

    expect(api.resolveConflict).toHaveBeenCalledWith(3, {
      action: 'assign_episode',
      member_id: 12,
      episode_key: 'E04',
    });
  });
});

describe('a release of another line', () => {
  it('offers keep current, use this and keep both for each held file', () => {
    const wrapper = mountConflict(otherGroup());

    expect(actionsShown(wrapper)).toEqual([
      'keep_current',
      'use_this',
      'keep_both',
    ]);
    expect(wrapper.text()).toContain('保留現有（另一份移到回收站）');
    expect(wrapper.text()).toContain('改用這份（並鎖定）');
    expect(wrapper.text()).toContain('兩份都留');
    expect(wrapper.text()).not.toContain('這類異常不提供刪檔按鈕');
  });

  it('renders only what the API sent', () => {
    const wrapper = mountConflict(otherGroup({ actions: ['keep_both'] }));
    expect(actionsShown(wrapper)).toEqual(['keep_both']);
  });

  it('confirms before keeping the current file and says where the other goes', async () => {
    api.resolveConflict.mockResolvedValue({
      msg_en: 'Kept the current version',
      msg_zh: '已保留現有版本，另一份已移除',
    });
    const wrapper = mountConflict(otherGroup(), 'delete');

    expect(wrapper.text()).toContain('保留現有（另一份永久刪除）');
    await wrapper.get('[data-action="keep_current"]').trigger('click');
    expect(api.resolveConflict).not.toHaveBeenCalled();
    expect(
      wrapper.get('[data-testid="keep-current-confirm"]').text()
    ).toContain('會被永久刪除，無法還原');

    await wrapper.get('[data-testid="keep-current-submit"]').trigger('click');
    await flushPromises();
    expect(api.resolveConflict).toHaveBeenCalledWith(8, {
      action: 'keep_current',
      member_id: 21,
    });
    expect(message.success).toHaveBeenCalledWith(
      '已保留現有版本，另一份已移除'
    );
  });

  it('uses the held file through the switch confirm', async () => {
    api.resolveConflict.mockResolvedValue({ msg_en: '', msg_zh: '已開始換版' });
    const wrapper = mountConflict(otherGroup());

    await wrapper.get('[data-action="use_this"]').trigger('click');
    expect(wrapper.get('[data-testid="switch-confirm"]').text()).toContain(
      '確認「弗里吉亞宮內廳字幕組&LoliHouse · 初版 #1」的檔案'
    );
    await wrapper.get('[data-testid="switch-confirm-submit"]').trigger('click');
    await flushPromises();

    expect(api.resolveConflict).toHaveBeenCalledWith(8, {
      action: 'use_this',
      member_id: 21,
    });
  });

  it('refreshes instead of failing when the episode is mid-switch', async () => {
    api.resolveConflict.mockRejectedValue({
      status: 409,
      msg_en: 'A switch of this episode is still running',
      msg_zh: '這一集還在換版中',
      error_type: 'swap_in_flight',
    });
    const wrapper = mountConflict(otherGroup());

    await wrapper.get('[data-action="keep_both"]').trigger('click');
    await flushPromises();

    expect(message.warning).toHaveBeenCalled();
    expect(wrapper.emitted('resolved')).toHaveLength(1);
  });

  it('shows a 422 refusal from the API', async () => {
    api.resolveConflict.mockRejectedValue({
      msg_en: 'keep_both is not offered for multi_candidates',
      msg_zh: 'multi_candidates 不提供 keep_both',
      error_type: 'action_not_allowed',
    });
    const wrapper = mountConflict(otherGroup());

    await wrapper.get('[data-action="keep_both"]').trigger('click');
    await flushPromises();

    expect(message.error).toHaveBeenCalledWith(
      'multi_candidates 不提供 keep_both'
    );
    expect(wrapper.emitted('resolved')).toBeUndefined();
  });
});

describe('an official name held by an unknown file', () => {
  it('only offers to check again', async () => {
    api.resolveConflict.mockResolvedValue({
      msg_en: '',
      msg_zh: '下次改名時會重新檢查',
    });
    const wrapper = mountConflict(
      otherGroup({
        reason: 'unmanaged_name',
        hold_kind: 'unmanaged',
        removes_files: false,
        actions: ['recheck'],
      })
    );

    expect(actionsShown(wrapper)).toEqual(['recheck']);
    expect(wrapper.text()).toContain('系統不會動那個檔案');
    await wrapper.get('[data-action="recheck"]').trigger('click');
    await flushPromises();
    expect(api.resolveConflict).toHaveBeenCalledWith(8, {
      action: 'recheck',
      member_id: 21,
    });
  });
});
