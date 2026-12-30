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

async function opened(row: Record<string, unknown>) {
  vi.mocked(apiRSS.getTorrent).mockResolvedValue([
    { id: 1, name: 'Ep 01', progress: 0, hash: 'h1', ...row },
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
  return wrapper;
}

describe('ab-rss-torrents', () => {
  it.each([
    ['queued', 0, 'info', null],
    ['refused', 0, 'error', null],
    ['missing', 0, 'error', null],
    ['error', 0, 'error', null],
    ['downloading', 0.5, 'info', '50.0%'],
    ['archived', 1, 'warning', '100.0%'],
    ['completed', 1, 'success', '100.0%'],
  ])('shows a %s torrent', async (status, progress, colour, percentage) => {
    const wrapper = await opened({ status, progress });

    const tag = wrapper.get('[data-tag]');
    expect(tag.text()).toBe(status);
    expect(tag.attributes('data-tag')).toBe(colour);
    expect(wrapper.text().match(/[\d.]+%/)?.[0] ?? null).toBe(percentage);
  });

  it('gives the reason PikPak refused a send', async () => {
    const refusal = 'submit refused (rejected): no';
    const wrapper = await opened({ status: 'refused', refusal });

    expect(wrapper.get('[data-tag]').attributes('title')).toBe(refusal);
  });

  it('warns and hides progress when the downloader is unreachable', async () => {
    const wrapper = await opened({
      status: 'downloader_unreachable',
      downloader_error: 'connection refused',
    });

    expect(useMessage().warning).toHaveBeenCalledWith(
      'Downloader unreachable: connection refused'
    );
    expect(wrapper.find('[data-tag]').attributes('data-tag')).toBe('warning');
    expect(wrapper.text()).not.toContain('0.0%');
  });
});
