import { beforeEach, describe, expect, it, vi } from 'vitest';
import { axios } from '@/utils/axios';
import { useMessage } from '@/hooks/useMessage';
import { useAuth } from '@/hooks/useAuth';
import { onStaleView } from '@/utils/stale-view';

vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t: (key: string) => key,
    returnUserLangText: (texts: Record<string, string>) => texts.en,
  }),
}));
const isLoggedIn = { value: true };
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ isLoggedIn }),
}));

describe('axios error interceptor', () => {
  beforeEach(() => {
    vi.mocked(useMessage().error).mockClear();
  });

  it('words a stale_view 409 plainly, even for a quiet caller, and asks pages to reload', async () => {
    vi.mocked(useMessage().warning).mockClear();
    const reload = vi.fn();
    const stop = onStaleView(reload);
    const stale = {
      config: { suppressErrorMessage: true },
      response: {
        status: 409,
        data: {
          status: false,
          error_code: 'stale_view',
          msg_en: 'This page was loaded before AutoBangumi checked it.',
          msg_zh: '',
          error_type: 'stale_view',
        },
      },
    };

    await expect(
      axios.delete('api/v1/rss/delete/1', {
        adapter: () => Promise.reject(stale),
      })
    ).rejects.toMatchObject({ status: 409, error_type: 'stale_view' });
    stop();

    expect(useMessage().warning).toHaveBeenCalledWith('notify.stale_view');
    expect(useMessage().error).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalledTimes(1);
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
      detail: conflict.response.data,
    });
  });

  it('keeps a Mikan error code and stays logged in to AutoBangumi', async () => {
    const body = {
      status: false,
      error_code: 'mikan_auth_failed',
      msg_en: 'Mikan rejected the saved password.',
      msg_zh: '',
    };
    const reply = {
      config: { suppressErrorMessage: true },
      response: { status: 409, data: body },
    };

    await expect(
      axios.post(
        'api/v1/mikan/subscribe',
        {},
        {
          adapter: () => Promise.reject(reply),
        }
      )
    ).rejects.toMatchObject({ status: 409, detail: body });
    expect(useAuth().isLoggedIn.value).toBe(true);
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
