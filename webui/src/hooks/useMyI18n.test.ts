// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { useMyI18n } from './useMyI18n';

localStorage.setItem('lang', 'en');

// The other language is a dynamic import: under load it takes longer than
// any fixed number of ticks, so wait for the switch itself.
function switchedTo(
  i18n: { global: { locale: { value: string } } },
  to: string
) {
  return vi.waitFor(() => expect(i18n.global.locale.value).toBe(to), {
    timeout: 5000,
  });
}

describe('useMyI18n', () => {
  it('loads only the starting language, then the other on a switch', async () => {
    const { i18n, ready, t, changeLocale, lang } = useMyI18n();
    await ready;
    expect(i18n.global.availableLocales).toEqual(['en']);
    expect(t('sidebar.homepage')).toBe('HomePage');
    expect(t('versions.batch.count.keep_current', { n: 2 })).toBe(
      '2 keep Left'
    );

    changeLocale();
    expect(lang.value).toBe('zh-CN');
    await switchedTo(i18n, 'zh-CN');

    expect([...i18n.global.availableLocales].sort()).toEqual(['en', 'zh-CN']);
    expect(t('sidebar.homepage')).toBe('主页');
    expect(t('versions.batch.count.keep_current', { n: 2 })).toBe(
      '2 筆保留左側'
    );

    changeLocale();
    await switchedTo(i18n, 'en');
    expect(t('sidebar.homepage')).toBe('HomePage');
  });
});
