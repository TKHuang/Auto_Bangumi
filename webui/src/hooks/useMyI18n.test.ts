// @vitest-environment jsdom
import { nextTick } from 'vue';
import { describe, expect, it } from 'vitest';
import { useMyI18n } from './useMyI18n';

localStorage.setItem('lang', 'en');

async function settle() {
  for (let index = 0; index < 5; index += 1) {
    await nextTick();
    await new Promise((resolve) => setTimeout(resolve));
  }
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
    await settle();

    expect(i18n.global.locale.value).toBe('zh-CN');
    expect([...i18n.global.availableLocales].sort()).toEqual(['en', 'zh-CN']);
    expect(t('sidebar.homepage')).toBe('主页');
    expect(t('versions.batch.count.keep_current', { n: 2 })).toBe(
      '2 筆保留左側'
    );

    changeLocale();
    await settle();
    expect(t('sidebar.homepage')).toBe('HomePage');
  });
});
