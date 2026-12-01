import { describe, expect, it, vi } from 'vitest';
import { apiRSS } from '@/api/rss';
import { axios } from '@/utils/axios';

vi.mock('@/utils/axios', () => ({ axios: { delete: vi.fn() } }));

describe('apiRSS.delete', () => {
  it('lets the caller say it shows the failure itself', async () => {
    vi.mocked(axios.delete).mockResolvedValue({ data: {} });

    await apiRSS.delete(3, true, true);

    expect(vi.mocked(axios.delete).mock.calls[0]).toEqual([
      'api/v1/rss/delete/3',
      { params: { file: true }, suppressErrorMessage: true },
    ]);
  });

  it('shows the server error by default', async () => {
    vi.mocked(axios.delete).mockClear().mockResolvedValue({ data: {} });

    await apiRSS.delete(3);

    expect(vi.mocked(axios.delete).mock.calls[0]).toEqual([
      'api/v1/rss/delete/3',
      { params: { file: false }, suppressErrorMessage: false },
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
