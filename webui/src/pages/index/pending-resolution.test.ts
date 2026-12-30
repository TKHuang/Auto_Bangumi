// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PendingResolution from './pending-resolution.vue';
import { apiPendingResolution } from '@/api/pendingResolution';
import type { PendingItem, RetryResult } from '@/api/pendingResolution';
import { useMessage } from '@/hooks/useMessage';
import { useMyI18n } from '@/hooks/useMyI18n';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/pendingResolution', () => ({
  apiPendingResolution: { list: vi.fn(), retry: vi.fn(), resolve: vi.fn() },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});

const api = vi.mocked(apiPendingResolution);
const { success, warning } = useMessage();

const row: PendingItem = {
  info_hash: 'a'.repeat(40),
  raw_name: '[G] Show 01',
  homepage: null,
  url: 'magnet:?xt=urn:btih:a',
  rss_id: 1,
  first_seen_at: '2026-12-01T00:00:00',
  attempt_count: 0,
  last_error: null,
  last_attempt_at: null,
};

function answer(outcome: RetryResult['outcome']): RetryResult {
  return {
    info_hash: row.info_hash,
    resolved: outcome === 'stored' || outcome === 'held_for_review',
    outcome,
  };
}

/** Click Retry on the one row; `after` is what the list then holds. */
async function retry(after: PendingItem[]) {
  api.list.mockResolvedValueOnce({ items: [row], total: 1 });
  const page = mount(PendingResolution);
  await flushPromises();
  api.list.mockResolvedValue({ items: after, total: after.length });
  await page.get('.actions button').trigger('click');
  await flushPromises();
  const text = page.text();
  page.unmount();
  return text;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('retry on the pending page', () => {
  it('drops a stored torrent from the list without a warning', async () => {
    api.retry.mockResolvedValue(answer('stored'));
    expect(await retry([])).not.toContain(row.raw_name);
    expect(success).toHaveBeenCalledWith(expect.stringContaining('已加入番剧'));
    expect(warning).not.toHaveBeenCalled();
  });

  it('leaves a failure to the error the list shows', async () => {
    api.retry.mockResolvedValue(answer('still_pending'));
    const text = await retry([{ ...row, last_error: 'HTTP 503' }]);
    expect(text).toContain('HTTP 503');
    expect(success).not.toHaveBeenCalled();
    expect(warning).not.toHaveBeenCalled();
  });

  it.each([
    ['busy', '正在刷新或重新订阅'],
    ['gone', '已不在待解析列表'],
    ['held_for_review', '待审核订阅'],
    ['excluded_by_filter', '编辑这部番剧的过滤规则'],
    ['rule_disabled', '启用这部番剧'],
    ['deselected', '重新勾选'],
  ] as const)(
    'tells the owner when the retry was %s',
    async (outcome, words) => {
      api.retry.mockResolvedValue(answer(outcome));
      await retry(outcome === 'busy' ? [row] : []);
      expect(warning).toHaveBeenCalledOnce();
      expect(warning).toHaveBeenCalledWith(
        expect.stringContaining(words),
        expect.anything()
      );
      expect(success).not.toHaveBeenCalled();
    }
  );

  it('says the row went and reloads when the server no longer has it', async () => {
    api.retry.mockRejectedValue({ status: 404 });
    expect(await retry([])).not.toContain(row.raw_name);
    expect(warning).toHaveBeenCalledWith(
      expect.stringContaining('已不在待解析列表'),
      expect.anything()
    );
  });
});

describe('naming the show on the pending page', () => {
  it.each([
    ['stored', success, '已加入番剧'],
    ['deselected', warning, '重新勾选'],
  ] as const)(
    'says what became of a torrent that was %s',
    async (outcome, toast, words) => {
      api.list.mockResolvedValue({ items: [row], total: 1 });
      api.resolve.mockResolvedValue({
        info_hash: row.info_hash,
        bangumi_id: 1,
        mikan_bangumi_url: '',
        short_circuited: false,
        outcome,
      });
      const page = mount(PendingResolution);
      await flushPromises();
      await page.findAll('.actions button')[1].trigger('click');
      const [url, title] = page.findAll('.modal input');
      await url.setValue('https://mikanani.me/Home/Bangumi/99#7');
      await title.setValue('Show');
      await page.get('.modal .btn-primary').trigger('click');
      await flushPromises();
      expect(page.find('.modal').exists()).toBe(false);
      page.unmount();
      expect(toast).toHaveBeenCalledOnce();
      expect(vi.mocked(toast).mock.calls[0][0]).toContain(words);
    }
  );
});
