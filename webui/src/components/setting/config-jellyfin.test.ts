// @vitest-environment jsdom
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ConfigJellyfin from './config-jellyfin.vue';
import { apiJellyfin } from '@/api/jellyfin';
import { useMyI18n } from '@/hooks/useMyI18n';
import type { JellyfinLibrary, JellyfinSettings } from '#/jellyfin';

localStorage.setItem('lang', 'en');
await useMyI18n().ready;

vi.mock('@/api/jellyfin', () => ({
  apiJellyfin: {
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
    test: vi.fn(),
    scan: vi.fn(),
    history: vi.fn(),
    undo: vi.fn(),
  },
}));
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const api = vi.mocked(apiJellyfin);

const settings: JellyfinSettings = {
  url: 'http://jellyfin:8096',
  has_key: true,
  library_id: 'lib-1',
  enabled: true,
  after_download: true,
  periodic: false,
  interval_hours: 24,
  traditional: false,
};

const entry = {
  id: 7,
  series: 'Frieren',
  episode: 'S01E02',
  before: 'Episode 2',
  after: 'It Did Not Have to Be Magic',
  created_at: '2026-01-02T03:04:05Z',
  undone: false,
};

async function mountPanel(saved: Partial<JellyfinSettings> = {}) {
  api.getSettings.mockResolvedValue({ ...settings, ...saved });
  const wrapper = mount(ConfigJellyfin, {
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbFoldPanel: { template: '<div><slot /></div>' } },
    },
  });
  await flushPromises();
  return wrapper;
}

const el = (wrapper: VueWrapper, id: string) =>
  wrapper.get(`[data-testid="jf-${id}"]`);
const disabled = (wrapper: VueWrapper, id: string) =>
  el(wrapper, id).attributes('disabled') !== undefined;

beforeEach(() => {
  vi.resetAllMocks();
  api.history.mockResolvedValue([]);
});

describe('Jellyfin settings', () => {
  it('sends a blank key to keep the saved one', async () => {
    const wrapper = await mountPanel();
    api.updateSettings.mockResolvedValue({ ...settings, traditional: true });

    await el(wrapper, 'traditional').get('[role="switch"]').trigger('click');
    await el(wrapper, 'save').trigger('click');
    await flushPromises();

    const { has_key: _, ...values } = settings;
    expect(api.updateSettings).toHaveBeenCalledWith({
      ...values,
      traditional: true,
      api_key: '',
    });
  });

  it('asks for the key again once the URL is another server', async () => {
    const wrapper = await mountPanel();

    await el(wrapper, 'url').setValue('http://other:8096');
    expect(wrapper.find('[data-testid="jf-key-required"]').exists()).toBe(true);
    expect(disabled(wrapper, 'save')).toBe(true);
    expect(disabled(wrapper, 'test')).toBe(true);
    // The saved library belongs to the saved server.
    expect((el(wrapper, 'library').element as HTMLSelectElement).value).toBe(
      ''
    );

    await el(wrapper, 'key').setValue('new-key');
    expect(disabled(wrapper, 'save')).toBe(true);
    expect(disabled(wrapper, 'test')).toBe(false);

    await el(wrapper, 'key').setValue('');
    await el(wrapper, 'url').setValue('http://jellyfin:8096/');
    expect(disabled(wrapper, 'save')).toBe(false);
    expect((el(wrapper, 'library').element as HTMLSelectElement).value).toBe(
      'lib-1'
    );
  });

  it('accepts only whole hours from 1 to 168', async () => {
    const wrapper = await mountPanel();

    for (const value of ['', '0', '1.5', '169']) {
      await el(wrapper, 'interval').setValue(value);
      expect(disabled(wrapper, 'save')).toBe(true);
    }
    for (const value of ['1', '168']) {
      await el(wrapper, 'interval').setValue(value);
      expect(disabled(wrapper, 'save')).toBe(false);
    }
  });

  it('lists the libraries of a tested connection', async () => {
    const wrapper = await mountPanel({
      has_key: false,
      library_id: '',
      enabled: false,
    });
    api.test.mockResolvedValue([{ id: 'lib-2', name: 'Anime' }]);

    expect(disabled(wrapper, 'test')).toBe(true);
    await el(wrapper, 'key').setValue(' secret ');
    await el(wrapper, 'test').trigger('click');
    await flushPromises();

    expect(api.test).toHaveBeenCalledWith('http://jellyfin:8096', 'secret');
    await el(wrapper, 'library').setValue('lib-2');
    expect(el(wrapper, 'library').text()).toContain('Anime');
  });

  it('drops the libraries of a URL edited while it was tested', async () => {
    const wrapper = await mountPanel();
    const answer = Promise.withResolvers<JellyfinLibrary[]>();
    api.test.mockReturnValue(answer.promise);

    await el(wrapper, 'test').trigger('click');
    await el(wrapper, 'url').setValue('http://other:8096');
    answer.resolve([{ id: 'lib-2', name: 'Anime' }]);
    await flushPromises();

    expect(el(wrapper, 'library').text()).not.toContain('Anime');
  });

  it.each([
    ['a wrapped detail', { status: 502, detail: { detail: 'no route' } }],
    ['a 422 body', { detail: [{ msg: 'no route' }] }],
  ])('shows %s', async (_, error) => {
    const wrapper = await mountPanel();
    api.test.mockRejectedValue(error);

    await el(wrapper, 'test').trigger('click');
    await flushPromises();

    expect(el(wrapper, 'settings-error').text()).toBe('no route');
  });

  it('offers no Save until the settings have been read', async () => {
    api.getSettings.mockRejectedValueOnce({
      status: 500,
      detail: { detail: 'database locked' },
    });
    const wrapper = mount(ConfigJellyfin, {
      global: {
        plugins: [useMyI18n().i18n],
        stubs: { AbFoldPanel: { template: '<div><slot /></div>' } },
      },
    });
    await flushPromises();

    expect(wrapper.text()).toContain('database locked');
    expect(wrapper.find('[data-testid="jf-save"]').exists()).toBe(false);
    expect(disabled(wrapper, 'scan')).toBe(true);

    api.getSettings.mockResolvedValue(settings);
    await el(wrapper, 'reload').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="jf-save"]').exists()).toBe(true);
  });
});

describe('Jellyfin scan and history', () => {
  it('scans only once enabled has been saved', async () => {
    const wrapper = await mountPanel({ enabled: false });
    api.updateSettings.mockResolvedValue({ ...settings, enabled: true });

    await el(wrapper, 'enabled').get('[role="switch"]').trigger('click');
    expect(disabled(wrapper, 'scan')).toBe(true);

    await el(wrapper, 'save').trigger('click');
    await flushPromises();
    expect(disabled(wrapper, 'scan')).toBe(false);
  });

  it('shows the counts and reads the history again', async () => {
    const wrapper = await mountPanel();
    api.scan.mockResolvedValue({
      scanned: 12,
      repaired: 1,
      pending: 2,
      failed: 3,
    });
    api.history.mockResolvedValue([entry]);

    await el(wrapper, 'scan').trigger('click');
    await flushPromises();

    expect(el(wrapper, 'scan-result').text()).toBe(
      'Scanned 12 · repaired 1 · pending 2 · failed 3'
    );
    expect(wrapper.get('[data-history="7"]').text()).toContain(entry.after);
  });

  it('shows why a scan failed, with whatever it repaired first', async () => {
    const wrapper = await mountPanel();
    api.scan.mockRejectedValue({
      status: 409,
      detail: { detail: 'A scan is already running' },
    });
    api.history.mockResolvedValue([entry]);

    await el(wrapper, 'scan').trigger('click');
    await flushPromises();

    expect(el(wrapper, 'scan-error').text()).toBe('A scan is already running');
    expect(wrapper.find('[data-history="7"]').exists()).toBe(true);
  });

  it('undoes a repair and offers no second undo', async () => {
    api.history.mockResolvedValueOnce([entry]);
    api.history.mockResolvedValue([{ ...entry, undone: true }]);
    api.undo.mockResolvedValue({ ok: true });
    const wrapper = await mountPanel();

    await wrapper.get('[data-history="7"] button').trigger('click');
    await flushPromises();

    expect(api.undo).toHaveBeenCalledWith(7);
    const row = wrapper.get('[data-history="7"]');
    expect(row.text()).toContain('Undone');
    expect(row.find('button').exists()).toBe(false);
  });

  it('keeps the entry and says why when an undo fails', async () => {
    api.history.mockResolvedValue([entry]);
    api.undo.mockRejectedValue({
      status: 409,
      detail: { detail: 'The title was edited since' },
    });
    const wrapper = await mountPanel();

    await wrapper.get('[data-history="7"] button').trigger('click');
    await flushPromises();

    expect(el(wrapper, 'history-error').text()).toBe(
      'The title was edited since'
    );
    const button = wrapper.get('[data-history="7"] button');
    expect(button.attributes('disabled')).toBeUndefined();
  });
});
