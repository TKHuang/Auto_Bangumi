// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import type { VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AbRssRecreate from './ab-rss-recreate.vue';
import { apiDownload } from '@/api/download';
import { apiRSS } from '@/api/rss';
import { useMessage } from '@/hooks/useMessage';
import { useBangumiStore } from '@/store/bangumi';
import type { BangumiAPI, BangumiRule } from '#/bangumi';
import { ruleTemplate } from '#/bangumi';
import type { RSS } from '#/rss';

vi.mock('@/api/rss', () => ({
  apiRSS: {
    get: vi.fn(),
    getPendingBangumi: vi.fn(),
    recreate: vi.fn(),
    targets: vi.fn(),
  },
}));
vi.mock('@/api/download', () => ({
  apiDownload: {
    analysisTorrents: vi.fn(),
    subscribe: vi.fn(),
    subscribeBatch: vi.fn(),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
  };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t: (key: string) => key,
    returnUserLangText: (texts: { en: string }) => texts.en,
  }),
}));
vi.mock('@/store/bangumi', () => {
  const store = { getAll: vi.fn() };
  return { useBangumiStore: () => store };
});

const api = {
  rssGet: vi.mocked(apiRSS.get),
  getPendingBangumi: vi.mocked(apiRSS.getPendingBangumi),
  recreate: vi.mocked(apiRSS.recreate),
  targets: vi.mocked(apiRSS.targets),
  analysisTorrents: vi.mocked(apiDownload.analysisTorrents),
  subscribe: vi.mocked(apiDownload.subscribe),
  subscribeBatch: vi.mocked(apiDownload.subscribeBatch),
  message: vi.mocked(useMessage()),
  getAll: vi.mocked(useBangumiStore().getAll),
};

const PopupStub = defineComponent({
  props: { show: Boolean, title: String, css: String },
  setup(props, { slots }) {
    return () =>
      props.show
        ? h(
            'section',
            { 'data-popup': props.title, 'data-css': props.css },
            slots.default?.()
          )
        : null;
  },
});

const RuleStub = defineComponent({
  props: { rule: Object, readonlyOfficialTitle: Boolean },
  emits: ['update:rule'],
  setup(props) {
    return () => {
      const rule = props.rule as BangumiRule;
      return h('div', {
        'data-rule': rule.title_raw,
        'data-official-title': rule.official_title,
        'data-readonly': String(props.readonlyOfficialTitle),
      });
    };
  },
});

const ButtonStub = defineComponent({
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () =>
      h('button', { onClick: () => emit('click') }, slots.default?.());
  },
});

// What the review dialog read of the feed before its preview.
const SHOWN = { feeds: { '1': 4 }, cards: { '11': 2 } };

const rss: RSS = {
  id: 7,
  name: 'Feed',
  url: 'https://mikan.test/rss',
  aggregate: false,
  parser: 'mikan',
  enabled: true,
  last_update: null,
  last_status: null,
  last_error: null,
};

function bangumiApi(overrides: Partial<BangumiAPI>): BangumiAPI {
  return {
    ...ruleTemplate,
    filter: '720',
    rss_link: rss.url,
    rss_id: rss.id,
    ...overrides,
  };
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

let wrapper: VueWrapper | null = null;

async function openRecreate({
  data,
  pending = [],
  autoDeleteOnCancel = true,
  awaitOpen = true,
}: {
  data: BangumiAPI[];
  pending?: BangumiAPI[];
  autoDeleteOnCancel?: boolean;
  awaitOpen?: boolean;
}) {
  api.rssGet.mockResolvedValue([rss]);
  api.getPendingBangumi.mockResolvedValue(pending);
  api.recreate.mockResolvedValue(data);
  api.targets.mockResolvedValue({ shown: SHOWN, bangumi: [] });
  wrapper = mount(AbRssRecreate, {
    props: { autoDeleteOnCancel },
    global: {
      stubs: {
        'ab-popup': PopupStub,
        'ab-rule': RuleStub,
        'ab-button': ButtonStub,
        'ab-skeleton-card': true,
        'n-empty': true,
      },
      mocks: {
        $t: (key: string, args?: { count: number }) =>
          args ? `${key}:${args.count}` : key,
      },
    },
  });
  const opening = (
    wrapper.vm as unknown as { open: (id: number) => Promise<void> }
  ).open(rss.id);
  if (awaitOpen) await opening;
  await flushPromises();
  return wrapper;
}

function leaf(name: string) {
  const node = wrapper!
    .findAll('div')
    .find((div) => div.element.children.length === 0 && div.text() === name);
  if (!node) throw new Error(`no element with text ${name}`);
  return node;
}

function isShown(name: string) {
  let el: HTMLElement | null = leaf(name).element as HTMLElement;
  while (el) {
    if (el.style.display === 'none') return false;
    el = el.parentElement;
  }
  return true;
}

const waitDebounce = () => new Promise((resolve) => setTimeout(resolve, 350));

function buttonNamed(text: string) {
  return wrapper!.findAll('button').find((b) => b.text() === text);
}

async function editFilterOf(index: number, filter: string) {
  const form = wrapper!.findAllComponents(RuleStub)[index];
  form.vm.$emit('update:rule', { ...form.props('rule'), filter: [filter] });
  await flushPromises();
}

beforeEach(() => {
  vi.clearAllMocks();
  api.subscribe.mockResolvedValue({ msg_en: 'Subscribed Solo.', msg_zh: '' });
  api.subscribeBatch.mockResolvedValue({ msg_en: '', msg_zh: '' });
});

afterEach(async () => {
  wrapper?.unmount();
  wrapper = null;
  await waitDebounce();
});

describe('ab-rss-recreate with one bangumi', () => {
  it('previews the feed without title_raw and subscribes through /rss/subscribe', async () => {
    api.analysisTorrents.mockResolvedValue([
      torrent('ep1', false),
      torrent('ep2', true),
    ]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo', official_title: 'Solo Title' })],
    });
    await waitDebounce();

    expect(api.analysisTorrents.mock.calls).toEqual([[rss, '720']]);
    expect(wrapper!.find('[data-css]').attributes('data-css')).toBe(
      'max-w-1000'
    );
    expect(
      wrapper!.find('[data-rule="Solo"]').attributes('data-readonly')
    ).toBe('false');
    expect(wrapper!.text()).not.toContain('rss.found_bangumi_count');
    expect(wrapper!.text()).toContain('rss.keep (1)');
    expect(wrapper!.text()).toContain('rss.exclude (1)');

    await leaf('ep1').trigger('click');
    await wrapper!.find('button').trigger('click');
    await flushPromises();

    expect(api.subscribeBatch).not.toHaveBeenCalled();
    expect(api.subscribe).toHaveBeenCalledTimes(1);
    const [rule, sentRss, shown, deleteFiles, included, excluded] =
      api.subscribe.mock.calls[0];
    expect(rule).toMatchObject({
      title_raw: 'Solo',
      official_title: 'Solo Title',
      filter: ['720'],
      rss_link: [rss.url],
    });
    expect(shown).toEqual(SHOWN);
    expect([sentRss, deleteFiles, included, excluded]).toEqual([
      rss,
      false,
      [],
      ['h-ep1', 'h-ep2'],
    ]);
    expect(api.message.success).toHaveBeenCalledWith('Subscribed Solo.');
    expect(api.getAll).toHaveBeenCalledTimes(1);
    expect(wrapper!.emitted('subscribed')).toHaveLength(1);
  });

  it.each([{ waiting: 2 }, { unread: 1 }])(
    'warns with what the server says is still open: %o',
    async (data) => {
      api.subscribe.mockResolvedValueOnce({
        msg_en: 'Subscribed Solo. Not all of it is there yet.',
        msg_zh: '',
        data,
      });
      api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
      await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
      await waitDebounce();
      await wrapper!.find('button').trigger('click');
      await flushPromises();
      expect(api.message.warning).toHaveBeenCalledWith(
        'Subscribed Solo. Not all of it is there yet.'
      );
      expect(api.message.success).not.toHaveBeenCalled();
      expect(wrapper!.emitted('subscribed')).toHaveLength(1);
    }
  );

  it('says which files of the old cards are still on their way out', async () => {
    const left = { msg_en: '1 file is still on its way out.', msg_zh: '' };
    api.subscribe.mockResolvedValueOnce({
      msg_en: '',
      msg_zh: '',
      data: { left },
    });
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await waitDebounce();
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.message.info).toHaveBeenCalledWith(left.msg_en);
    expect(wrapper!.emitted('subscribed')).toHaveLength(1);
  });

  it('reads the feed again when the subscribe finds the preview out of date', async () => {
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo', official_title: 'Solo Title' })],
    });
    await waitDebounce();
    api.subscribe.mockRejectedValueOnce({
      status: 409,
      error_type: 'stale_view',
      msg_en: '',
      msg_zh: '',
    });
    const fresh = { feeds: { '1': 5 }, cards: {} };
    api.targets.mockResolvedValueOnce({ shown: fresh, bangumi: [] });

    await wrapper!.find('button').trigger('click');
    await flushPromises();
    await waitDebounce();

    expect(api.targets).toHaveBeenCalledTimes(2);
    expect(api.recreate).toHaveBeenCalledTimes(2);
    expect(api.message.error).not.toHaveBeenCalled();
    expect(wrapper!.emitted('subscribed')).toBeUndefined();

    await flushPromises();
    await waitDebounce();
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[1][2]).toEqual(fresh);
  });

  it('sends one preview on open, so no later reply overwrites a choice made on it', async () => {
    type Rows = ReturnType<typeof torrent>[];
    const later: ((rows: Rows) => void)[] = [];
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockResolvedValueOnce([torrent('ep1', false)])
      .mockImplementation(
        () =>
          new Promise<Rows>((resolve) => {
            later.push(resolve);
          })
      );
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await leaf('ep1').trigger('click');
    await waitDebounce();
    later.forEach((resolve) => resolve([torrent('ep1', false)]));
    await flushPromises();
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([[], ['h-ep1']]);
    expect(api.analysisTorrents).toHaveBeenCalledTimes(1);
  });

  it('does not subscribe with an edited filter until its preview has loaded', async () => {
    type Rows = ReturnType<typeof torrent>[];
    let finishEdited!: (rows: Rows) => void;
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockResolvedValueOnce([torrent('ep1', false), torrent('ep2', true)])
      .mockImplementationOnce(
        () =>
          new Promise<Rows>((resolve) => {
            finishEdited = resolve;
          })
      );
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    const form = wrapper!.getComponent(RuleStub);
    form.vm.$emit('update:rule', { ...form.props('rule'), filter: ['1080'] });
    await flushPromises();
    const button = wrapper!.find('button');
    await button.trigger('click');
    await waitDebounce();
    await button.trigger('click');
    await flushPromises();
    expect(
      api.subscribe.mock.calls.map((call) => [call[0].filter, call[4], call[5]])
    ).toEqual([]);
    expect(button.attributes('loading')).toBe('true');

    finishEdited([torrent('ep3', false)]);
    await flushPromises();
    expect(button.attributes('loading')).toBe('false');
    await button.trigger('click');
    await flushPromises();
    expect(api.subscribe).toHaveBeenCalledTimes(1);
    const [rule, , , , included, excluded] = api.subscribe.mock.calls[0];
    expect([rule.filter, included, excluded]).toEqual([
      ['1080'],
      ['h-ep3'],
      [],
    ]);
  });

  it('takes the first pending official title and makes it read-only', async () => {
    api.analysisTorrents.mockResolvedValue([]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo', official_title: 'Parsed' })],
      pending: [
        bangumiApi({ title_raw: 'Other', official_title: 'Pending Title' }),
      ],
    });

    const rule = wrapper!.find('[data-rule="Solo"]');
    expect(rule.attributes('data-official-title')).toBe('Pending Title');
    expect(rule.attributes('data-readonly')).toBe('true');
  });

  it('shows the parsing error and a rule built from the partial data', async () => {
    api.analysisTorrents.mockResolvedValue([]);
    api.rssGet.mockResolvedValue([rss]);
    await openRecreate({ data: [] });
    api.recreate.mockRejectedValue({
      error_type: 'bangumi_parsing_failed',
      msg_en: 'Could not parse',
      msg_zh: '無法解析',
      partial_data: {
        raw_title: 'Raw',
        group: 'G',
        season: 2,
        resolution: '1080p',
        subtitle: null,
      },
    });
    api.analysisTorrents.mockClear();
    await (
      wrapper!.vm as unknown as { open: (id: number) => Promise<void> }
    ).open(rss.id);
    await flushPromises();
    expect(wrapper!.text()).toContain('rss.manual_input.parsing_failed_title');
    expect(wrapper!.text()).toContain('Could not parse');
    expect(wrapper!.find('[data-rule="Raw"]').exists()).toBe(true);
    expect(api.analysisTorrents.mock.calls[0]).toEqual([rss, '']);
  });

  it('asks whether to delete files when not auto-deleting', async () => {
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo' })],
      autoDeleteOnCancel: false,
    });

    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe).not.toHaveBeenCalled();
    const yes = wrapper!
      .findAll('button')
      .find((b) => b.text() === 'rss.delete_files_yes');
    await yes!.trigger('click');
    await flushPromises();

    expect(api.subscribe.mock.calls[0].slice(1)).toEqual([
      rss,
      SHOWN,
      true,
      ['h-ep1'],
      [],
    ]);
  });
});

describe('ab-rss-recreate with several bangumi', () => {
  const seasonUrl = 'https://mikan.test/season-b';
  const data = [
    bangumiApi({ title_raw: 'A', official_title: 'Title A' }),
    bangumiApi({
      title_raw: 'B',
      official_title: '',
      filter: '720,简',
      rss_link: seasonUrl,
    }),
  ];

  function previewFor(_: RSS, __: string, titleRaw?: string) {
    return Promise.resolve(
      titleRaw === 'A'
        ? [torrent('a1', false), torrent('a2', true)]
        : [torrent('b1', true)]
    );
  }

  it('previews each rule from its own feed and subscribes through /rss/subscribe/batch', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({
      data,
      pending: [
        bangumiApi({
          title_raw: '',
          official_title: 'Pending B',
          rss_link: seasonUrl,
        }),
      ],
    });
    await waitDebounce();

    const season = { ...rss, url: seasonUrl };
    expect(api.analysisTorrents.mock.calls).toEqual([
      [rss, '720', 'A'],
      [season, '720,简'],
    ]);
    expect(wrapper!.find('[data-css]').attributes('data-css')).toBe(
      'max-w-1000'
    );
    expect(wrapper!.text()).toContain('rss.found_bangumi_count:2');
    expect(wrapper!.text()).toContain('rss.will_subscribe_count:2');
    expect(wrapper!.text()).toContain('Title A');
    expect(wrapper!.text()).toContain('Pending B');
    expect(wrapper!.text()).toContain('rss.needs_review_badge');
    const ruleA = wrapper!.find('[data-rule="A"]');
    expect(ruleA.attributes('data-official-title')).toBe('Title A');
    expect(ruleA.attributes('data-readonly')).toBe('true');
    expect(
      wrapper!.find('[data-rule="B"]').attributes('data-official-title')
    ).toBe('Pending B');

    expect(isShown('a1')).toBe(true);
    expect(isShown('b1')).toBe(false);

    await leaf('b1').trigger('click');
    api.subscribeBatch.mockResolvedValue({ msg_en: 'saved', msg_zh: 'saved' });
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(api.subscribe).not.toHaveBeenCalled();
    expect(api.subscribeBatch).toHaveBeenCalledTimes(1);
    const [list, sentRss, shown, deleteFiles, selections] =
      api.subscribeBatch.mock.calls[0];
    expect(
      list.map((b: BangumiRule) => [b.title_raw, b.official_title, b.filter])
    ).toEqual([
      ['A', 'Title A', ['720']],
      ['B', 'Pending B', ['720', '简']],
    ]);
    expect(shown).toEqual(SHOWN);
    expect([sentRss, deleteFiles, selections]).toEqual([
      rss,
      false,
      [
        { included_hashes: ['h-a1'], excluded_hashes: ['h-a2'] },
        { included_hashes: ['h-b1'], excluded_hashes: [] },
      ],
    ]);
    expect(api.message.success).toHaveBeenCalledWith('saved');
  });

  it('matches each pending bangumi by its season feed, as the pending API returns no title_raw', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({
      data,
      pending: [
        bangumiApi({
          title_raw: '',
          official_title: 'Stored Feed',
          rss_link: rss.url,
        }),
        bangumiApi({
          title_raw: '',
          official_title: 'Stored B',
          rss_link: seasonUrl,
        }),
      ],
    });

    expect(
      wrapper!.find('[data-rule="A"]').attributes('data-official-title')
    ).toBe('Title A');
    expect(
      wrapper!.find('[data-rule="B"]').attributes('data-official-title')
    ).toBe('Stored B');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    const sent = api.subscribeBatch.mock.calls[0][0].map(
      (b: BangumiRule) => b.official_title
    );
    expect(sent).toEqual(['Title A', 'Stored B']);
  });

  it('expands one card at a time and reloads its preview on expand', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({ data });
    await waitDebounce();
    api.analysisTorrents.mockClear();

    await wrapper!
      .findAll('div')
      .find(
        (d) => d.element.children.length === 0 && d.text() === 'rss.bangumi #2'
      )!
      .trigger('click');
    await flushPromises();
    expect(isShown('b1')).toBe(true);
    expect(isShown('a1')).toBe(false);
    expect(api.analysisTorrents.mock.calls).toEqual([
      [{ ...rss, url: seasonUrl }, '720,简'],
    ]);
  });

  it('sends no choices for a card whose preview failed for its edited filter', async () => {
    api.analysisTorrents.mockImplementation((feed, filter, titleRaw) =>
      filter === '1080'
        ? Promise.reject(new Error('feed error'))
        : previewFor(feed, filter, titleRaw)
    );
    await openRecreate({ data });
    await editFilterOf(1, '1080');
    await waitDebounce();
    await flushPromises();
    expect(wrapper!.text()).not.toContain('b1');
    expect(wrapper!.text()).toContain('rss.preview_failed');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    const [list, , , , selections] = api.subscribeBatch.mock.calls[0];
    expect(list.map((b: BangumiRule) => b.filter)).toEqual([['720'], ['1080']]);
    expect(selections).toEqual([
      { included_hashes: ['h-a1'], excluded_hashes: ['h-a2'] },
      { included_hashes: [], excluded_hashes: [] },
    ]);
  });
});

it('keeps the new batch selections when a previous single preview arrives late', async () => {
  let finishOld!: (rows: ReturnType<typeof torrent>[]) => void;
  api.analysisTorrents.mockImplementationOnce(
    () =>
      new Promise<ReturnType<typeof torrent>[]>((resolve) => {
        finishOld = resolve;
      })
  );
  api.analysisTorrents.mockImplementation(async (_rss, _filter, raw) => [
    torrent(raw || 'Old', false),
  ]);
  await openRecreate({ data: [bangumiApi({ title_raw: 'Old' })] });
  await waitDebounce();
  const popup = wrapper!.getComponent(PopupStub);
  popup.vm.$emit('update:show', false);
  await flushPromises();
  const nextRss = { ...rss, id: 8, url: 'https://mikan.test/next' };
  api.rssGet.mockResolvedValue([nextRss]);
  api.recreate.mockResolvedValue(
    ['New A', 'New B'].map((title_raw) =>
      bangumiApi({ title_raw, rss_link: nextRss.url, rss_id: nextRss.id })
    )
  );
  await (
    wrapper!.vm as unknown as { open: (id: number) => Promise<void> }
  ).open(nextRss.id);
  await waitDebounce();
  finishOld([torrent('ForeignExcluded', true)]);
  await flushPromises();
  await wrapper!.findAll('button').at(-1)!.trigger('click');
  await flushPromises();
  const choices = api.subscribeBatch.mock.calls[0][4];
  expect(choices?.[0]).toEqual({
    included_hashes: ['h-New A'],
    excluded_hashes: [],
  });
});

it('drops a reply sent before reopening the same feed when the new preview fails', async () => {
  let finishOld!: (rows: ReturnType<typeof torrent>[]) => void;
  api.analysisTorrents.mockReset();
  api.analysisTorrents
    .mockImplementationOnce(
      () =>
        new Promise<ReturnType<typeof torrent>[]>((resolve) => {
          finishOld = resolve;
        })
    )
    .mockRejectedValueOnce(new Error('temporary feed error'));
  await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
  wrapper!.getComponent(PopupStub).vm.$emit('update:show', false);
  await flushPromises();
  await (
    wrapper!.vm as unknown as { open: (id: number) => Promise<void> }
  ).open(rss.id);
  await flushPromises();
  expect(api.analysisTorrents.mock.calls).toEqual([
    [rss, '720'],
    [rss, '720'],
  ]);
  finishOld([torrent('ForeignExcluded', true)]);
  await flushPromises();
  expect(wrapper!.text()).not.toContain('ForeignExcluded');
  await wrapper!.find('button').trigger('click');
  await flushPromises();
  expect(api.subscribe.mock.calls[0].slice(4)).toEqual([[], []]);
});

describe('preview replies applied in request order', () => {
  type Rows = ReturnType<typeof torrent>[];
  function deferred() {
    let finish!: (rows: Rows) => void;
    let fail!: (error: Error) => void;
    const promise = new Promise<Rows>((resolve, reject) => {
      finish = resolve;
      fail = reject;
    });
    return { promise, resolve: finish, reject: fail };
  }

  function queuePreviews(...replies: Promise<Rows>[]) {
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(() => new Promise<Rows>(() => {}));
    replies.forEach((reply) => api.analysisTorrents.mockReturnValueOnce(reply));
  }

  async function editFilter(filter: string) {
    const form = wrapper!.getComponent(RuleStub);
    form.vm.$emit('update:rule', { ...form.props('rule'), filter: [filter] });
    await flushPromises();
  }

  // Changing the filter and back within the debounce sends a second request
  // with the same parameters as the one sent on open.
  async function openThenResendSameFilter() {
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await editFilter('1080');
    await editFilter('720');
    await waitDebounce();
    expect(api.analysisTorrents.mock.calls).toEqual([
      [rss, '720'],
      [rss, '720'],
    ]);
  }

  it('keeps an earlier reply for the current filter when a later request for it fails', async () => {
    const first = deferred();
    const second = deferred();
    queuePreviews(first.promise, second.promise);
    await openThenResendSameFilter();
    second.reject(new Error('temporary feed error'));
    await flushPromises();
    first.resolve([torrent('ep1', false), torrent('ep2', true)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep1');
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([
      ['h-ep1'],
      ['h-ep2'],
    ]);
  });

  it('keeps an earlier reply for the current filter while a later request for it is pending', async () => {
    const first = deferred();
    queuePreviews(first.promise);
    await openThenResendSameFilter();
    first.resolve([torrent('ep1', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep1');
    expect(wrapper!.getComponent(PopupStub).attributes('escape-close')).toBe(
      'true'
    );
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([['h-ep1'], []]);
  });

  it('shows a later request for the current filter when an earlier one fails', async () => {
    const first = deferred();
    queuePreviews(first.promise, Promise.resolve([torrent('ep', false)]));
    await openThenResendSameFilter();
    first.reject(new Error('temporary feed error'));
    await flushPromises();
    expect(wrapper!.text()).toContain('ep');
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([['h-ep'], []]);
  });

  it('keeps a manual exclusion when an older reply for the same filter arrives after it', async () => {
    const first = deferred();
    const second = deferred();
    queuePreviews(first.promise, second.promise);
    await openThenResendSameFilter();
    second.resolve([torrent('ep1', false)]);
    await flushPromises();
    await leaf('ep1').trigger('click');
    first.resolve([torrent('ep1', false)]);
    await flushPromises();
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([[], ['h-ep1']]);
  });

  it('shows a card-expand reload that returns after an earlier reload', async () => {
    const earlier = deferred();
    const later = deferred();
    let bCount = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (_feed, _filter, title) => {
      if (title !== 'B') return [torrent('a', false)];
      bCount++;
      if (bCount === 1) return [torrent('ep1', false)];
      return (bCount === 2 ? earlier : later).promise;
    });
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
    });
    for (let click = 0; click < 3; click++) {
      await leaf('rss.bangumi #2').trigger('click');
    }
    expect(bCount).toBe(3);
    earlier.resolve([torrent('ep1', false)]);
    await flushPromises();
    later.resolve([torrent('ep1', false), torrent('ep2', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep2');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    expect(api.subscribeBatch.mock.calls[0][4]?.[1]).toEqual({
      included_hashes: ['h-ep1', 'h-ep2'],
      excluded_hashes: [],
    });
  });

  it('shows the latest reply after the filter returns to an earlier value', async () => {
    const older = deferred();
    const current = deferred();
    queuePreviews(older.promise, new Promise<Rows>(() => {}), current.promise);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    for (const filter of ['1080', '720']) {
      await editFilter(filter);
      await waitDebounce();
    }
    expect(api.analysisTorrents.mock.calls.map((call) => call[1])).toEqual([
      '720',
      '1080',
      '720',
    ]);
    older.resolve([torrent('ep1', false)]);
    await flushPromises();
    current.resolve([torrent('ep1', false), torrent('ep2', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep2');
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([
      ['h-ep1', 'h-ep2'],
      [],
    ]);
  });

  async function excludeThenSubscribe(
    ...later: { resolve: (rows: Rows) => void }[]
  ) {
    await leaf('ep1').trigger('click');
    later.forEach((reply) => reply.resolve([torrent('ep1', false)]));
    await flushPromises();
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    return api.subscribe.mock.calls[0].slice(4);
  }

  it('keeps a manual exclusion when a retry for the same filter answers after it', async () => {
    const first = deferred();
    const retry = deferred();
    queuePreviews(first.promise, retry.promise);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await buttonNamed('rss.preview_retry')!.trigger('click');
    first.resolve([torrent('ep1', false)]);
    await flushPromises();
    expect(await excludeThenSubscribe(retry)).toEqual([[], ['h-ep1']]);
  });

  it('keeps a manual exclusion when several retries answer after it', async () => {
    const replies = [deferred(), deferred(), deferred(), deferred()];
    queuePreviews(...replies.map((reply) => reply.promise));
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    for (let click = 0; click < 3; click++) {
      await buttonNamed('rss.preview_retry')!.trigger('click');
    }
    replies[0].resolve([torrent('ep1', false)]);
    await flushPromises();
    expect(
      await excludeThenSubscribe(replies[3], replies[2], replies[1])
    ).toEqual([[], ['h-ep1']]);
  });

  it('keeps a manual exclusion when a resent request for the same filter answers after it', async () => {
    const first = deferred();
    const second = deferred();
    queuePreviews(first.promise, second.promise);
    await openThenResendSameFilter();
    first.resolve([torrent('ep1', false)]);
    await flushPromises();
    expect(await excludeThenSubscribe(second)).toEqual([[], ['h-ep1']]);
  });

  it('shows a card-expand reload sent after a manual exclusion and keeps the exclusion', async () => {
    let aCount = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (_feed, _filter, title) => {
      if (title !== 'A') return [torrent('b', false)];
      aCount++;
      return aCount === 1
        ? [torrent('Aone', false)]
        : [torrent('Aone', false), torrent('Anew', false)];
    });
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
    });
    await leaf('Aone').trigger('click');
    await leaf('rss.bangumi #1').trigger('click');
    await leaf('rss.bangumi #1').trigger('click');
    await flushPromises();
    expect(aCount).toBe(2);
    expect(wrapper!.text()).toContain('Anew');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    expect(api.subscribeBatch.mock.calls[0][4]?.[0]).toEqual({
      included_hashes: ['h-Anew'],
      excluded_hashes: ['h-Aone'],
    });
  });

  it('shows a reply for a filter edited back after a manual exclusion', async () => {
    const current = deferred();
    queuePreviews(
      Promise.resolve([torrent('ep1', false)]),
      new Promise<Rows>(() => {}),
      current.promise
    );
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await leaf('ep1').trigger('click');
    for (const filter of ['1080', '720']) {
      await editFilter(filter);
      await waitDebounce();
    }
    current.resolve([torrent('ep1', false), torrent('ep2', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep2');
  });

  it('does not carry a click to another hashless torrent with the same url', async () => {
    const hashless = (name: string) => ({
      ...torrent(name, false),
      url: 'https://t.test/same',
      hash: null,
    });
    let aCount = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (_feed, _filter, title) => {
      if (title !== 'A') return [torrent('b', false)];
      aCount++;
      return aCount === 1 ? [hashless('Aone')] : [hashless('Atwo')];
    });
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
    });
    await leaf('Aone').trigger('click');
    await leaf('rss.bangumi #1').trigger('click');
    await leaf('rss.bangumi #1').trigger('click');
    await flushPromises();
    expect(aCount).toBe(2);
    expect(wrapper!.text()).toContain('Atwo');
    expect(wrapper!.text()).not.toContain('rss.exclude (1)');
  });
});

describe('issue 13 review follow-ups', () => {
  async function reopen(data: BangumiAPI[], feed: RSS) {
    api.recreate.mockResolvedValue(data);
    api.rssGet.mockResolvedValue([feed]);
    await (wrapper!.vm as unknown as { open(id: number): Promise<void> }).open(
      feed.id
    );
    await flushPromises();
  }

  it('does not take a pending title when several pending bangumi share its season feed', async () => {
    const season =
      'https://mikanani.me/RSS/Bangumi?bangumiId=123&subgroupid=456';
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([]);
    await openRecreate({ data: [] });
    api.getPendingBangumi.mockResolvedValue(
      ['Stored A', 'Stored B'].map((official_title) =>
        bangumiApi({ official_title, rss_link: season, title_raw: '' })
      )
    );
    await reopen(
      [
        bangumiApi({
          title_raw: 'A',
          official_title: 'A',
          rss_link: season.replace('123', '999'),
        }),
        bangumiApi({ title_raw: 'B', official_title: 'B', rss_link: season }),
      ],
      { ...rss, aggregate: true }
    );
    const shown = wrapper!
      .findAll('[data-rule]')
      .map((rule) => [
        rule.attributes('data-official-title'),
        rule.attributes('data-readonly'),
      ]);
    expect(shown).toEqual([
      ['A', 'true'],
      ['B', 'true'],
    ]);
  });

  it('ignores a filter-edit debounce left over from the previous dialog', async () => {
    const next = { ...rss, id: 8, url: 'https://mikan.test/next' };
    let nextCalls = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (feed) => {
      if (feed.id !== next.id) return [torrent('old', false)];
      nextCalls++;
      return nextCalls === 1 ? [torrent('new', false)] : new Promise(() => {});
    });
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await waitDebounce();
    const form = wrapper!.getComponent(RuleStub);
    form.vm.$emit('update:rule', {
      ...form.props('rule'),
      filter: ['edited old'],
    });
    await flushPromises();
    wrapper!.getComponent(PopupStub).vm.$emit('update:show', false);
    await flushPromises();
    await reopen(
      [bangumiApi({ title_raw: 'New', rss_link: next.url, rss_id: next.id })],
      next
    );
    await leaf('new').trigger('click');
    await waitDebounce();
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(nextCalls).toBe(1);
    expect(api.subscribe.mock.calls.map((call) => call.slice(4))).toEqual([
      [[], ['h-new']],
    ]);
  });
});

describe('a failed preview for an edited filter (issue 13 item 17)', () => {
  it('drops the old preview, so subscribe sends no choices made for the old filter', async () => {
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockResolvedValueOnce([torrent('ep1', false), torrent('ep2', true)])
      .mockRejectedValueOnce(new Error('feed error'));
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await leaf('ep2').trigger('click');
    await editFilterOf(0, '1080');
    await waitDebounce();
    await flushPromises();
    expect(wrapper!.text()).not.toContain('ep1');
    expect(wrapper!.text()).toContain('rss.preview_failed');
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    expect(
      api.subscribe.mock.calls.map((call) => [call[0].filter, call[4], call[5]])
    ).toEqual([[['1080'], [], []]]);
  });

  it('reloads the failed preview from its retry button', async () => {
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockResolvedValueOnce([torrent('ep1', false)])
      .mockRejectedValueOnce(new Error('feed error'))
      .mockResolvedValueOnce([torrent('ep3', false), torrent('ep4', true)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await editFilterOf(0, '1080');
    await waitDebounce();
    await flushPromises();
    await buttonNamed('rss.preview_retry')!.trigger('click');
    await flushPromises();
    expect(api.analysisTorrents.mock.calls.map((call) => call[1])).toEqual([
      '720',
      '1080',
      '1080',
    ]);
    expect(wrapper!.text()).not.toContain('rss.preview_failed');
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(4)).toEqual([
      ['h-ep3'],
      ['h-ep4'],
    ]);
  });
});

describe('a preview that never answers', () => {
  type Rows = ReturnType<typeof torrent>[];
  const never = () => new Promise<Rows>(() => {});
  const popup = () => wrapper!.getComponent(PopupStub);
  const reopenWith = async (feed: RSS) => {
    await (wrapper!.vm as unknown as { open(id: number): Promise<void> }).open(
      feed.id
    );
    await flushPromises();
  };

  it('lets the user close the dialog and drops its reply after reopening', async () => {
    let finishOld!: (rows: Rows) => void;
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockImplementationOnce(
        () =>
          new Promise<Rows>((resolve) => {
            finishOld = resolve;
          })
      )
      .mockResolvedValueOnce([torrent('new', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    expect(popup().attributes('escape-close')).toBe('true');
    popup().vm.$emit('update:show', false);
    await flushPromises();
    expect(wrapper!.emitted('cancelled')).toEqual([[rss.id]]);
    await reopenWith(rss);
    finishOld([torrent('ForeignExcluded', true)]);
    await flushPromises();
    expect(wrapper!.text()).not.toContain('ForeignExcluded');
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls.map((call) => call.slice(4))).toEqual([
      [['h-new'], []],
    ]);
  });

  it('offers a retry and holds subscribe until a preview loads', async () => {
    api.analysisTorrents.mockReset();
    api.analysisTorrents
      .mockImplementationOnce(never)
      .mockResolvedValueOnce([torrent('ep1', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    const subscribe = buttonNamed('topbar.add.subscribe')!;
    await subscribe.trigger('click');
    await flushPromises();
    expect(api.subscribe).not.toHaveBeenCalled();
    expect(subscribe.attributes('loading')).toBe('true');
    await buttonNamed('rss.preview_retry')!.trigger('click');
    await flushPromises();
    expect(subscribe.attributes('loading')).toBe('false');
    await subscribe.trigger('click');
    await flushPromises();
    expect(api.analysisTorrents).toHaveBeenCalledTimes(2);
    expect(api.subscribe.mock.calls.map((call) => call.slice(4))).toEqual([
      [['h-ep1'], []],
    ]);
  });

  function batchWhereFirstPreviewOf(title: string, first: () => Promise<Rows>) {
    const calls: string[] = [];
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(
      async (_feed, _filter, titleRaw) => {
        calls.push(titleRaw ?? '');
        if (titleRaw === title && calls.filter((t) => t === title).length === 1)
          return first();
        return [torrent(`${titleRaw || 'Solo'}1`, false)];
      }
    );
    return calls;
  }

  it('lets the user retry or close a batch still waiting for a preview', async () => {
    const calls = batchWhereFirstPreviewOf('B', never);
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
      awaitOpen: false,
    });
    expect(wrapper!.text()).toContain('rss.parsing_torrents');
    expect(popup().attributes('escape-close')).toBe('true');
    await buttonNamed('rss.preview_retry')!.trigger('click');
    await flushPromises();
    expect(calls).toEqual(['A', 'B', 'B']);
    expect(wrapper!.text()).not.toContain('rss.parsing_torrents');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    expect(api.subscribeBatch.mock.calls[0][4]).toEqual([
      { included_hashes: ['h-A1'], excluded_hashes: [] },
      { included_hashes: ['h-B1'], excluded_hashes: [] },
    ]);
  });

  it('keeps a reopened dialog loading when the batch it replaced settles late', async () => {
    let finishOld!: (rows: Rows) => void;
    batchWhereFirstPreviewOf(
      'B',
      () =>
        new Promise<Rows>((resolve) => {
          finishOld = resolve;
        })
    );
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
      awaitOpen: false,
    });
    popup().vm.$emit('update:show', false);
    await flushPromises();
    expect(wrapper!.emitted('cancelled')).toEqual([[rss.id]]);
    let finishRecreate!: (data: BangumiAPI[]) => void;
    api.recreate.mockImplementationOnce(
      () =>
        new Promise<BangumiAPI[]>((resolve) => {
          finishRecreate = resolve;
        })
    );
    const next = { ...rss, id: 8, url: 'https://mikan.test/next' };
    api.rssGet.mockResolvedValue([next]);
    void (wrapper!.vm as unknown as { open(id: number): Promise<void> }).open(
      next.id
    );
    await flushPromises();
    finishOld([torrent('ForeignExcluded', true)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('rss.parsing_torrents');
    finishRecreate([
      bangumiApi({ title_raw: 'Next', rss_link: next.url, rss_id: next.id }),
    ]);
    await flushPromises();
    expect(wrapper!.text()).toContain('Solo1');
    expect(wrapper!.text()).not.toContain('ForeignExcluded');
  });

  it('drops rules parsed for a dialog closed before they arrived', async () => {
    const replies: ((data: BangumiAPI[]) => void)[] = [];
    const pendingParse = () =>
      new Promise<BangumiAPI[]>((resolve) => {
        replies.push(resolve);
      });
    api.recreate
      .mockImplementationOnce(pendingParse)
      .mockImplementationOnce(pendingParse);
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([torrent('Solo1', false)]);
    await openRecreate({ data: [], awaitOpen: false });
    expect(popup().attributes('escape-close')).toBe('true');
    popup().vm.$emit('update:show', false);
    await flushPromises();
    expect(wrapper!.emitted('cancelled')).toEqual([[rss.id]]);
    void (wrapper!.vm as unknown as { open(id: number): Promise<void> }).open(
      rss.id
    );
    await flushPromises();
    replies[0](
      ['Old A', 'Old B'].map((title_raw) => bangumiApi({ title_raw }))
    );
    await flushPromises();
    expect(wrapper!.text()).toContain('rss.parsing_torrents');
    expect(wrapper!.find('[data-rule="Old A"]').exists()).toBe(false);
    replies[1]([bangumiApi({ title_raw: 'Solo' })]);
    await flushPromises();
    expect(wrapper!.find('[data-rule="Solo"]').exists()).toBe(true);
    expect(api.analysisTorrents).toHaveBeenCalledTimes(1);
  });

  async function openWithPendingTitlesHeld() {
    let finishPending!: (pending: BangumiAPI[]) => void;
    api.getPendingBangumi.mockImplementationOnce(
      () =>
        new Promise<BangumiAPI[]>((resolve) => {
          finishPending = resolve;
        })
    );
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([torrent('Solo1', false)]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo' })],
      awaitOpen: false,
    });
    popup().vm.$emit('update:show', false);
    await flushPromises();
    return finishPending;
  }

  it('parses nothing for a dialog closed while its pending titles load', async () => {
    const finishPending = await openWithPendingTitlesHeld();
    finishPending([]);
    await flushPromises();
    expect(api.recreate).not.toHaveBeenCalled();
    expect(api.analysisTorrents).not.toHaveBeenCalled();
  });

  it('parses the reopened feed once when the pending titles of the closed dialog arrive late', async () => {
    const finishPending = await openWithPendingTitlesHeld();
    const next = { ...rss, id: 8, url: 'https://mikan.test/next' };
    api.rssGet.mockResolvedValue([next]);
    api.recreate.mockResolvedValue([
      bangumiApi({ title_raw: 'Next', rss_link: next.url, rss_id: next.id }),
    ]);
    await reopenWith(next);
    finishPending([]);
    await flushPromises();
    expect(api.recreate.mock.calls).toEqual([[next.id]]);
    expect(api.analysisTorrents).toHaveBeenCalledTimes(1);
  });
});

describe('a subscribe in flight', () => {
  const popup = () => wrapper!.getComponent(PopupStub);
  type Reply = Awaited<ReturnType<typeof apiDownload.subscribe>>;

  it('ignores more clicks and keeps the dialog open until it answers', async () => {
    let failFirst!: (error: Error) => void;
    api.subscribe.mockImplementationOnce(
      () =>
        new Promise<Reply>((_resolve, reject) => {
          failFirst = reject;
        })
    );
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    const subscribe = buttonNamed('topbar.add.subscribe')!;
    await subscribe.trigger('click');
    await subscribe.trigger('click');
    await flushPromises();
    expect(api.subscribe).toHaveBeenCalledTimes(1);
    expect(popup().attributes('escape-close')).toBe('false');
    failFirst(new Error('first request failed'));
    await flushPromises();
    expect(popup().attributes('escape-close')).toBe('true');
    expect(api.subscribe).toHaveBeenCalledTimes(1);
    await subscribe.trigger('click');
    await flushPromises();
    expect(api.subscribe).toHaveBeenCalledTimes(2);
    expect(wrapper!.emitted('subscribed')).toHaveLength(1);
    expect(wrapper!.emitted('cancelled')).toBeUndefined();
  });

  it('does not ask about deleting files again while one subscribe is in flight', async () => {
    api.subscribe.mockImplementationOnce(() => new Promise<Reply>(() => {}));
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo' })],
      autoDeleteOnCancel: false,
    });
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await buttonNamed('rss.delete_files_no')!.trigger('click');
    await flushPromises();
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    expect(buttonNamed('rss.delete_files_no')).toBeUndefined();
    expect(api.subscribe).toHaveBeenCalledTimes(1);
  });

  async function subscribeThenOpenAnother() {
    let finishOld!: (reply: Reply) => void;
    let failOld!: (error: Error) => void;
    api.subscribe.mockImplementationOnce(
      () =>
        new Promise<Reply>((resolve, reject) => {
          finishOld = resolve;
          failOld = reject;
        })
    );
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    const next = { ...rss, id: 8, url: 'https://mikan.test/next' };
    api.rssGet.mockResolvedValue([next]);
    api.recreate.mockResolvedValue([
      bangumiApi({ title_raw: 'Next', rss_link: next.url, rss_id: next.id }),
    ]);
    await (
      wrapper!.vm as unknown as { open: (id: number) => Promise<void> }
    ).open(next.id);
    await flushPromises();
    return { finishOld, failOld };
  }

  it('keeps a dialog opened while an older subscribe answers', async () => {
    const { finishOld } = await subscribeThenOpenAnother();
    finishOld({ msg_en: '', msg_zh: '' });
    await flushPromises();
    expect(popup().props('show')).toBe(true);
    expect(wrapper!.find('[data-rule="Next"]').exists()).toBe(true);
    expect(wrapper!.emitted('subscribed')).toEqual([[rss.id]]);
  });

  it('finishes opening a batch when the dialog is unmounted while its previews load', async () => {
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(() => new Promise<never>(() => {}));
    api.rssGet.mockResolvedValue([rss]);
    api.getPendingBangumi.mockResolvedValue([]);
    await openRecreate({
      data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })),
      awaitOpen: false,
    });
    const opening = (
      wrapper!.vm as unknown as { open: (id: number) => Promise<void> }
    ).open(rss.id);
    await flushPromises();
    wrapper!.unmount();
    wrapper = null;
    let finished = false;
    opening.then(() => {
      finished = true;
    });
    await flushPromises();
    expect(finished).toBe(true);
  });

  it('keeps the close lock of a new subscribe when an older one fails', async () => {
    const { failOld } = await subscribeThenOpenAnother();
    api.subscribe.mockImplementationOnce(() => new Promise<Reply>(() => {}));
    await buttonNamed('topbar.add.subscribe')!.trigger('click');
    await flushPromises();
    failOld(new Error('old subscribe failed'));
    await flushPromises();
    expect(popup().attributes('escape-close')).toBe('false');
  });

  it('parses nothing after the dialog is unmounted while its pending titles load', async () => {
    let finishPending!: (pending: BangumiAPI[]) => void;
    api.getPendingBangumi.mockImplementationOnce(
      () =>
        new Promise<BangumiAPI[]>((resolve) => {
          finishPending = resolve;
        })
    );
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo' })],
      awaitOpen: false,
    });
    wrapper!.unmount();
    wrapper = null;
    finishPending([]);
    await flushPromises();
    expect(api.recreate).not.toHaveBeenCalled();
  });
});
