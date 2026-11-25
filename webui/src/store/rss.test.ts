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
      .mockImplementationOnce(() => new Promise<RSS[]>((resolve) => { answerOld = resolve; }))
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
});
