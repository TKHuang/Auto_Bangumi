import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useBangumiStore } from '@/store/bangumi';
import { apiBangumi } from '@/api/bangumi';
import { useMessage } from '@/hooks/useMessage';
import { ruleTemplate } from '#/bangumi';

vi.mock('@/api/bangumi', () => ({
  apiBangumi: {
    updateRule: vi.fn(),
    getAll: vi.fn().mockResolvedValue([]),
    getCompletionStatus: vi.fn().mockResolvedValue({}),
  },
}));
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

describe('bangumi store updateRule', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(useMessage().error).mockClear();
  });

  it('asks the user to reload when the rule was changed elsewhere', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      error_type: 'version_conflict',
      msg_en: 'changed elsewhere',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, { ...ruleTemplate, id: 1, version: 3 });

    expect(useMessage().error).toHaveBeenCalledWith('notify.version_conflict');
    expect(store.editRule.show).toBe(true);
  });

  it('still reports a busy rename as a busy rename', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      msg_en: 'Rename is already in progress.',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.updateRule(1, { ...ruleTemplate, id: 1 });

    expect(useMessage().error).toHaveBeenCalledWith('notify.rename_busy');
  });
});
