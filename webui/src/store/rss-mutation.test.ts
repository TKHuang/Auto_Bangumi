import { createPinia, setActivePinia } from 'pinia';
import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { useRSSStore } from '@/store/rss';
import type { RSS } from '#/rss';

vi.mock('@/api/rss', () => ({
  apiRSS: {
    get: vi.fn(),
    getPendingCounts: vi.fn(),
    update: vi.fn(),
    disableMany: vi.fn(),
    delete: vi.fn(),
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
  useMyI18n: () => ({
    returnUserLangMsg: (res: { msg_en: string }) => res.msg_en,
  }),
}));

function feed(id: number): RSS {
  return {
    id,
    name: `Feed ${id}`,
    url: `https://mikan.test/${id}`,
    aggregate: false,
    parser: 'mikan',
    enabled: true,
    last_update: null,
    last_status: null,
    last_error: null,
  };
}

function pendingList() {
  let answer!: (rows: RSS[]) => void;
  const reply = new Promise<RSS[]>((resolve) => {
    answer = resolve;
  });
  return { reply, answer: (rows: RSS[]) => answer(rows) };
}

describe('rss store after a batch delete', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiRSS.get).mockReset();
    vi.mocked(apiRSS.getPendingCounts).mockResolvedValue({ counts: {} });
  });

  it('reads the list again when the answer of a delete is lost', async () => {
    vi.mocked(apiRSS.deleteMany).mockRejectedValueOnce({ status: 500 });
    vi.mocked(apiRSS.get).mockResolvedValueOnce([]);
    const store = useRSSStore();
    store.selectedRSS = [1, 2];
    await store.deleteSelected(true, {});
    await flushPromises();
    expect(apiRSS.get).toHaveBeenCalledTimes(1);
    expect(store.rss).toEqual([]);
    expect(store.selectedRSS).toEqual([]);
  });

  it('keeps deleted feeds out of a list reply sent before the delete', async () => {
    const older = pendingList();
    vi.mocked(apiRSS.get)
      .mockResolvedValueOnce([feed(1), feed(2), feed(3)])
      .mockImplementationOnce(() => older.reply)
      .mockRejectedValueOnce({ status: 503 });
    vi.mocked(apiRSS.deleteMany).mockResolvedValueOnce({
      msg_en: '',
      msg_zh: '',
    } as never);
    const store = useRSSStore();
    await store.getAll();
    const beforeDelete = store.getAll();
    store.selectedRSS = [1, 2];
    await store.deleteSelected(false, {});
    await flushPromises();
    older.answer([feed(1), feed(2), feed(3)]);
    await beforeDelete;
    expect(store.rss.map(({ id }) => id)).toEqual([3]);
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
    await store.deleteSelected(false, {});
    await flushPromises();
    expect(apiRSS.get).not.toHaveBeenCalled();
  });
});

describe('rss store single delete', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiRSS.get).mockReset();
  });

  it('keeps the deleted feed out of a list reply sent before the delete', async () => {
    const older = pendingList();
    vi.mocked(apiRSS.get)
      .mockResolvedValueOnce([feed(7), feed(9)])
      .mockImplementationOnce(() => older.reply);
    vi.mocked(apiRSS.delete).mockResolvedValueOnce({
      msg_en: '',
      msg_zh: '',
    } as never);
    const store = useRSSStore();
    await store.getAll();
    const beforeDelete = store.getAll();
    await store.deleteOne(9, false, { feeds: { '9': 2 } });
    expect(apiRSS.delete).toHaveBeenCalledWith(
      9,
      false,
      { feeds: { '9': 2 } },
      true
    );
    expect(store.rss.map(({ id }) => id)).toEqual([7]);
    older.answer([feed(7), feed(9)]);
    await beforeDelete;
    expect(store.rss.map(({ id }) => id)).toEqual([7]);
  });

  it('keeps the feed when the delete fails', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce([feed(7), feed(9)]);
    vi.mocked(apiRSS.delete).mockRejectedValueOnce({ status: 500 });
    const store = useRSSStore();
    await store.getAll();
    await expect(store.deleteOne(9, false, {})).rejects.toEqual({
      status: 500,
    });
    expect(store.rss.map(({ id }) => id)).toEqual([9, 7]);
  });
});
