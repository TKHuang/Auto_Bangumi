import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { useRSSStore } from '@/store/rss';
import type { RSS } from '#/rss';

vi.mock('@/api/rss', () => ({
  apiRSS: { get: vi.fn(), getPendingCounts: vi.fn() },
}));
vi.mock('@/hooks/useApi', () => ({
  useApi: () => ({ execute: vi.fn() }),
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

describe('rss store getAll', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiRSS.get).mockReset();
  });

  it('keeps the latest list when an older request answers after it', async () => {
    let answerOld!: (rows: RSS[]) => void;
    vi.mocked(apiRSS.get)
      .mockImplementationOnce(
        () =>
          new Promise<RSS[]>((resolve) => {
            answerOld = resolve;
          })
      )
      .mockResolvedValueOnce([feed(8)]);
    const store = useRSSStore();
    const older = store.getAll();
    await store.getAll();
    answerOld([]);
    await older;
    expect(store.rss.map(({ id }) => id)).toEqual([8]);
  });

  it('shows a single request as before', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce([feed(7), feed(8)]);
    const store = useRSSStore();
    await store.getAll();
    expect(store.rss.map(({ id }) => id)).toEqual([8, 7]);
  });

  it('shows an older reply when the newer request fails', async () => {
    let answerOld!: (rows: RSS[]) => void;
    vi.mocked(apiRSS.get)
      .mockImplementationOnce(
        () =>
          new Promise<RSS[]>((resolve) => {
            answerOld = resolve;
          })
      )
      .mockRejectedValueOnce(new Error('503'));
    const store = useRSSStore();
    const older = store.getAll();
    await expect(store.getAll()).rejects.toThrow('503');
    answerOld([feed(1), feed(8)]);
    await older;
    expect(store.rss.map(({ id }) => id)).toEqual([8, 1]);
  });

  it('shows an older reply that answers before the newer one', async () => {
    let answerNew!: (rows: RSS[]) => void;
    vi.mocked(apiRSS.get)
      .mockResolvedValueOnce([feed(7)])
      .mockImplementationOnce(
        () =>
          new Promise<RSS[]>((resolve) => {
            answerNew = resolve;
          })
      );
    const store = useRSSStore();
    const older = store.getAll();
    const newer = store.getAll();
    await older;
    expect(store.rss.map(({ id }) => id)).toEqual([7]);
    answerNew([feed(8)]);
    await newer;
    expect(store.rss.map(({ id }) => id)).toEqual([8]);
  });

  it('keeps a deleted RSS out of a reply sent before the delete', async () => {
    let answerOld!: (rows: RSS[]) => void;
    vi.mocked(apiRSS.get)
      .mockResolvedValueOnce([feed(7), feed(9)])
      .mockImplementationOnce(
        () =>
          new Promise<RSS[]>((resolve) => {
            answerOld = resolve;
          })
      )
      .mockRejectedValueOnce(new Error('503'));
    const store = useRSSStore();
    await store.getAll();
    const beforeDelete = store.getAll();
    store.forgetDeleted(9);
    expect(store.rss.map(({ id }) => id)).toEqual([7]);
    await expect(store.getAll()).rejects.toThrow('503');
    answerOld([feed(7), feed(8), feed(9)]);
    await beforeDelete;
    expect(store.rss.map(({ id }) => id)).toEqual([8, 7]);
  });

  it('shows an RSS listed by a request sent after its id was forgotten', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce([feed(7), feed(9)]);
    const store = useRSSStore();
    store.forgetDeleted(9);
    await store.getAll();
    expect(store.rss.map(({ id }) => id)).toEqual([9, 7]);
  });
});

describe('rss store pending counts', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiRSS.get).mockReset();
    vi.mocked(apiRSS.getPendingCounts).mockReset();
  });

  const feeds = Array.from({ length: 20 }, (_, index) => feed(index + 1));

  it('reads the counts of 20 feeds with one request', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce(feeds);
    vi.mocked(apiRSS.getPendingCounts).mockResolvedValueOnce({
      counts: { '3': 2, '20': 5 },
    });
    const store = useRSSStore();
    await store.refreshListAndPending();
    expect(apiRSS.getPendingCounts).toHaveBeenCalledTimes(1);
    expect(store.pendingCounts[3]).toBe(2);
    expect(store.pendingCounts[20]).toBe(5);
    expect(store.pendingCounts[1]).toBe(0);
    expect(Object.keys(store.pendingCounts)).toHaveLength(20);
  });

  it('shares one request between callers that refresh at once', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce(feeds);
    let answer!: (reply: { counts: Record<string, number> }) => void;
    vi.mocked(apiRSS.getPendingCounts).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        })
    );
    const store = useRSSStore();
    await store.getAll();
    const first = store.refreshPendingCounts();
    const second = store.refreshPendingCounts();
    answer({ counts: { '1': 1 } });
    await Promise.all([first, second]);
    expect(apiRSS.getPendingCounts).toHaveBeenCalledTimes(1);
    expect(store.pendingCounts[1]).toBe(1);
  });

  it('keeps the counts shown when the read fails', async () => {
    vi.mocked(apiRSS.get).mockResolvedValueOnce([feed(1), feed(2)]);
    vi.mocked(apiRSS.getPendingCounts)
      .mockResolvedValueOnce({ counts: { '1': 4 } })
      .mockRejectedValueOnce(new Error('503'));
    const store = useRSSStore();
    await store.refreshListAndPending();
    await store.refreshPendingCounts();
    expect(store.pendingCounts).toEqual({ 1: 4, 2: 0 });
  });
});
