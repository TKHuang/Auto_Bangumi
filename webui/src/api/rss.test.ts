import { describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { axios } from '@/utils/axios';

vi.mock('@/utils/axios', () => ({
  axios: { delete: vi.fn(), get: vi.fn(), post: vi.fn() },
}));

// What the delete dialog read of feed 3 and its one card.
const SHOWN = { feeds: { '3': 2 }, cards: { '7': 5 } };

describe('apiRSS.delete', () => {
  it('lets the caller say it shows the failure itself', async () => {
    vi.mocked(axios.delete).mockResolvedValue({ data: {} });

    await apiRSS.delete(3, true, SHOWN, true);

    expect(vi.mocked(axios.delete).mock.calls[0]).toEqual([
      'api/v1/rss/delete/3',
      {
        params: { file: true },
        data: { shown: SHOWN },
        suppressErrorMessage: true,
      },
    ]);
  });

  it('shows the server error by default', async () => {
    vi.mocked(axios.delete).mockClear().mockResolvedValue({ data: {} });

    await apiRSS.delete(3, false, SHOWN);

    expect(vi.mocked(axios.delete).mock.calls[0]).toEqual([
      'api/v1/rss/delete/3',
      {
        params: { file: false },
        data: { shown: SHOWN },
        suppressErrorMessage: false,
      },
    ]);
  });
});

describe('apiRSS.targets', () => {
  it('asks what deleting the feeds touches, every id in the query', async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { shown: SHOWN, bangumi: [] },
    });

    const targets = await apiRSS.targets([3, 4], 'delete');

    expect(vi.mocked(axios.get).mock.calls[0]).toEqual([
      'api/v1/rss/targets?rss_id=3&rss_id=4&change=delete',
    ]);
    expect(targets.shown).toEqual(SHOWN);
  });
});

describe('apiRSS.deleteMany', () => {
  it('sends the ids with what the dialog showed of them', async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: {} });

    await apiRSS.deleteMany([3], true, SHOWN);

    expect(vi.mocked(axios.post).mock.calls[0]).toEqual([
      'api/v1/rss/delete/many',
      { rss_ids: [3], shown: SHOWN },
      { params: { file: true } },
    ]);
  });
});

describe('apiRSS.removePending', () => {
  it('sends the bangumi ids as the body of a DELETE on the feed', async () => {
    vi.mocked(axios.delete)
      .mockClear()
      .mockResolvedValue({ data: { data: { removed: 2 } } });

    const result = await apiRSS.removePending(3, [11, 12]);

    expect(vi.mocked(axios.delete).mock.calls[0]).toEqual([
      'api/v1/rss/aggregate/pending/3',
      { data: [11, 12] },
    ]);
    expect(result).toEqual({ data: { removed: 2 } });
  });
});
