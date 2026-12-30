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
const { warning } = useMessage();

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
    resolved: outcome === 'resolved',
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
    api.retry.mockResolvedValue(answer('resolved'));
    expect(await retry([])).not.toContain(row.raw_name);
    expect(warning).not.toHaveBeenCalled();
  });

  it('leaves a failure to the error the list shows', async () => {
    api.retry.mockResolvedValue(answer('still_pending'));
    const text = await retry([{ ...row, last_error: 'HTTP 503' }]);
    expect(text).toContain('HTTP 503');
    expect(warning).not.toHaveBeenCalled();
  });

  it.each([
    ['busy', '正在刷新或重新订阅'],
    ['gone', '已不在待解析列表'],
    ['excluded', '没有加入'],
  ] as const)(
    'tells the owner when the retry was %s',
    async (outcome, words) => {
      api.retry.mockResolvedValue(answer(outcome));
      await retry(outcome === 'busy' ? [row] : []);
      expect(warning).toHaveBeenCalledOnce();
      expect(warning).toHaveBeenCalledWith(expect.stringContaining(words));
    }
  );

  it('says the row went and reloads when the server no longer has it', async () => {
    api.retry.mockRejectedValue({ status: 404 });
    expect(await retry([])).not.toContain(row.raw_name);
    expect(warning).toHaveBeenCalledWith(
      expect.stringContaining('已不在待解析列表')
    );
  });
});
