import { describe, expect, it, vi } from 'vitest';
import { axios } from '@/utils/axios';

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
      axios.patch('api/v1/bangumi/update/1', {}, {
        adapter: () => Promise.reject(conflict),
      })
    ).rejects.toEqual({
      status: 409,
      msg_en: 'changed elsewhere',
      msg_zh: '',
      error_type: 'version_conflict',
    });
  });
});
