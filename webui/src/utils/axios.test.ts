import { beforeEach, describe, expect, it, vi } from 'vitest';
import { axios } from '@/utils/axios';
import { useMessage } from '@/hooks/useMessage';

vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    returnUserLangText: (texts: Record<string, string>) => texts.en,
  }),
}));
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ isLoggedIn: { value: true } }),
}));

describe('axios error interceptor', () => {
  beforeEach(() => {
    vi.mocked(useMessage().error).mockClear();
  });

  it('passes the error_type of a 409 on to the caller', async () => {
    const conflict = {
      config: { suppressErrorMessage: true },
      response: {
        status: 409,
        data: {
          msg_en: 'changed elsewhere',
          msg_zh: '',
          error_type: 'version_conflict',
        },
      },
    };

    await expect(
      axios.patch(
        'api/v1/bangumi/update/1',
        {},
        {
          adapter: () => Promise.reject(conflict),
        }
      )
    ).rejects.toEqual({
      status: 409,
      msg_en: 'changed elsewhere',
      msg_zh: '',
      error_type: 'version_conflict',
    });
  });

  function notFound(suppressErrorMessage?: boolean) {
    const reply = {
      config: { suppressErrorMessage },
      response: { status: 404, data: { msg_en: 'Torrent 7 not found.' } },
    };
    return axios.post('api/v1/bangumi/rename-conflicts/7/retry', null, {
      suppressErrorMessage,
      adapter: () => Promise.reject(reply),
    });
  }

  it('leaves a quiet 404 to the caller', async () => {
    await expect(notFound(true)).rejects.toMatchObject({ status: 404 });

    expect(useMessage().error).not.toHaveBeenCalled();
  });

  it('still shows the server message of a 404 nobody asked to keep quiet', async () => {
    await expect(notFound()).rejects.toMatchObject({ status: 404 });

    expect(useMessage().error).toHaveBeenCalledWith('Torrent 7 not found.');
  });
});
