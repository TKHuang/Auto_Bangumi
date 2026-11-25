import { createPinia, setActivePinia } from 'pinia';
import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { useRSSStore } from '@/store/rss';

vi.mock('@/api/rss', () => ({
  apiRSS: {
    get: vi.fn(),
    getPendingCount: vi.fn(),
    update: vi.fn(),
    disableMany: vi.fn(),
    deleteMany: vi.fn(),
    enableMany: vi.fn(),
    refresh: vi.fn(),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({ returnUserLangMsg: (res: { msg_en: string }) => res.msg_en }),
}));

describe('rss store after a batch delete', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiRSS.get).mockReset();
  });

  it('reads the list again when the delete fails partway', async () => {
    vi.mocked(apiRSS.deleteMany).mockRejectedValueOnce({ status: 500 });
    vi.mocked(apiRSS.get).mockResolvedValueOnce([]);
    const store = useRSSStore();
    store.selectedRSS = [1, 2];
    await store.deleteSelected(true);
    await flushPromises();
    expect(apiRSS.get).toHaveBeenCalledTimes(1);
    expect(store.rss).toEqual([]);
    expect(store.selectedRSS).toEqual([]);
  });

  it('does not read the list again after another change fails', async () => {
    vi.mocked(apiRSS.disableMany).mockRejectedValueOnce({ status: 503 });
    const store = useRSSStore();
    store.selectedRSS = [1];
    await store.disableSelected();
    await flushPromises();
    expect(apiRSS.get).not.toHaveBeenCalled();
  });

  it('does not read the list again after a delete refused as unauthorized', async () => {
    vi.mocked(apiRSS.deleteMany).mockRejectedValueOnce({ status: 401 });
    const store = useRSSStore();
    store.selectedRSS = [1];
    await store.deleteSelected();
    await flushPromises();
    expect(apiRSS.get).not.toHaveBeenCalled();
  });
});
