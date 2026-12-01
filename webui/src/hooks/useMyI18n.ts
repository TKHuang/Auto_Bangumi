import { createI18n } from 'vue-i18n';
import { createSharedComposable, useLocalStorage } from '@vueuse/core';
import type { ApiSuccess } from '#/api';

// Each locale is its own chunk: only the one in use is downloaded. The i18n
// plugin precompiles these imports too, so no message compiler ships.
const loaders = {
  en: () => import('@/i18n/en.json'),
  'zh-CN': () => import('@/i18n/zh-CN.json'),
};

type Languages = keyof typeof loaders;

export const useMyI18n = createSharedComposable(() => {
  const lang = useLocalStorage<Languages>(
    'lang',
    navigator.language.startsWith('zh') ? 'zh-CN' : 'en'
  );

  if (!(lang.value in loaders)) {
    lang.value = lang.value.startsWith('zh') ? 'zh-CN' : 'en';
  }

  const i18n = createI18n({
    legacy: false,
    locale: lang.value,
    fallbackLocale: 'en',
    messages: {},
  });

  const loaded = new Map<Languages, Promise<void>>();

  function loadLocale(target: Languages) {
    let loading = loaded.get(target);
    if (!loading) {
      loading = loaders[target]().then(({ default: messages }) => {
        i18n.global.setLocaleMessage(target, messages);
      });
      // A failed download is tried again on the next switch.
      loading.catch(() => loaded.delete(target));
      loaded.set(target, loading);
    }
    return loading;
  }

  /** Settles once the messages of the starting language are in. */
  const ready = loadLocale(lang.value);

  // The language switches once its messages are in, so no raw keys show.
  // A download that fails keeps the language shown.
  watch(lang, async (val) => {
    try {
      await loadLocale(val);
    } catch {
      if (lang.value === val)
        lang.value = i18n.global.locale.value as Languages;
      return;
    }
    if (lang.value === val) i18n.global.locale.value = val;
  });

  function changeLocale() {
    if (lang.value === 'zh-CN') {
      lang.value = 'en';
    } else {
      lang.value = 'zh-CN';
    }
  }

  function returnUserLangText(texts: {
    [k in Languages]: string;
  }) {
    return texts[lang.value] ?? texts['en'];
  }

  function returnUserLangMsg(res: ApiSuccess) {
    const msg = returnUserLangText({
      en: res.msg_en,
      'zh-CN': res.msg_zh,
    });
    return msg;
  }

  return {
    lang,
    i18n,
    ready,
    t: i18n.global.t,
    locale: i18n.global.locale,
    changeLocale,
    returnUserLangText,
    returnUserLangMsg,
  };
});
