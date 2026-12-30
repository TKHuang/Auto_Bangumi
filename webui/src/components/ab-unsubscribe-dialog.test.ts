// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AbUnsubscribeDialog from './ab-unsubscribe-dialog.vue';
import MikanKeepSwitch from './mikan/mikan-keep-switch.vue';
import AbActionButton from './basic/ab-action-button.vue';
import type { SubscriptionSource } from '#/mikan';

const en = JSON.parse(
  readFileSync(resolve(process.cwd(), 'src/i18n/en.json'), 'utf8')
);

function t(key: string, params: Record<string, unknown> = {}) {
  const text = key.split('.').reduce<any>((node, part) => node?.[part], en);
  if (typeof text !== 'string') return key;
  return text.replace(/\{(\w+)\}/g, (_, name) => String(params[name] ?? ''));
}

const unsubscribeCard = vi.fn();
const accountStatus = vi.fn();
const push = vi.fn();
const success = vi.fn();
const info = vi.fn();

vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t,
    returnUserLangText: (texts: { en: string }) => texts.en,
    returnUserLangMsg: (answer: { msg_en: string }) => answer.msg_en,
  }),
}));
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({
    success: (...a: unknown[]) => success(...a),
    info: (...a: unknown[]) => info(...a),
    error: vi.fn(),
  }),
}));
vi.mock('vue-router', () => ({ useRouter: () => ({ push }) }));
vi.mock('@/api/mikan', () => ({
  apiMikan: {
    unsubscribeCard: (...a: unknown[]) => unsubscribeCard(...a),
    accountStatus: () => accountStatus(),
  },
}));

const PopupStub = defineComponent({
  props: { show: Boolean, title: String },
  setup(props, { slots }) {
    return () =>
      props.show
        ? h('section', [h('h2', props.title), slots.default?.()])
        : null;
  },
});

const CheckboxStub = defineComponent({
  props: { modelValue: Boolean },
  emits: ['update:modelValue'],
  setup(props, { emit, slots }) {
    return () =>
      h('label', [
        h('input', {
          type: 'checkbox',
          'data-testid': 'confirm-input',
          checked: props.modelValue,
          onChange: (e: Event) =>
            emit('update:modelValue', (e.target as HTMLInputElement).checked),
        }),
        slots.after?.(),
      ]);
  },
});

function source(over: Partial<SubscriptionSource> = {}): SubscriptionSource {
  return {
    bangumi_id: 10,
    official_title: '天是红河岸',
    kind: 'mikan_aggregate',
    rss_id: 1,
    rss_name: '我的番组',
    rss_url_display: 'https://mikanani.me/RSS/MyBangumi?token=••••3f2a',
    rss_enabled: true,
    mikan_bangumi_id: 4031,
    mikan_subgroup_id: 583,
    mikan_ids_from: 'db',
    mikan_account_state: 'logged_in',
    mikan_account_matches: true,
    shared_bangumis: [],
    shown: { cards: { '10': 3 } },
    owned_torrent_count: 12,
    deleted: false,
    pending_review: false,
    ...over,
  };
}

function mountDialog(src: SubscriptionSource) {
  return mount(AbUnsubscribeDialog, {
    props: { show: true, source: src },
    global: {
      components: { MikanKeepSwitch, AbActionButton },
      stubs: { AbPopup: PopupStub, AbCheckbox: CheckboxStub },
      mocks: { $t: t },
    },
  });
}

const submit = (w: ReturnType<typeof mountDialog>) =>
  w.get('[data-testid="unsubscribe-submit"]');

describe('ab-unsubscribe-dialog', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    unsubscribeCard.mockReset();
    accountStatus.mockReset().mockResolvedValue({ state: 'logged_in' });
    push.mockReset();
    success.mockReset();
    info.mockReset();
  });

  it('says which files are still on their way out instead of calling them deleted', async () => {
    const left = {
      msg_en: '2 files are still on their way out.',
      msg_zh: '还有 2 个文件正在删除。',
    };
    unsubscribeCard.mockResolvedValue({
      kind: 'mikan_aggregate',
      remote: 'unsubscribed',
      rss_deleted: false,
      kept_bangumi_ids: [],
      deleted_bangumi_ids: [10],
      left,
    });
    const w = mountDialog(source());
    w.findComponent(MikanKeepSwitch).vm.$emit('update:modelValue', false);
    await flushPromises();
    await submit(w).trigger('click');
    await flushPromises();

    expect(success).toHaveBeenCalledWith(
      'Unsubscribed “天是红河岸” and removed its card'
    );
    expect(info).toHaveBeenCalledWith(left.msg_en);
    expect(w.emitted('done')).toHaveLength(1);
  });

  it('never names Mikan for a single feed and only removes it from the RSS list', async () => {
    unsubscribeCard.mockResolvedValue({
      kind: 'single_rss',
      remote: 'skipped',
      rss_deleted: true,
      kept_bangumi_ids: [10],
      deleted_bangumi_ids: [],
    });
    const w = mountDialog(
      source({ kind: 'single_rss', rss_id: 14, rss_name: '天是红河岸' })
    );

    expect(w.text()).not.toMatch(/mikan/i);
    expect(w.findAll('input[type="checkbox"]')).toHaveLength(1);

    await submit(w).trigger('click');
    await flushPromises();
    expect(unsubscribeCard).toHaveBeenCalledWith(10, {
      keep_bangumi: true,
      shown: { cards: { '10': 3 } },
      confirm_shared_rss: false,
      confirmed_bangumi_keys: null,
      manual_mikan_url: null,
    });
  });

  it('closes when the card changed since it read it, leaving the reload to the page', async () => {
    unsubscribeCard.mockRejectedValue({
      status: 409,
      error_code: 'stale_view',
      msg_en: 'This page is out of date.',
      msg_zh: '',
    });
    const w = mountDialog(source({ kind: 'single_rss', rss_id: 14 }));

    await submit(w).trigger('click');
    await flushPromises();

    expect(w.emitted('update:show')?.at(-1)).toEqual([false]);
    expect(w.emitted('leave')).toHaveLength(1);
    expect(w.emitted('done')).toBeUndefined();
  });

  it('keeps the card by default; switching it off turns the button dangerous and says what goes', async () => {
    const w = mountDialog(source());
    expect(submit(w).classes()).toContain('ab-action--primary');

    await w.get('[data-testid="keep-switch"]').setValue(false);

    expect(submit(w).classes()).toContain('ab-action--danger');
    expect(submit(w).text()).toBe('Unsubscribe and delete files');
    expect(w.text()).toContain('the files of 12 torrents are deleted');
  });

  it('sends an aggregate with no working Mikan login to the settings', async () => {
    const w = mountDialog(source({ mikan_account_state: 'auth_failed' }));

    expect(submit(w).attributes('disabled')).toBeDefined();
    const go = w
      .findAll('button')
      .find((b) => b.text() === 'Log in to Mikan in Settings');
    await go!.trigger('click');
    expect(push).toHaveBeenCalledWith({
      path: '/config',
      query: { panel: 'mikan' },
    });
    expect(w.emitted('leave')).toHaveLength(1);
  });

  it('lets a shared feed go only after the owner accepts every show it takes', async () => {
    const shared = [
      { id: 10, key: '10:a', official_title: 'A', deleted: false },
      { id: 11, key: '11:b', official_title: 'B', deleted: false },
      { id: 12, key: '12:c', official_title: 'C', deleted: true },
    ];
    const w = mountDialog(
      source({ kind: 'shared_rss', shared_bangumis: shared })
    );
    expect(w.text()).toContain('This feed brings 3 shows');
    expect(submit(w).attributes('disabled')).toBeDefined();

    await w.get('[data-testid="confirm-input"]').setValue(true);

    expect(submit(w).attributes('disabled')).toBeUndefined();
  });

  it('sends the cards the owner accepted by their keys and asks again when the feed changed meanwhile', async () => {
    const shared = [
      { id: 10, key: '10:a', official_title: 'A', deleted: false },
      { id: 11, key: '11:b', official_title: 'B', deleted: false },
    ];
    unsubscribeCard.mockRejectedValueOnce({
      error_code: 'shared_rss_confirm_required',
      shared_bangumis: [
        ...shared,
        { id: 13, key: '13:d', official_title: 'D', deleted: false },
      ],
    });
    const w = mountDialog(
      source({ kind: 'shared_rss', shared_bangumis: shared })
    );
    await w.get('[data-testid="confirm-input"]').setValue(true);
    await submit(w).trigger('click');
    await flushPromises();

    expect(unsubscribeCard).toHaveBeenCalledWith(
      10,
      expect.objectContaining({
        confirm_shared_rss: true,
        confirmed_bangumi_keys: ['10:a', '11:b'],
      })
    );
    expect(w.text()).toContain('D');
    expect(w.text()).toContain(en.mikan.unsub.shared_changed);
    expect(submit(w).attributes('disabled')).toBeDefined();
  });

  it('shows a Mikan failure in words and offers the retry, keeping the dialog open', async () => {
    unsubscribeCard.mockRejectedValue({
      status: 502,
      error_code: 'mikan_unreachable',
      msg_en: '',
      msg_zh: '',
    });
    const w = mountDialog(source());

    await submit(w).trigger('click');
    await flushPromises();

    expect(w.get('[role="alert"]').text()).toContain('Cannot reach Mikan');
    expect(submit(w).text()).toBe('Retry');
    expect(w.emitted('done')).toBeUndefined();
  });

  it('says what is not known, and reads what is open, when Mikan never confirmed', async () => {
    unsubscribeCard.mockRejectedValue({
      status: 502,
      error_code: 'mikan_unreachable',
      msg_en: '',
      msg_zh: '',
      remote_state: 'unknown',
    });
    const w = mountDialog(source());

    await submit(w).trigger('click');
    await flushPromises();

    const alert = w.get('[role="alert"]').text();
    expect(alert).toContain('may or may not have happened on Mikan');
    expect(accountStatus).toHaveBeenCalledTimes(1);
  });
});
