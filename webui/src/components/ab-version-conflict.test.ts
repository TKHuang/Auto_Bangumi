// @vitest-environment jsdom
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbVersionConflict from './ab-version-conflict.vue';
import {
  makeConflict,
  makeMember,
  makeOtherLineConflict,
} from './episode-versions.fixtures';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { ConflictDecision, ConflictRun } from '@/utils/conflict-batch';
import type { VersionConflict } from '#/episode-version';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

const FILE_REMOVING = ['keep_current', 'use_this'];

function mountConflict(
  conflict: VersionConflict,
  options: {
    replacedAction?: 'trash' | 'delete';
    decision?: ConflictDecision | null;
    run?: ConflictRun | null;
    locked?: boolean;
  } = {}
) {
  return mount(AbVersionConflict, {
    props: {
      conflict,
      replacedAction: options.replacedAction ?? 'trash',
      decision: options.decision ?? null,
      run: options.run ?? null,
      locked: options.locked ?? false,
    },
    global: { plugins: [useMyI18n().i18n] },
  });
}

function actionsShown(wrapper: ReturnType<typeof mountConflict>) {
  return wrapper
    .findAll('[data-action]')
    .map((b) => b.attributes('data-action'));
}

function decided(wrapper: ReturnType<typeof mountConflict>) {
  return (wrapper.emitted('decide') ?? []).map(([decision]) => decision);
}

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
      expect(wrapper.find('[data-testid="side-left"]').exists()).toBe(false);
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

  it('picks reparse or dismiss at once without sending anything', async () => {
    const wrapper = mountConflict(makeConflict());

    await wrapper.get('[data-action="reparse"]').trigger('click');
    await wrapper.get('[data-action="dismiss"]').trigger('click');

    expect(decided(wrapper)).toEqual([
      { kind: 'reparse' },
      { kind: 'dismiss' },
    ]);
  });

  it('picks an episode only after a valid key is typed', async () => {
    const wrapper = mountConflict(makeConflict());

    await wrapper.get('[data-action="assign_episode"]').trigger('click');
    await wrapper.get('[data-testid="assign-episode-input"]').setValue('abc');
    await wrapper.get('[data-testid="assign-form"]').trigger('submit');
    expect(wrapper.find('[data-testid="assign-invalid"]').exists()).toBe(true);
    expect(decided(wrapper)).toEqual([]);

    await wrapper.findAll('input[type="radio"]')[1].setValue(true);
    await wrapper.get('[data-testid="assign-episode-input"]').setValue('e4');
    await wrapper.get('[data-testid="assign-form"]').trigger('submit');

    expect(decided(wrapper)).toEqual([
      { kind: 'assign_episode', memberId: 12, episodeKey: 'E04' },
    ]);
    expect(wrapper.find('[data-testid="assign-form"]').exists()).toBe(false);
  });

  it('unpicks a picked episode with the same button', async () => {
    const decision: ConflictDecision = {
      kind: 'assign_episode',
      memberId: 11,
      episodeKey: 'E04',
    };
    const wrapper = mountConflict(makeConflict(), { decision });

    expect(wrapper.get('[data-testid="conflict-picked"]').text()).toBe(
      '✓ 已選：放進 E04'
    );
    await wrapper.get('[data-action="assign_episode"]').trigger('click');
    expect(decided(wrapper)).toEqual([decision]);
  });
});

describe('a release of another line', () => {
  it('puts keep-Left in the left card and switch-to-this in the right card', () => {
    const wrapper = mountConflict(makeOtherLineConflict());
    const left = wrapper.get('[data-testid="side-left"]');
    const right = wrapper.get('[data-testid="held-21"]');

    expect(left.text()).toContain('目前使用中 · 左側');
    expect(left.text()).toContain('LoliHouse · 初版 #1');
    expect(left.get('[data-action="keep_current"]').text()).toBe(
      '保留左側這份（右側移到回收站）'
    );
    expect(left.find('[data-action="use_this"]').exists()).toBe(false);

    expect(right.text()).toContain('另一份候選 · 右側');
    expect(right.text()).toContain('弗里吉亚宫内厅字幕组&LoliHouse · 初版 #1');
    expect(right.get('[data-action="use_this"]').text()).toBe(
      '改用右側這份（取代左側並鎖定）'
    );
    expect(right.find('[data-action="keep_current"]').exists()).toBe(false);

    const footer = wrapper.get('.vs-conflict__footer');
    expect(footer.get('[data-action="keep_both"]').text()).toBe('兩份都保留');
    expect(wrapper.text()).not.toContain('這類異常不提供刪檔按鈕');
  });

  it('says the right side is deleted for good under the delete setting', () => {
    const wrapper = mountConflict(makeOtherLineConflict(), {
      replacedAction: 'delete',
      decision: { kind: 'keep_current' },
    });

    expect(wrapper.get('[data-action="keep_current"]').text()).toContain(
      '保留左側這份（永久刪除右側）'
    );
    expect(wrapper.get('[data-testid="conflict-picked"]').text()).toBe(
      '✓ 已選：保留左側（永久刪除右側）'
    );
  });

  it('renders only what the API sent', () => {
    const wrapper = mountConflict(
      makeOtherLineConflict({ actions: ['keep_both'] })
    );
    expect(actionsShown(wrapper)).toEqual(['keep_both']);
  });

  it('emits one pick per click and never calls the API', async () => {
    const wrapper = mountConflict(makeOtherLineConflict());

    await wrapper.get('[data-action="keep_current"]').trigger('click');
    await wrapper.get('[data-action="use_this"]').trigger('click');
    await wrapper.get('[data-action="keep_both"]').trigger('click');

    expect(decided(wrapper)).toEqual([
      { kind: 'keep_current' },
      { kind: 'use_this', memberId: 21 },
      { kind: 'keep_both' },
    ]);
  });

  it('outlines the side that was picked', () => {
    const wrapper = mountConflict(makeOtherLineConflict(), {
      decision: { kind: 'use_this', memberId: 21 },
    });

    expect(wrapper.get('[data-testid="held-21"]').classes()).toContain(
      'vs-side--picked'
    );
    expect(wrapper.get('[data-testid="side-left"]').classes()).not.toContain(
      'vs-side--picked'
    );
    expect(
      wrapper.get('[data-action="use_this"]').attributes('aria-pressed')
    ).toBe('true');
    expect(wrapper.get('[data-testid="conflict-picked"]').text()).toBe(
      '✓ 已選：改用右側「弗里吉亚宫内厅字幕组&LoliHouse · 初版 #1」（左側移到回收站）'
    );
  });

  it('gives each newer version its own switch button', async () => {
    const wrapper = mountConflict(
      makeOtherLineConflict({
        reason: 'pre_existing',
        hold_kind: 'same_line',
        held: [
          makeMember({ member_id: 31, label: 'v2', file_state: 'ready' }),
          makeMember({ member_id: 32, label: 'v3', file_state: 'pending' }),
        ],
      })
    );

    expect(wrapper.get('[data-testid="held-31"]').text()).toContain(
      '較新版本 · 右側'
    );
    expect(wrapper.get('[data-action="keep_current"]').text()).toBe(
      '保留左側這份（右側 2 份都移到回收站）'
    );
    expect(wrapper.get('[data-action="keep_both"]').text()).toBe('全部都保留');
    await wrapper
      .get('[data-testid="held-32"] [data-action="use_this"]')
      .trigger('click');
    expect(decided(wrapper)).toEqual([{ kind: 'use_this', memberId: 32 }]);
  });

  it('shows the progress of a batch and disables picking meanwhile', () => {
    const wrapper = mountConflict(makeOtherLineConflict(), {
      decision: { kind: 'keep_current' },
      run: { phase: 'running' },
      locked: true,
    });

    expect(wrapper.get('[data-testid="conflict-run"]').text()).toBe('處理中…');
    expect(
      wrapper
        .findAll('[data-action]')
        .every((b) => b.element.hasAttribute('disabled'))
    ).toBe(true);
  });

  it('keeps the reason a decision failed in view', () => {
    const wrapper = mountConflict(makeOtherLineConflict(), {
      decision: { kind: 'keep_current' },
      run: {
        phase: 'failed',
        error: {
          errorType: 'retire_refused',
          msg_en: '',
          msg_zh: '檔案沒有被移除',
        },
      },
    });

    expect(wrapper.get('[data-testid="conflict-run"]').text()).toContain(
      '✕ 失敗：檔案沒有被移除'
    );
    expect(wrapper.classes()).toContain('vs-conflict--failed');
  });
});

describe('an official name held by an unknown file', () => {
  it('only offers to check again', async () => {
    const wrapper = mountConflict(
      makeOtherLineConflict({
        reason: 'unmanaged_name',
        hold_kind: 'unmanaged',
        removes_files: false,
        actions: ['recheck'],
      })
    );

    expect(actionsShown(wrapper)).toEqual(['recheck']);
    expect(wrapper.text()).toContain('系統不會動那個檔案');
    await wrapper.get('[data-action="recheck"]').trigger('click');
    expect(decided(wrapper)).toEqual([{ kind: 'recheck' }]);
  });
});
