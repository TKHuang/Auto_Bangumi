// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { apiAuth } from '@/api/auth';
import { apiBangumi } from '@/api/bangumi';
import { useAuth } from '@/hooks/useAuth';
import { useBangumiStore } from '@/store/bangumi';
import { axios } from '@/utils/axios';

vi.mock('@/api/bangumi', () => ({
  apiBangumi: {
    getAll: vi.fn().mockResolvedValue([]),
    getCompletionStatus: vi.fn().mockResolvedValue({}),
  },
}));
vi.mock('@/api/auth', () => ({
  apiAuth: {
    login: vi.fn().mockResolvedValue({}),
    logout: vi.fn().mockResolvedValue({ msg_en: '', msg_zh: '' }),
    refresh: vi.fn(),
    update: vi.fn(),
  },
}));
vi.mock('@/router', () => ({ router: { replace: vi.fn() } }));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t: (key: string) => key,
    returnUserLangMsg: (res: { msg_en: string }) => res.msg_en,
    returnUserLangText: (texts: Record<string, string>) => texts.en,
  }),
}));

const getAll = vi.mocked(apiBangumi.getAll);

/** A store that read the list just now, so a plain getAll() reuses it. */
async function freshList() {
  const store = useBangumiStore();
  await store.getAll();
  await store.getAll();
  expect(getAll).toHaveBeenCalledTimes(1);
  return store;
}

describe('the cached lists when the session changes', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    getAll.mockClear();
    vi.useFakeTimers({ toFake: ['Date'] });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads the bangumi list again after a logout within its 10 s', async () => {
    const store = await freshList();

    await useAuth().logout();
    vi.advanceTimersByTime(5_000);
    await store.getAll();

    expect(apiAuth.logout).toHaveBeenCalledTimes(1);
    expect(getAll).toHaveBeenCalledTimes(2);
  });

  it('reads the bangumi list again after a 401 within its 10 s', async () => {
    const store = await freshList();
    const expired = {
      config: {},
      response: { status: 401, data: { msg_en: '', msg_zh: '' } },
    };

    await expect(
      axios.get('api/v1/bangumi/get/all', {
        adapter: () => Promise.reject(expired),
      })
    ).rejects.toMatchObject({ status: 401 });
    vi.advanceTimersByTime(5_000);
    await store.getAll();

    expect(useAuth().isLoggedIn.value).toBe(false);
    expect(getAll).toHaveBeenCalledTimes(2);
  });

  it('reads the bangumi list again after logging in again', async () => {
    const store = await freshList();
    const auth = useAuth();
    auth.user.username = 'admin';
    auth.user.password = 'adminadmin';

    auth.login();
    await vi.waitFor(() => expect(auth.isLoggedIn.value).toBe(true));
    await store.getAll();

    expect(getAll).toHaveBeenCalledTimes(2);
  });
});
