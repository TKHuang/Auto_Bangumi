// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import MikanExpand from './mikan-expand.vue';
import MikanOpenCommands from './mikan-open-commands.vue';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  MikanAccountStatus,
  MikanDetail,
  MikanOpenCommand,
  MikanSubgroup,
} from '#/mikan';

localStorage.setItem('lang', 'en');
await useMyI18n().ready;

const detail = vi.fn();
const unsubscribe = vi.fn();
const accountStatus = vi.fn();
const stopFollowing = vi.fn();
const failed = vi.fn();
const warning = vi.fn();

vi.mock('@/api/mikan', () => ({
  apiMikan: {
    detail: (...a: unknown[]) => detail(...a),
    unsubscribe: (...a: unknown[]) => unsubscribe(...a),
    subscribe: vi.fn(),
    refreshFeed: vi.fn(),
    accountStatus: () => accountStatus(),
    stopFollowing: (...a: unknown[]) => stopFollowing(...a),
  },
}));
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({
    success: vi.fn(),
    error: (...a: unknown[]) => failed(...a),
    warning: (...a: unknown[]) => warning(...a),
  }),
}));
vi.mock('vue-router', async (orig) => ({
  ...(await orig<typeof import('vue-router')>()),
  useRouter: () => ({ push: vi.fn() }),
}));

const PopupStub = defineComponent({
  props: { show: Boolean, title: String },
  setup(props, { slots }) {
    return () =>
      props.show
        ? h('section', { 'data-testid': 'popup' }, [
            h('h2', props.title),
            slots.default?.(),
          ])
        : null;
  },
});

function sub(id: number, name: string, subscribed = false): MikanSubgroup {
  return {
    subgroup_id: id,
    name,
    updated_at: null,
    mikan_subscribed: subscribed,
    language: subscribed ? 2 : null,
    rss_url: '',
    see_more_url: '',
    episodes_truncated: false,
    ab_shown: { cards: {} },
    episodes: [],
    ab_bangumi_id: null,
    ab_source_type: 'none',
    ab_active: false,
    ab_unsubscribed: false,
    ab_owned_torrent_count: 0,
  };
}

function show(id: number, title: string, group: string): MikanDetail {
  return {
    bangumi_id: id,
    title,
    jp_title: null,
    poster_path: null,
    poster_url: null,
    air_day: null,
    start_date: null,
    official_url: null,
    bgm_url: null,
    mikan_url: `https://mikanani.me/Home/Bangumi/${id}`,
    rss_url: '',
    mikan_subscribed: true,
    ab_rules: [],
    subgroups: [sub(7, group, true)],
  };
}

function open(over: Partial<MikanOpenCommand> = {}): MikanOpenCommand {
  return {
    id: 5,
    mikan_bangumi_id: 1,
    subgroup_id: 7,
    title: 'Show 1',
    wanted: 'unsubscribed',
    bangumi_ids: [12],
    finishes_itself: true,
    takes_long: false,
    in_force_here: false,
    asks_again: false,
    ...over,
  };
}

const status = (...open_commands: MikanOpenCommand[]) =>
  ({ state: 'logged_in', open_commands }) as unknown as MikanAccountStatus;

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

function mountExpand(mikanId: number) {
  return mount(MikanExpand, {
    props: { mikanId, accountState: 'logged_in', boundRssId: null },
    global: {
      plugins: [useMyI18n().i18n],
      components: { MikanOpenCommands },
      stubs: {
        AbPopup: PopupStub,
        AbImage: true,
        AbAddRss: true,
        MikanKeepSwitch: true,
        AbActionButton: defineComponent({
          emits: ['click'],
          setup(_, { slots, emit, attrs }) {
            return () =>
              h(
                'button',
                { ...attrs, onClick: () => emit('click') },
                slots.default?.()
              );
          },
        }),
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  detail.mockReset();
  unsubscribe.mockReset();
  accountStatus.mockReset().mockResolvedValue(status());
  warning.mockReset();
});

describe('mikan-expand opened on another show in the same row', () => {
  it('draws the show it shows now when the first answer comes last', async () => {
    const first = deferred<MikanDetail>();
    const second = deferred<MikanDetail>();
    detail.mockImplementation((id: number) =>
      id === 1 ? first.promise : second.promise
    );

    const wrapper = mountExpand(1);
    await wrapper.setProps({ mikanId: 2 });
    second.resolve(show(2, 'Show B', 'GroupB'));
    await flushPromises();
    first.resolve(show(1, 'Show A', 'GroupA'));
    await flushPromises();

    expect(wrapper.get('.mx__title').text()).toBe('Show B');
    expect(wrapper.text()).toContain('GroupB');
    expect(wrapper.text()).not.toContain('GroupA');
  });

  it('closes the unsubscribe dialog when another show opens, and sends the id it was opened for', async () => {
    detail.mockImplementation((id: number) =>
      Promise.resolve(show(id, `Show ${id}`, `Group${id}`))
    );
    unsubscribe.mockResolvedValue({ remote: 'unsubscribed' });

    const wrapper = mountExpand(1);
    await flushPromises();
    await wrapper.get('[data-testid="sub-chip-7"]').trigger('click');
    expect(wrapper.find('[data-testid="popup"]').exists()).toBe(true);

    await wrapper.setProps({ mikanId: 2 });
    await flushPromises();
    expect(wrapper.find('[data-testid="popup"]').exists()).toBe(false);

    await wrapper.get('[data-testid="sub-chip-7"]').trigger('click');
    await wrapper.get('[data-testid="confirm-unsubscribe"]').trigger('click');
    await flushPromises();
    expect(unsubscribe).toHaveBeenCalledTimes(1);
    expect(unsubscribe.mock.calls[0][0]).toMatchObject({
      mikan_bangumi_id: 2,
      subgroup_id: 7,
    });
  });

  it('warns about cards it left alone after Mikan unsubscribed', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    unsubscribe.mockResolvedValue({
      remote: 'unsubscribed',
      kept_bangumi_ids: [],
      deleted_bangumi_ids: [],
      skipped_bangumi_ids: [12, 13],
    });

    const wrapper = mountExpand(1);
    await flushPromises();
    await wrapper.get('[data-testid="sub-chip-7"]').trigger('click');
    await wrapper.get('[data-testid="confirm-unsubscribe"]').trigger('click');
    await flushPromises();

    expect(warning).toHaveBeenCalledTimes(1);
    expect(String(warning.mock.calls[0][0])).toContain('#12');
    expect(String(warning.mock.calls[0][0])).toContain('#13');
  });
});

describe('mikan-expand with a change that is not finished', () => {
  it('says which cards wait, and what Mikan did, when only Mikan is done', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    unsubscribe.mockRejectedValue({
      status: 409,
      error_code: 'op_in_flight',
      msg_en: 'Mikan has unsubscribed the show, but its files still move.',
      msg_zh: '',
      remote: 'unsubscribed',
      pending_bangumi_ids: [12, 13],
    });
    const wrapper = mountExpand(1);
    await flushPromises();
    accountStatus.mockResolvedValue(status(open()));

    await wrapper.get('[data-testid="sub-chip-7"]').trigger('click');
    await wrapper.get('[data-testid="confirm-unsubscribe"]').trigger('click');
    await flushPromises();

    const alert = wrapper.get('[role="alert"]').text();
    expect(alert).toContain('Mikan has unsubscribed the show');
    expect(alert).toContain('#12, #13');
    const list = wrapper.get('[data-testid="mikan-open-commands"]').text();
    expect(list).toContain('Show 1');
    expect(list).toContain('Group1');
    // Mikan's side changed: the panel and the page behind it read it again.
    expect(detail).toHaveBeenCalledTimes(2);
    expect(wrapper.emitted('changed')).toHaveLength(1);
  });

  it('lists only this show and reads it again once it is finished', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    const wrapper = mountExpand(1);
    const account = useMikanAccountStore();
    account.status = status(open(), open({ mikan_bangumi_id: 2, title: 'B' }));
    await flushPromises();
    const list = wrapper.get('[data-testid="mikan-open-commands"]');
    expect(list.findAll('li')).toHaveLength(1);
    expect(detail).toHaveBeenCalledTimes(1);

    account.status = status(open({ mikan_bangumi_id: 2, title: 'B' }));
    await flushPromises();

    expect(wrapper.find('[data-testid="mikan-open-commands"]').exists()).toBe(
      false
    );
    expect(detail).toHaveBeenCalledTimes(2);
  });

  it('asks the owner when the login it needs is gone', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    const wrapper = mountExpand(1);
    useMikanAccountStore().status = status(
      open({ finishes_itself: false, subgroup_id: null, title: null })
    );
    await flushPromises();

    const text = wrapper.get('[data-testid="mikan-open-commands"]').text();
    expect(text).toContain('Mikan #1');
    expect(text).toContain('Log in to Mikan');
    expect(text).not.toContain('by itself;');
  });

  it('takes a change of an earlier login off the list, and says why it cannot', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    const wrapper = mountExpand(1);
    const account = useMikanAccountStore();
    account.status = status(open());
    await flushPromises();
    const stop = '[data-testid="mikan-stop-following"]';
    expect(wrapper.find(stop).exists()).toBe(false);

    account.status = status(open({ id: 9, finishes_itself: false }));
    await flushPromises();
    const text = wrapper.get('[data-testid="mikan-open-commands"]').text();
    expect(text).toContain('no longer follows this change');
    expect(text).toContain('The card stays as it is');
    accountStatus.mockResolvedValue(account.status);
    stopFollowing.mockRejectedValueOnce({ msg_en: 'Still open.', msg_zh: '' });
    await wrapper.get(stop).trigger('click');
    await flushPromises();
    expect(failed).toHaveBeenCalledWith('Still open.');

    stopFollowing.mockResolvedValueOnce(status());
    await wrapper.get(stop).trigger('click');
    await flushPromises();
    expect(stopFollowing).toHaveBeenLastCalledWith(9);
    expect(wrapper.find('[data-testid="mikan-open-commands"]').exists()).toBe(
      false
    );
  });

  it('lets the owner end a change Mikan has not settled for long', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    const wrapper = mountExpand(1);
    const account = useMikanAccountStore();
    account.status = status(open({ id: 9, takes_long: true }));
    await flushPromises();

    const text = wrapper.get('[data-testid="mikan-open-commands"]').text();
    expect(text).toContain('at most once an hour');
    expect(text).toContain('no longer follows this change');
    expect(text).not.toContain('Log in to Mikan');
    stopFollowing.mockResolvedValueOnce(status());
    await wrapper.get('[data-testid="mikan-stop-following"]').trigger('click');
    await flushPromises();
    expect(stopFollowing).toHaveBeenLastCalledWith(9);
  });

  it('says a choice holds here while an older change may still reach Mikan', async () => {
    detail.mockResolvedValue(show(1, 'Show 1', 'Group1'));
    const wrapper = mountExpand(1);
    const account = useMikanAccountStore();
    const text = async (over: Partial<MikanOpenCommand>) => {
      account.status = status(open({ asks_again: true, ...over }));
      await flushPromises();
      return wrapper.get('[data-testid="mikan-open-commands"]').text();
    };

    const here = await text({ in_force_here: true });
    expect(here).toContain(
      'You unsubscribed “Show 1” (Group1). That holds here.'
    );
    expect(here).toContain('checks Mikan once more');
    expect(here).not.toContain('not finished');

    const waits = await text({});
    expect(waits).toContain('not finished yet');
    expect(waits).toContain('asks it again');
    expect(waits).not.toContain('nothing changes here');

    const blind = await text({ in_force_here: true, finishes_itself: false });
    expect(blind).toContain('cannot check');
    expect(blind).toContain('Log in to Mikan');
  });
});

describe('mikan-expand language bubble', () => {
  it('takes focus, moves with arrow keys, and closes alone on Esc with focus back on its button', async () => {
    const detailOf = show(1, 'Show A', 'GroupA');
    detailOf.subgroups.push(sub(8, 'Kirara'));
    detail.mockResolvedValue(detailOf);

    const host = document.createElement('div');
    document.body.appendChild(host);
    const panel = mount(MikanExpand, {
      attachTo: host,
      props: { mikanId: 1, accountState: 'logged_in', boundRssId: null },
      global: {
        plugins: [useMyI18n().i18n],
        stubs: { AbPopup: true, AbImage: true, AbAddRss: true },
      },
    });
    await flushPromises();

    await panel.get('[data-testid="sub-chip-8"]').trigger('click');
    await flushPromises();
    const checked = () => document.activeElement as HTMLElement;
    expect(checked().getAttribute('role')).toBe('radio');
    expect(checked().getAttribute('aria-checked')).toBe('true');
    const first = checked().dataset.testid;

    checked().dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true })
    );
    await flushPromises();
    expect(checked().dataset.testid).not.toBe(first);
    expect(checked().getAttribute('aria-checked')).toBe('true');

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await flushPromises();
    expect(panel.find('[role="radiogroup"]').exists()).toBe(false);
    expect(checked().dataset.testid).toBe('sub-chip-8');
    expect(panel.emitted('close')).toBeUndefined();

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(panel.emitted('close')).toHaveLength(1);
    panel.unmount();
  });
});
