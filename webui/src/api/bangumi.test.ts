import { describe, expect, it, vi } from 'vitest';
import { apiBangumi } from '@/api/bangumi';
import { axios } from '@/utils/axios';
import { ruleTemplate } from '#/bangumi';

vi.mock('@/utils/axios', () => ({ axios: { patch: vi.fn() } }));

describe('apiBangumi.updateRule', () => {
  it('sends back the versions the rule was loaded with', async () => {
    vi.mocked(axios.patch).mockResolvedValue({ data: {} });

    await apiBangumi.updateRule(5, {
      ...ruleTemplate,
      id: 5,
      version: 3,
      series_version: 4,
    });

    const [url, body] = vi.mocked(axios.patch).mock.calls[0];
    expect(url).toBe('api/v1/bangumi/update/5');
    expect(body).toMatchObject({ version: 3, series_version: 4 });
    expect(body).not.toHaveProperty('id');
  });

  it('returns the saved row in the shape the store keeps', async () => {
    vi.mocked(axios.patch).mockResolvedValue({
      data: {
        msg_en: 'ok',
        msg_zh: '好',
        data: { id: 5, filter: '720,HEVC', rss_link: 'a,b', version: 4 },
      },
    });

    const res = await apiBangumi.updateRule(5, { ...ruleTemplate, id: 5 });

    expect(res).toMatchObject({
      msg_en: 'ok',
      msg_zh: '好',
      data: {
        id: 5,
        filter: ['720', 'HEVC'],
        rss_link: ['a', 'b'],
        version: 4,
      },
    });
  });

  it('accepts a response without the saved row', async () => {
    vi.mocked(axios.patch).mockResolvedValue({
      data: { msg_en: 'ok', msg_zh: '好' },
    });

    const res = await apiBangumi.updateRule(5, { ...ruleTemplate, id: 5 });

    expect(res).toEqual({ msg_en: 'ok', msg_zh: '好' });
  });
});
