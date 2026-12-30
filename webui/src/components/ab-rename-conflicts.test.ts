// @vitest-environment jsdom
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbRenameConflicts from './ab-rename-conflicts.vue';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { RenameConflict } from '#/episode-version';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

function row(
  torrent_id: number,
  status: RenameConflict['status'],
  error: string | null = null
): RenameConflict {
  return {
    torrent_id,
    bangumi_id: 1,
    bangumi_title: '令和的斑小姐',
    torrent_name: `[TV版&无修版] 令和的斑小姐 - EP${torrent_id}`,
    torrent_hash: `h${torrent_id}`,
    conflict_target: status === 'conflict' ? '令和的斑小姐 S01E10.mp4' : null,
    status,
    error,
  };
}

function mountList(conflicts: RenameConflict[]) {
  return mount(AbRenameConflicts, {
    props: { conflicts, runs: {}, busy: false },
    global: { plugins: [useMyI18n().i18n] },
  });
}

describe('files not renamed', () => {
  it('says why a failed rename failed, and offers a retry', async () => {
    const wrapper = mountList([row(11, 'error', 'no_media')]);
    const item = wrapper.get('[data-testid="rename-conflict-11"]');

    expect(item.get('[data-testid="rename-error"]').text()).toContain(
      '下载器里这个种子没有视频文件'
    );
    expect(item.text()).not.toContain('撞到的文件名');
    expect(wrapper.text()).toContain('系统会在每次改名排程自动再试');

    await item.get('[data-testid="rename-retry"]').trigger('click');
    expect(wrapper.emitted('retry')).toEqual([[[11]]]);
  });

  it.each([
    ['not_held', '下载器里已经没有这个种子'],
    ['owners', '你自己添加的种子'],
    ['file_gone', '硬盘上已经没有它的视频文件'],
    ['shared', '另一部番的卡片也有同一个种子'],
  ])('says why a %s file waits, and speaks of no taken name', (error, text) => {
    const wrapper = mountList([
      { ...row(13, 'conflict', error), conflict_target: null },
    ]);

    expect(wrapper.get('[data-testid="rename-error"]').text()).toContain(text);
    expect(wrapper.text()).not.toContain('撞到的文件名');
    expect(wrapper.findAll('.rc-group__why')).toHaveLength(0);
  });

  it.each(['not_held', 'owners', 'file_gone', 'shared'])(
    'offers to let a %s file go',
    async (error) => {
      const wrapper = mountList([
        { ...row(13, 'conflict', error), conflict_target: null },
      ]);

      await wrapper.get('[data-testid="rename-let-go"]').trigger('click');

      expect(wrapper.emitted('letGo')).toEqual([[13]]);
    }
  );

  it.each([
    ['conflict', null],
    ['conflict', 'subtitle'],
    ['error', 'move'],
    ['error', 'downloader'],
    ['error', 'same_file'],
  ] as const)('lets no %s of %s go', (status, error) => {
    const wrapper = mountList([row(14, status, error)]);

    expect(wrapper.find('[data-testid="rename-let-go"]').exists()).toBe(false);
  });

  it('says what ends the wait of a file two torrents name', () => {
    const wrapper = mountList([row(17, 'error', 'same_file')]);

    const text = wrapper.get('[data-testid="rename-error"]').text();
    expect(text).toContain('还有另一个种子用的是同一个文件');
    expect(text).toContain('重新校验');
  });

  it('says that the video is in place when only a subtitle has no name', () => {
    const wrapper = mountList([
      {
        ...row(15, 'conflict', 'subtitle'),
        conflict_target: '令和的斑小姐 S01E10.zh.ass',
      },
      row(16, 'error', 'subtitle'),
    ]);

    const waits = wrapper.get('[data-testid="rename-conflict-15"]').text();
    expect(waits).toContain('视频已经就位，不用处理');
    expect(waits).toContain('令和的斑小姐 S01E10.zh.ass');
    expect(waits).not.toContain('会自动再试');
    expect(wrapper.get('[data-testid="rename-conflict-16"]').text()).toContain(
      '会自动再试'
    );
  });

  it('names the taken file for a conflict and explains both kinds in one group', () => {
    const wrapper = mountList([row(10, 'conflict'), row(12, 'error', 'nope')]);

    expect(wrapper.get('[data-testid="rename-conflict-10"]').text()).toContain(
      '撞到的文件名：'
    );
    expect(
      wrapper
        .get('[data-testid="rename-conflict-12"] [data-testid="rename-error"]')
        .text()
    ).toContain('没有记录原因');
    expect(wrapper.findAll('.rc-group__why')).toHaveLength(2);
  });
});
