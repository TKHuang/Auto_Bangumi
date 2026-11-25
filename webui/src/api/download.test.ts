import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiDownload } from '@/api/download';
import { axios } from '@/utils/axios';
import { ruleTemplate } from '#/bangumi';

vi.mock('@/utils/axios', () => ({ axios: { post: vi.fn() } }));

describe('apiDownload.collection', () => {
  beforeEach(() => {
    vi.mocked(axios.post).mockResolvedValue({ data: {} });
  });

  it('sends the saved bangumi id so /rss/collect links new torrents to it', async () => {
    await apiDownload.collection({
      ...ruleTemplate,
      id: 7,
      rss_id: 3,
      filter: ['720', '合集'],
      rss_link: ['https://mikanani.me/RSS/a', 'https://mikanani.me/RSS/b'],
    });

    expect(axios.post).toHaveBeenCalledWith(
      'api/v1/rss/collect',
      expect.objectContaining({
        id: 7,
        rss_id: 3,
        filter: '720,合集',
        rss_link: 'https://mikanani.me/RSS/a,https://mikanani.me/RSS/b',
      })
    );
  });
});
