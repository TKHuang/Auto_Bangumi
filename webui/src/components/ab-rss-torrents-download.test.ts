// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AxiosRequestConfig } from 'axios';
import AbRssTorrents from './ab-rss-torrents.vue';
import { axios } from '@/utils/axios';
import { useMessage } from '@/hooks/useMessage';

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
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ isLoggedIn: { value: true } }),
}));

const Plain = defineComponent({
  setup(_, { slots }) {
    return () => h('div', slots.default?.());
  },
});
const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});
const ButtonStub = defineComponent({
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () =>
      h('button', { onClick: () => emit('click') }, slots.default?.());
  },
});

/** The server: the feed's one torrent, and Download answering `status`. */
function server(status: number, msg_en: string) {
  axios.defaults.adapter = (config: AxiosRequestConfig) => {
    if (config.method === 'get') {
      return Promise.resolve({
        config,
        status: 200,
        statusText: 'OK',
        headers: {},
        data: [{ id: 1, name: 'Ep 01', status: 'missing', progress: 0 }],
      } as any);
    }
    // eslint-disable-next-line prefer-promise-reject-errors
    return Promise.reject({
      config,
      response: { status, data: { msg_en, msg_zh: '' } },
    });
  };
}

async function download() {
  const wrapper = mount(AbRssTorrents, {
    props: { show: false, rssId: 0 },
    global: {
      mocks: { $t: (key: string) => key },
      stubs: {
        'ab-popup': PopupStub,
        'ab-button': ButtonStub,
        'n-tag': Plain,
        'n-spin': Plain,
        'n-empty': Plain,
      },
    },
  });
  await wrapper.setProps({ show: true, rssId: 3 });
  await flushPromises();
  await wrapper.find('button').trigger('click');
  await flushPromises();
  return wrapper;
}

describe('ab-rss-torrents Download, through the request layer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each([
    [409, 'Ep 01 is downloading (attempt 9), so nothing was queued.'],
    [400, "Show's filter excludes Ep 01, so it would never be sent."],
    [502, 'The downloader did not confirm it removed the old Ep 01.'],
  ])('shows the server words of a %i once', async (status, words) => {
    server(status, words);

    const wrapper = await download();

    expect(useMessage().error).toHaveBeenCalledTimes(1);
    expect(useMessage().error).toHaveBeenCalledWith(words);
    expect(useMessage().success).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('says the request failed once when the server gave no words', async () => {
    server(409, '');

    const wrapper = await download();

    expect(useMessage().error).toHaveBeenCalledTimes(1);
    expect(useMessage().error).toHaveBeenCalledWith('notify.update_failed');
    wrapper.unmount();
  });
});
