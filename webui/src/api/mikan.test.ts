import { readFileSync } from 'node:fs';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiMikan } from '@/api/mikan';
import { axios } from '@/utils/axios';
import { errorKey } from '@/utils/mikan';
import type { MikanApiError } from '#/mikan';

vi.mock('@/utils/axios', () => ({ axios: { get: vi.fn(), post: vi.fn() } }));

const texts = ['en', 'zh-CN'].map((name) =>
  JSON.parse(
    readFileSync(new URL(`../i18n/${name}.json`, import.meta.url), 'utf8')
  )
);

const changes: [string, () => Promise<unknown>][] = [
  [
    'subscribe',
    () =>
      apiMikan.subscribe({
        mikan_bangumi_id: 4031,
        subgroup_id: 583,
        language: 2,
      }),
  ],
  [
    'unsubscribe',
    () =>
      apiMikan.unsubscribe({
        mikan_bangumi_id: 4031,
        subgroup_id: 583,
        keep_bangumi: true,
        shown: { cards: {} },
      }),
  ],
  [
    'unsubscribeCard',
    () =>
      apiMikan.unsubscribeCard(10, {
        keep_bangumi: true,
        shown: { cards: {} },
      }),
  ],
];

const failure = (request: () => Promise<unknown>) =>
  request().then(
    () => {
      throw new Error('it did not fail');
    },
    (err: MikanApiError) => err
  );

describe('a failed subscribe or unsubscribe', () => {
  beforeEach(() => {
    vi.mocked(axios.post).mockReset();
    vi.mocked(axios.get).mockReset();
  });

  it.each(changes)(
    '%s keeps what Mikan did and which cards still wait',
    async (_, request) => {
      vi.mocked(axios.post).mockRejectedValue({
        status: 409,
        detail: {
          error_code: 'op_in_flight',
          msg_en: 'Mikan has unsubscribed the show, but …',
          msg_zh: '',
          remote: 'unsubscribed',
          pending_bangumi_ids: [10, 11],
        },
      });

      expect(await failure(request)).toMatchObject({
        remote: 'unsubscribed',
        pending_bangumi_ids: [10, 11],
      });
    }
  );

  it.each(changes)(
    '%s keeps that nobody knows whether Mikan did it',
    async (_, request) => {
      vi.mocked(axios.post).mockRejectedValue({
        status: 502,
        detail: { error_code: 'mikan_unreachable', remote_state: 'unknown' },
      });

      expect((await failure(request)).remote_state).toBe('unknown');
    }
  );

  // A broken connection, a proxy's own error page, a crash of AutoBangumi.
  it.each(
    changes.flatMap(([name, request]) =>
      [
        { status: undefined, detail: undefined },
        { status: 504, detail: '<html>Gateway Time-out</html>' },
        { status: 500, detail: 'Internal Server Error' },
      ].map((lost) => [name, lost, request] as const)
    )
  )(
    '%s never says nothing was changed when the answer is lost: %o',
    async (_, lost, request) => {
      vi.mocked(axios.post).mockRejectedValue(lost);

      const err = await failure(request);

      expect(err.remote_state).toBe('unknown');
      const key = errorKey(err)!.split('.');
      for (const locale of texts) {
        const text = key.reduce((node, part) => node[part], locale) as string;
        expect(text).not.toMatch(/nothing (here )?was changed|没有做任何/i);
      }
    }
  );

  it('leaves a sure refusal and a failed read as they are', async () => {
    vi.mocked(axios.post).mockRejectedValue({
      status: 409,
      detail: { error_code: 'mikan_auth_failed' },
    });
    vi.mocked(axios.get).mockRejectedValue({ status: undefined });

    expect((await failure(changes[0][1])).remote_state).toBeUndefined();
    const read = await failure(() => apiMikan.detail(4031));
    expect(read.remote_state).toBeUndefined();
    expect(errorKey(read)).toBe('mikan.errors.no_answer');
  });
});
