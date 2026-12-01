import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { useRSSStore } from '@/store/rss';
import type { RSS } from '#/rss';

vi.mock('@/api/rss', () => ({
  apiRSS: { get: vi.fn(), getPendingCount: vi.fn() },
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
