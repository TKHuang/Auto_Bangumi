import { createPinia, setActivePinia } from 'pinia';
import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AxiosRequestConfig } from 'axios';
import { axios } from '@/utils/axios';
import { useMessage } from '@/hooks/useMessage';
import { useRSSStore } from '@/store/rss';

vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    returnUserLangText: (texts: Record<string, string>) => texts.en,
    returnUserLangMsg: (res: { msg_en: string }) => res.msg_en,
  }),
}));
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ isLoggedIn: { value: true } }),
}));

function serverDown(config: AxiosRequestConfig) {
  // eslint-disable-next-line prefer-promise-reject-errors
  return Promise.reject({
    config,
    response: { status: 503, data: { msg_en: '', msg_zh: '' } },
  });
}

describe('rss store batch delete while the server is down', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    axios.defaults.adapter = serverDown;
    vi.mocked(useMessage().error).mockClear();
  });

  it('shows the delete error once and rereads the list silently', async () => {
    const store = useRSSStore();
    store.selectedRSS = [1, 2];
    await store.deleteSelected(true, {});
    await flushPromises();
    expect(useMessage().error).toHaveBeenCalledTimes(1);
  });

  it('shows one error when the reread lists feeds but their pending counts fail', async () => {
    axios.defaults.adapter = (config: AxiosRequestConfig) => {
      if (config.method === 'get' && config.url === 'api/v1/rss') {
        return Promise.resolve({
          config,
          status: 200,
          statusText: 'OK',
          headers: {},
          data: [{ id: 1 }, { id: 2 }],
        } as any);
      }
      return serverDown(config);
    };
    const store = useRSSStore();
    store.selectedRSS = [1, 2];
    await store.deleteSelected(true, {});
    await flushPromises();
    await flushPromises();
    expect(store.rss.map(({ id }) => id)).toEqual([2, 1]);
    expect(useMessage().error).toHaveBeenCalledTimes(1);
  });
});

describe('rss store forgetDeleted', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('drops the deleted feed from the selection too', () => {
    const store = useRSSStore();
    store.rss = [{ id: 9 }, { id: 7 }] as any;
    store.selectedRSS = [9, 7];
    store.forgetDeleted(9);
    expect(store.selectedRSS).toEqual([7]);
  });
});
