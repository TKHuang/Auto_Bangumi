// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import AbRssTorrents from './ab-rss-torrents.vue';
import { apiRSS } from '@/api/rss';
import { useMessage } from '@/hooks/useMessage';

vi.mock('@/api/rss', () => ({ apiRSS: { getTorrent: vi.fn() } }));
vi.mock('@/api/bangumi', () => ({ apiBangumi: { downloadTorrent: vi.fn() } }));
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

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});
const TagStub = defineComponent({
  props: { type: String },
  setup(props, { slots }) {
    return () => h('span', { 'data-tag': props.type }, slots.default?.());
  },
});
const Plain = defineComponent({
  setup(_, { slots }) {
    return () => h('div', slots.default?.());
  },
});

describe('ab-rss-torrents', () => {
  it('warns and hides progress when the downloader is unreachable', async () => {
    vi.mocked(apiRSS.getTorrent).mockResolvedValue([
      {
        id: 1,
        name: 'Ep 01',
        status: 'downloader_unreachable',
        progress: 0,
        hash: 'h1',
        downloader_error: 'connection refused',
      },
    ] as never);
    const wrapper = mount(AbRssTorrents, {
      props: { show: false, rssId: 0 },
      global: {
        mocks: { $t: (key: string) => key },
        stubs: {
          'ab-popup': PopupStub,
          'n-tag': TagStub,
          'ab-button': Plain,
          'n-spin': Plain,
          'n-empty': Plain,
        },
      },
    });
    await wrapper.setProps({ show: true, rssId: 3 });
    await flushPromises();

    expect(useMessage().warning).toHaveBeenCalledWith(
      'Downloader unreachable: connection refused'
    );
    expect(wrapper.find('[data-tag]').attributes('data-tag')).toBe('warning');
    expect(wrapper.text()).not.toContain('0.0%');
  });
});
