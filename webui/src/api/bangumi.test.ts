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

describe('apiBangumi.updateRule moving the files', () => {
  it('keeps the move a 202 saved row carries', async () => {
    const relocating = { op_id: 7, state: 'planned', done: 0, total: 3 };
    vi.mocked(axios.patch).mockResolvedValue({
      data: {
        msg_en: 'Moving',
        msg_zh: '搬',
        data: { id: 5, filter: '', rss_link: '', season: 1, relocating },
      },
    });

    const res = await apiBangumi.updateRule(5, { ...ruleTemplate, id: 5 });

    expect(res.data?.relocating).toEqual(relocating);
    expect(res.data?.season).toBe(1);
  });
});
