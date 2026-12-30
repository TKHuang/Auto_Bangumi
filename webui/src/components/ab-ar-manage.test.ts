// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import AbArManage from './ab-ar-manage.vue';
import { apiBangumi } from '@/api/bangumi';
import { apiRSS } from '@/api/rss';
import { useMessage } from '@/hooks/useMessage';
import { axios } from '@/utils/axios';
import { ruleTemplate } from '#/bangumi';

vi.mock('@/utils/axios', () => ({ axios: { get: vi.fn() } }));
vi.mock('@/api/rss', () => ({
  apiRSS: { getPendingTorrentPreview: vi.fn(), removePending: vi.fn() },
}));
vi.mock('@/api/bangumi', () => ({ apiBangumi: { activatePending: vi.fn() } }));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({ t: (key: string) => key }),
}));

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

function buttonStub() {
  return defineComponent({
    emits: ['click'],
    setup(_, { slots, emit }) {
      return () =>
        h('button', { onClick: () => emit('click') }, slots.default?.());
    },
  });
}

function torrent(name: string, filter: boolean) {
  return {
    name,
    url: `https://t.test/${name}`,
    homepage: '',
    filter,
    hash: `h-${name}`,
  };
}

function leaf(wrapper: ReturnType<typeof mount>, name: string) {
  const node = wrapper
    .findAll('div')
    .find((div) => div.element.children.length === 0 && div.text() === name);
  if (!node) throw new Error(`no element with text ${name}`);
  return node;
}

function mountManage() {
  return mount(AbArManage, {
    props: { rssId: 3, rssName: 'Feed', show: false },
    global: {
      stubs: {
        'ab-popup': PopupStub,
        'ab-button': buttonStub(),
        'n-button': buttonStub(),
        NCheckbox: true,
        NDynamicTags: true,
        'n-tag': true,
        'n-empty': true,
      },
      mocks: {
        $t: (key: string, args?: { count: number }) =>
          args ? `${key}:${args.count}` : key,
      },
    },
  });
}

function pendingList(...ids: number[]) {
  return {
    data: {
      bangumi: ids.map((id) => ({
        ...ruleTemplate,
        id,
        official_title: `Pending ${id}`,
        filter: '',
        rss_link: '',
        global_filter_matches: [],
      })),
      pending_count: ids.length,
      active_count: 0,
    },
  };
}

function button(wrapper: ReturnType<typeof mount>, text: string) {
  const found = wrapper.findAll('button').find((b) => b.text() === text);
  if (!found) throw new Error(`no button ${text}`);
  return found;
}

describe('ab-ar-manage torrent preview', () => {
  it('moves a clicked torrent between keep and exclude and activates with those hashes', async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        bangumi: [
          {
            ...ruleTemplate,
            id: 11,
            official_title: 'Pending One',
            filter: '720',
            rss_link: '',
            global_filter_matches: [],
          },
        ],
        pending_count: 1,
        active_count: 0,
      },
    });
    vi.mocked(apiRSS.getPendingTorrentPreview).mockResolvedValue([
      torrent('p1', false),
      torrent('p2', false),
    ]);
    vi.mocked(apiBangumi.activatePending).mockResolvedValue({
      msg_en: '',
      msg_zh: '',
    });

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();

    await wrapper.find('span.truncate').trigger('click');
    await flushPromises();
    expect(vi.mocked(apiRSS.getPendingTorrentPreview).mock.calls).toEqual([
      [3, 11, '720'],
    ]);
    expect(wrapper.text()).toContain('rss.torrent_preview');
    expect(wrapper.text()).toContain('rss.keep (2)');
    expect(wrapper.text()).toContain('rss.exclude (0)');
    await leaf(wrapper, 'p2').trigger('click');
    expect(wrapper.text()).toContain('rss.keep (1)');
    expect(wrapper.text()).toContain('rss.exclude (1)');

    await wrapper
      .findAll('button')
      .find((b) => b.text() === 'rss.select_all')!
      .trigger('click');
    await wrapper.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(vi.mocked(apiBangumi.activatePending).mock.calls).toEqual([
      [11, '720', ['h-p1'], ['h-p2']],
    ]);
    wrapper.unmount();
  });
});

describe('ab-ar-manage activation', () => {
  it('tells apart what is downloading, waits and could not be read', async () => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get).mockResolvedValue(pendingList(11, 12, 13));
    vi.mocked(apiRSS.getPendingTorrentPreview).mockResolvedValue([]);
    const said = { msg_en: '', msg_zh: '' };
    vi.mocked(apiBangumi.activatePending)
      .mockResolvedValueOnce(said)
      .mockResolvedValueOnce({ ...said, data: { waiting: 2 } })
      .mockResolvedValueOnce({ ...said, data: { waiting: 1, unread: 1 } });
    const message = vi.mocked(useMessage());
    message.success.mockClear();

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();
    await button(wrapper, 'rss.select_all').trigger('click');
    await wrapper.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(message.success.mock.calls).toEqual([
      ['rss.activated_success_count'],
    ]);
    expect(message.warning.mock.calls).toEqual([
      ['rss.activated_waiting_count'],
      ['rss.activated_unread_count'],
    ]);
    expect(wrapper.emitted('activated')).toEqual([[3]]);
    wrapper.unmount();
  });
});

describe('ab-ar-manage remove pending', () => {
  it('removes the selected bangumi after confirming, shows what the server still holds and tells the parent', async () => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get)
      .mockResolvedValueOnce(pendingList(11, 12))
      .mockResolvedValueOnce(pendingList(12));
    vi.mocked(apiRSS.removePending).mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { removed: 1 },
    });

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();

    const remove = button(wrapper, 'rss.remove_pending');
    expect(remove.attributes('disabled')).toBeDefined();

    await button(wrapper, 'rss.select_all').trigger('click');
    await button(wrapper, 'rss.remove_pending').trigger('click');
    expect(apiRSS.removePending).not.toHaveBeenCalled();

    await button(wrapper, 'homepage.rule.yes_btn').trigger('click');
    await flushPromises();

    expect(vi.mocked(apiRSS.removePending).mock.calls).toEqual([[3, [11, 12]]]);
    expect(vi.mocked(axios.get)).toHaveBeenCalledTimes(2);
    expect(wrapper.emitted('removed')).toEqual([[1]]);
    expect(wrapper.text()).toContain('Pending 12');
    expect(wrapper.text()).not.toContain('Pending 11');
    expect(wrapper.emitted('update:show')).toBeUndefined();
    wrapper.unmount();
  });

  it('closes the dialog when nothing is left to review', async () => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get)
      .mockResolvedValueOnce(pendingList(11))
      .mockResolvedValueOnce(pendingList());
    vi.mocked(apiRSS.removePending).mockReset();
    vi.mocked(apiRSS.removePending).mockResolvedValue({
      msg_en: '',
      msg_zh: '',
      data: { removed: 1 },
    });

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();

    await button(wrapper, 'rss.select_all').trigger('click');
    await button(wrapper, 'rss.remove_pending').trigger('click');
    await button(wrapper, 'homepage.rule.yes_btn').trigger('click');
    await flushPromises();

    expect(vi.mocked(apiRSS.removePending).mock.calls).toEqual([[3, [11]]]);
    expect(wrapper.emitted('removed')).toEqual([[1]]);
    expect(wrapper.emitted('update:show')).toEqual([[false]]);
    wrapper.unmount();
  });

  it('locks the selection while a remove runs', async () => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get)
      .mockResolvedValueOnce(pendingList(11, 12))
      .mockResolvedValueOnce(pendingList(12));
    let finish!: (value: {
      msg_en: string;
      msg_zh: string;
      data: { removed: number };
    }) => void;
    vi.mocked(apiRSS.removePending).mockReset();
    vi.mocked(apiRSS.removePending).mockReturnValue(
      new Promise((resolve) => (finish = resolve))
    );

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();
    await button(wrapper, 'rss.select_all').trigger('click');
    await button(wrapper, 'rss.remove_pending').trigger('click');
    await button(wrapper, 'homepage.rule.yes_btn').trigger('click');
    await flushPromises();

    const checkboxes = wrapper.findAll('[role="checkbox"]');
    expect(checkboxes.length).toBeGreaterThan(1);
    for (const checkbox of checkboxes)
      expect(checkbox.classes()).toContain('n-checkbox--disabled');

    finish({ msg_en: '', msg_zh: '', data: { removed: 1 } });
    await flushPromises();
    for (const checkbox of wrapper.findAll('[role="checkbox"]')) {
      expect(checkbox.classes()).not.toContain('n-checkbox--disabled');
    }
    wrapper.unmount();
  });

  it('does not show the remove confirm again after the dialog is reopened', async () => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get).mockResolvedValue(pendingList(11));

    const wrapper = mountManage();
    await wrapper.setProps({ show: true });
    await flushPromises();
    await button(wrapper, 'rss.select_all').trigger('click');
    await button(wrapper, 'rss.remove_pending').trigger('click');
    expect(
      wrapper
        .findAll('button')
        .some((b) => b.text() === 'homepage.rule.yes_btn')
    ).toBe(true);

    await wrapper.setProps({ show: false });
    await wrapper.setProps({ show: true });
    await flushPromises();

    expect(
      wrapper
        .findAll('button')
        .some((b) => b.text() === 'homepage.rule.yes_btn')
    ).toBe(false);
    wrapper.unmount();
  });
});
