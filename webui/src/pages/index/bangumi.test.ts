// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { KeepAlive, defineComponent, h, ref } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import BangumiPage from './bangumi.vue';
import { apiBangumi } from '@/api/bangumi';
import { useBangumiStore } from '@/store/bangumi';
import { useMyI18n } from '@/hooks/useMyI18n';

vi.mock('@/api/bangumi', () => ({
  apiBangumi: { getAll: vi.fn().mockResolvedValue([]) },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useBreakpointQuery', async () => {
  const { ref: shared } = await import('vue');
  return { useBreakpointQuery: () => ({ isMobile: shared(false) }) };
});
vi.mock('vue-router', async (original) => ({
  ...(await original<typeof import('vue-router')>()),
  onBeforeRouteLeave: vi.fn(),
}));

const Elsewhere = defineComponent({ render: () => h('div') });

function setVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  });
  document.dispatchEvent(new Event('visibilitychange'));
}

function mountPage() {
  const onPage = ref(true);
  const Host = defineComponent({
    setup() {
      return () =>
        h(KeepAlive, null, [onPage.value ? h(BangumiPage) : h(Elsewhere)]);
    },
  });
  const wrapper = mount(Host, {
    global: {
      plugins: [useMyI18n().i18n],
      stubs: {
        AbBangumiCard: true,
        AbEditRule: true,
        AbButton: true,
        AbPopup: true,
        TransitionGroup: false,
      },
    },
  });
  return { wrapper, onPage };
}

const reads = () => vi.mocked(apiBangumi.getAll).mock.calls.length;

describe('the homepage cards', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    vi.mocked(apiBangumi.getAll).mockClear();
    setVisibility('visible');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('read the list on entry and every minute while the page is visible', async () => {
    const { wrapper } = mountPage();
    await flushPromises();
    expect(reads()).toBe(1);

    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(2);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(3);
    wrapper.unmount();
  });

  it('read nothing while the tab is hidden, and catch up when it shows', async () => {
    const { wrapper } = mountPage();
    await flushPromises();
    setVisibility('hidden');
    await vi.advanceTimersByTimeAsync(180_000);
    expect(reads()).toBe(1);

    setVisibility('visible');
    await flushPromises();
    expect(reads()).toBe(2);
    wrapper.unmount();
  });

  it('skip a round while the rule window is open over the list', async () => {
    const { wrapper } = mountPage();
    await flushPromises();
    useBangumiStore().editRule.show = true;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(1);

    useBangumiStore().editRule.show = false;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(2);
    wrapper.unmount();
  });

  it('skip a round while the batch confirmation is open over the list', async () => {
    const { wrapper } = mountPage();
    await flushPromises();
    const store = useBangumiStore();
    store.enterSelectMode();
    store.toggleSelect(1);
    await flushPromises();
    const batchDisable = wrapper.findAllComponents({ name: 'AbButton' })[3];
    batchDisable.vm.$emit('click');
    await flushPromises();
    const confirm = wrapper.findComponent({ name: 'AbPopup' });
    expect(confirm.props('show')).toBe(true);

    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(1);

    confirm.vm.$emit('update:show', false);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(reads()).toBe(2);
    wrapper.unmount();
  });

  it('stop reading once the page is left', async () => {
    const { wrapper, onPage } = mountPage();
    await flushPromises();
    onPage.value = false;
    await flushPromises();
    await vi.advanceTimersByTimeAsync(180_000);
    expect(reads()).toBe(1);
    wrapper.unmount();
  });
});
