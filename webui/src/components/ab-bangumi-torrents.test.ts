// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AbBangumiTorrents from './ab-bangumi-torrents.vue';
import { apiBangumi } from '@/api/bangumi';
import { useMessage } from '@/hooks/useMessage';

vi.mock('@/api/bangumi', () => ({
  apiBangumi: { getTorrentStatus: vi.fn(), downloadTorrent: vi.fn() },
}));
const getAll = vi.fn();
vi.mock('@/store/bangumi', () => ({
  useBangumiStore: () => ({ getAll }),
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key} ${JSON.stringify(params)}` : key,
    returnUserLangText: (texts: Record<string, string>) => texts.en,
  }),
}));

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

const rows = [
  { id: 1, name: 'Ep 01', status: 'error', progress: 0, downloaded: true },
  { id: 2, name: 'Ep 02', status: 'missing', progress: 0, downloaded: true },
  { id: 3, name: 'Ep 03', status: 'error', progress: 0, downloaded: true },
];

async function opened() {
  const wrapper = mount(AbBangumiTorrents, {
    props: { show: false, bangumiId: 7 },
    attachTo: document.body,
    global: {
      mocks: { $t: (key: string) => key },
      stubs: { 'ab-popup': PopupStub },
    },
  });
  await wrapper.setProps({ show: true });
  await flushPromises();
  return wrapper;
}

function rowOf(wrapper: Awaited<ReturnType<typeof opened>>, name: string) {
  const row = wrapper.findAll('tr').find((tr) => tr.text().includes(name));
  if (!row) throw new Error(`no row ${name}`);
  return row;
}

describe('ab-bangumi-torrents', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows a queued row as queued and never as downloaded', async () => {
    vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue([
      {
        id: 4,
        name: 'Ep 04',
        status: 'queued',
        progress: 0,
        downloaded: false,
      },
    ] as never);
    const wrapper = await opened();

    const row = rowOf(wrapper, 'Ep 04');
    expect(row.text()).toContain('queued');
    expect(row.text()).not.toContain('bangumi.downloaded');
    const button = row.find('button');
    expect(button.text()).toBe('bangumi.queued');
    expect(button.attributes('disabled')).toBeDefined();
    wrapper.unmount();
  });

  it('shows a send PikPak refused as refused, with its reason, and offers Download again', async () => {
    vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue([
      {
        id: 5,
        name: 'Ep 05',
        status: 'refused',
        refusal: 'submit refused (rejected): no',
        progress: 0,
        downloaded: false,
      },
    ] as never);
    const wrapper = await opened();

    const row = rowOf(wrapper, 'Ep 05');
    expect(row.text()).toContain('refused');
    expect(row.text()).not.toContain('bangumi.queued');
    expect(row.text()).not.toContain('bangumi.downloaded');
    expect(row.text()).not.toContain('%');
    expect(row.find('[title="submit refused (rejected): no"]').exists()).toBe(
      true
    );
    const button = row.find('button');
    expect(button.text()).toBe('bangumi.download');
    expect(button.attributes('disabled')).toBeUndefined();
    wrapper.unmount();
  });

  it('says what the server said for one download', async () => {
    vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue([
      rows[0],
    ] as never);
    vi.mocked(apiBangumi.downloadTorrent).mockResolvedValue({
      msg_en: 'Queued Ep 01; sending it to PikPak now.',
      msg_zh: '',
    } as never);
    const wrapper = await opened();

    await rowOf(wrapper, 'Ep 01').find('button').trigger('click');
    await flushPromises();

    expect(useMessage().success).toHaveBeenCalledWith(
      'Queued Ep 01; sending it to PikPak now.'
    );
    wrapper.unmount();
  });

  it('counts accepted and failed requests of a batch and names a failure', async () => {
    vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue(rows as never);
    vi.mocked(apiBangumi.downloadTorrent).mockImplementation((async (
      id: number
    ) => {
      if (id === 2) {
        throw {
          status: 400,
          msg_en:
            'Show is disabled. Enable it before re-downloading its torrents.',
          msg_zh: '',
        };
      }
      return { msg_en: 'Queued', msg_zh: '' };
    }) as never);
    const wrapper = await opened();

    await wrapper.find('thead .n-checkbox').trigger('click');
    await flushPromises();
    const batch = wrapper
      .findAll('button')
      .find((b) => b.text().includes('Batch Download'));
    await batch!.trigger('click');
    await flushPromises();

    expect(apiBangumi.downloadTorrent).toHaveBeenCalledTimes(3);
    expect(useMessage().success).not.toHaveBeenCalled();
    expect(useMessage().warning).toHaveBeenCalledWith(
      expect.stringContaining(
        'bangumi.batch_download_failed {"accepted":2,"failed":1,"total":3'
      )
    );
    expect(useMessage().warning).toHaveBeenCalledWith(
      expect.stringContaining('Show is disabled')
    );
    wrapper.unmount();
  });

  it('says every request of a batch was accepted when none failed', async () => {
    vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue(rows as never);
    vi.mocked(apiBangumi.downloadTorrent).mockResolvedValue({
      msg_en: 'Queued',
      msg_zh: '',
    } as never);
    const wrapper = await opened();

    await wrapper.find('thead .n-checkbox').trigger('click');
    await flushPromises();
    const batch = wrapper
      .findAll('button')
      .find((b) => b.text().includes('Batch Download'));
    await batch!.trigger('click');
    await flushPromises();

    expect(useMessage().success).toHaveBeenCalledWith(
      'bangumi.batch_download_done {"accepted":3,"total":3}'
    );
    expect(useMessage().success).not.toHaveBeenCalledWith(
      expect.stringContaining('Downloaded')
    );
    wrapper.unmount();
  });

  describe('the card behind the window', () => {
    async function batch(wrapper: Awaited<ReturnType<typeof opened>>) {
      await wrapper.find('thead .n-checkbox').trigger('click');
      await flushPromises();
      await wrapper
        .findAll('button')
        .find((b) => b.text().includes('Batch Download'))!
        .trigger('click');
      await flushPromises();
    }

    it('counts the episode out at once after one download', async () => {
      vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue([
        rows[0],
      ] as never);
      vi.mocked(apiBangumi.downloadTorrent).mockResolvedValue({
        msg_en: 'Queued',
        msg_zh: '',
      } as never);
      const wrapper = await opened();

      await rowOf(wrapper, 'Ep 01').find('button').trigger('click');
      await flushPromises();

      expect(getAll).toHaveBeenCalledTimes(1);
      expect(getAll).toHaveBeenCalledWith({ force: true });
      wrapper.unmount();
    });

    it('reads the cards once after a batch with any accepted', async () => {
      vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue(rows as never);
      vi.mocked(apiBangumi.downloadTorrent).mockImplementation((async (
        id: number
      ) => {
        if (id === 2) throw { status: 400, msg_en: 'no', msg_zh: '' };
        return { msg_en: 'Queued', msg_zh: '' };
      }) as never);
      const wrapper = await opened();

      await batch(wrapper);

      expect(getAll).toHaveBeenCalledTimes(1);
      expect(getAll).toHaveBeenCalledWith({ force: true });
      wrapper.unmount();
    });

    it('reads nothing when every request failed', async () => {
      vi.mocked(apiBangumi.getTorrentStatus).mockResolvedValue(rows as never);
      vi.mocked(apiBangumi.downloadTorrent).mockRejectedValue({
        status: 400,
        msg_en: 'no',
        msg_zh: '',
      });
      const wrapper = await opened();

      await batch(wrapper);
      await rowOf(wrapper, 'Ep 01').find('button').trigger('click');
      await flushPromises();

      expect(getAll).not.toHaveBeenCalled();
      wrapper.unmount();
    });
  });
});
