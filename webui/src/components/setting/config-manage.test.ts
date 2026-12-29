// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ConfigManage from './config-manage.vue';
import { apiConfig } from '@/api/config';
import { useConfigStore } from '@/store/config';
import { useMyI18n } from '@/hooks/useMyI18n';
import { initConfig } from '#/config';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/config', () => ({
  apiConfig: { getConfig: vi.fn(), updateConfig: vi.fn() },
}));
vi.mock('@/api/program', () => ({
  apiProgram: {
    restart: vi.fn(() => Promise.resolve({ msg_en: '', msg_zh: '' })),
  },
}));
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

function mountManage() {
  return mount(ConfigManage, {
    global: {
      plugins: [useMyI18n().i18n],
      stubs: {
        AbFoldPanel: { template: '<div><slot /></div>' },
        AbSetting: true,
      },
    },
  });
}

function summaryKeys(wrapper: ReturnType<typeof mountManage>) {
  return wrapper
    .findAll('[data-summary]')
    .map((line) => line.attributes('data-summary'));
}

beforeEach(() => {
  setActivePinia(createPinia());
  const store = useConfigStore();
  store.config = structuredClone({
    ...initConfig,
    downloader: { ...initConfig.downloader, type: 'pikpak' },
  });
  vi.clearAllMocks();
});

describe('version update settings', () => {
  it('shows the settings PikPak follows and where it keeps a replaced file', () => {
    const wrapper = mountManage();
    const text = wrapper.get('[data-testid="version-policy"]').text();

    expect(text).toContain('自动采用新版（v2、v3…）');
    expect(wrapper.find('[data-testid="vp-silent"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="vp-replaced"]').exists()).toBe(false);
    expect(text).toContain('有异常被拦下时通知我');
    expect(summaryKeys(wrapper)).toEqual([
      'release',
      'silent',
      'replaced',
      'guard',
      'notify',
    ]);
    const summary = wrapper.get('[data-testid="vp-summary"]').text();
    expect(summary).toContain('不自动换，放进版本中心等你决定');
    expect(summary).toContain('.versions/ 保留');
    expect(summary).not.toContain('回收站');
    expect(wrapper.find('[data-testid="vp-qb-warning"]').exists()).toBe(false);
  });

  it('never says PikPak deletes, even after delete was picked for qBittorrent', () => {
    const store = useConfigStore();
    store.config.bangumi_manage.replaced_file_action = 'delete';
    const summary = mountManage().get('[data-testid="vp-summary"]').text();

    expect(summary).toContain('.versions/ 保留');
    expect(summary).not.toContain('永久删除');
  });

  it('greys out silent reposts while new releases are off', async () => {
    const store = useConfigStore();
    store.config.downloader.type = 'qbittorrent';
    const wrapper = mountManage();

    await wrapper
      .get('[data-testid="vp-release"] [role="switch"]')
      .trigger('click');
    expect(store.config.bangumi_manage.auto_upgrade_release).toBe(false);
    const silent = wrapper.get('[data-testid="vp-silent"]');
    expect(silent.attributes('disabled')).toBeDefined();
    expect(silent.text()).toContain('需要先开启「自动采用新版」');
    expect(summaryKeys(wrapper)).not.toContain('silent');

    await silent.get('[role="switch"]').trigger('click');
    expect(store.config.bangumi_manage.auto_upgrade_silent_repost).toBe(true);
  });

  it('says qBittorrent replaces nothing on its own while the setting is the trash', async () => {
    const store = useConfigStore();
    store.config.downloader.type = 'qbittorrent';
    const wrapper = mountManage();
    await flushPromises();

    expect(wrapper.get('[data-testid="vp-qb-warning"]').text()).toContain(
      '要让换版完成，请选「直接永久删除」'
    );
    const summary = wrapper.get('[data-testid="vp-summary"]').text();
    expect(summary).toContain('换版会在移除旧文件前停下，什么都不删');
    expect(summary).not.toContain('PikPak 回收站');
    expect(summary).toContain('不会自动换上');
    expect(summary).not.toContain('自动换上新版');
    expect(summaryKeys(wrapper)).not.toContain('silent');

    store.config.bangumi_manage.replaced_file_action = 'delete';
    await flushPromises();
    const deleting = wrapper.get('[data-testid="vp-summary"]').text();
    expect(deleting).toContain('直接永久删除');
    expect(deleting).toContain('自动换上新版');
    expect(summaryKeys(wrapper)).toContain('silent');
  });

  it('saves all four fields in bangumi_manage', async () => {
    vi.mocked(apiConfig.updateConfig).mockResolvedValue({
      msg_en: '',
      msg_zh: '',
    });
    const store = useConfigStore();
    store.config.downloader.type = 'qbittorrent';
    const wrapper = mountManage();

    await wrapper
      .get('[data-testid="vp-replaced"] input[value="delete"]')
      .setValue(true);
    await wrapper
      .get('[data-testid="vp-notify"] [role="switch"]')
      .trigger('click');
    await store.setConfig();

    const sent = vi.mocked(apiConfig.updateConfig).mock.calls[0][0];
    expect(sent.bangumi_manage).toMatchObject({
      auto_upgrade_release: true,
      auto_upgrade_silent_repost: true,
      replaced_file_action: 'delete',
      notify_version_conflict: false,
    });
    expect(wrapper.get('[data-testid="vp-summary"]').text()).toContain(
      '有东西被拦下时不发通知'
    );
  });
});
