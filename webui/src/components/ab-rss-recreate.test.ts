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
  apiRSS: { get: vi.fn(), getPendingBangumi: vi.fn(), recreate: vi.fn() },
}));
vi.mock('@/api/download', () => ({
  apiDownload: { analysisTorrents: vi.fn(), subscribe: vi.fn(), subscribeBatch: vi.fn() },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), info: vi.fn() };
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
        ? h('section', { 'data-popup': props.title, 'data-css': props.css }, slots.default?.())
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
    return () => h('button', { onClick: () => emit('click') }, slots.default?.());
  },
});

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
  return { name, url: `https://t.test/${name}`, homepage: '', filter, hash: `h-${name}` };
}

let wrapper: VueWrapper | null = null;

async function openRecreate({
  data,
  pending = [],
  autoDeleteOnCancel = true,
}: {
  data: BangumiAPI[];
  pending?: BangumiAPI[];
  autoDeleteOnCancel?: boolean;
}) {
  api.rssGet.mockResolvedValue([rss]);
  api.getPendingBangumi.mockResolvedValue(pending);
  api.recreate.mockResolvedValue(data);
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
      mocks: { $t: (key: string, args?: { count: number }) => (args ? `${key}:${args.count}` : key) },
    },
  });
  await (wrapper.vm as unknown as { open: (id: number) => Promise<void> }).open(rss.id);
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

beforeEach(() => {
  vi.clearAllMocks();
  api.subscribe.mockResolvedValue({ msg_en: '', msg_zh: '' });
  api.subscribeBatch.mockResolvedValue({ msg_en: '', msg_zh: '' });
});

afterEach(async () => {
  wrapper?.unmount();
  wrapper = null;
  await waitDebounce();
});

describe('ab-rss-recreate with one bangumi', () => {
  it('previews the feed without title_raw and subscribes through /rss/subscribe', async () => {
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false), torrent('ep2', true)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo', official_title: 'Solo Title' })] });
    await waitDebounce();

    expect(api.analysisTorrents.mock.calls).toEqual([
      [rss, '720'],
      [rss, '720'],
    ]);
    expect(wrapper!.find('[data-css]').attributes('data-css')).toBe('max-w-1000');
    expect(wrapper!.find('[data-rule="Solo"]').attributes('data-readonly')).toBe('false');
    expect(wrapper!.text()).not.toContain('rss.found_bangumi_count');
    expect(wrapper!.text()).toContain('rss.keep (1)');
    expect(wrapper!.text()).toContain('rss.exclude (1)');

    await leaf('ep1').trigger('click');
    await wrapper!.find('button').trigger('click');
    await flushPromises();

    expect(api.subscribeBatch).not.toHaveBeenCalled();
    expect(api.subscribe).toHaveBeenCalledTimes(1);
    const [rule, sentRss, deleteFiles, included, excluded] = api.subscribe.mock.calls[0];
    expect(rule).toMatchObject({ title_raw: 'Solo', official_title: 'Solo Title', filter: ['720'], rss_link: [rss.url] });
    expect([sentRss, deleteFiles, included, excluded]).toEqual([rss, false, [], ['h-ep1', 'h-ep2']]);
    expect(api.message.success).toHaveBeenCalledWith('notify.update_success');
    expect(api.getAll).toHaveBeenCalledTimes(1);
    expect(wrapper!.emitted('subscribed')).toHaveLength(1);
  });

  it('takes the first pending official title and makes it read-only', async () => {
    api.analysisTorrents.mockResolvedValue([]);
    await openRecreate({
      data: [bangumiApi({ title_raw: 'Solo', official_title: 'Parsed' })],
      pending: [bangumiApi({ title_raw: 'Other', official_title: 'Pending Title' })],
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
      partial_data: { raw_title: 'Raw', group: 'G', season: 2, resolution: '1080p', subtitle: null },
    });
    api.analysisTorrents.mockClear();
    await (wrapper!.vm as unknown as { open: (id: number) => Promise<void> }).open(rss.id);
    await flushPromises();
    expect(wrapper!.text()).toContain('rss.manual_input.parsing_failed_title');
    expect(wrapper!.text()).toContain('Could not parse');
    expect(wrapper!.find('[data-rule="Raw"]').exists()).toBe(true);
    expect(api.analysisTorrents.mock.calls[0]).toEqual([rss, '']);
  });

  it('asks whether to delete files when not auto-deleting', async () => {
    api.analysisTorrents.mockResolvedValue([torrent('ep1', false)]);
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })], autoDeleteOnCancel: false });

    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe).not.toHaveBeenCalled();
    const yes = wrapper!.findAll('button').find((b) => b.text() === 'rss.delete_files_yes');
    await yes!.trigger('click');
    await flushPromises();

    expect(api.subscribe.mock.calls[0].slice(1)).toEqual([rss, true, ['h-ep1'], []]);
  });
});

describe('ab-rss-recreate with several bangumi', () => {
  const seasonUrl = 'https://mikan.test/season-b';
  const data = [
    bangumiApi({ title_raw: 'A', official_title: 'Title A' }),
    bangumiApi({ title_raw: 'B', official_title: '', filter: '720,简', rss_link: seasonUrl }),
  ];

  function previewFor(_: RSS, __: string, titleRaw?: string) {
    return Promise.resolve(
      titleRaw === 'A' ? [torrent('a1', false), torrent('a2', true)] : [torrent('b1', true)]
    );
  }

  it('previews each rule from its own feed and subscribes through /rss/subscribe/batch', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({
      data,
      pending: [bangumiApi({ title_raw: '', official_title: 'Pending B', rss_link: seasonUrl })],
    });
    await waitDebounce();

    const season = { ...rss, url: seasonUrl };
    expect(api.analysisTorrents.mock.calls).toEqual([
      [rss, '720', 'A'],
      [season, '720,简'],
      [rss, '720', 'A'],
      [season, '720,简'],
    ]);
    expect(wrapper!.find('[data-css]').attributes('data-css')).toBe('max-w-1000');
    expect(wrapper!.text()).toContain('rss.found_bangumi_count:2');
    expect(wrapper!.text()).toContain('rss.will_subscribe_count:2');
    expect(wrapper!.text()).toContain('Title A');
    expect(wrapper!.text()).toContain('Pending B');
    expect(wrapper!.text()).toContain('rss.needs_review_badge');
    const ruleA = wrapper!.find('[data-rule="A"]');
    expect(ruleA.attributes('data-official-title')).toBe('Title A');
    expect(ruleA.attributes('data-readonly')).toBe('true');
    expect(wrapper!.find('[data-rule="B"]').attributes('data-official-title')).toBe('Pending B');

    expect(isShown('a1')).toBe(true);
    expect(isShown('b1')).toBe(false);

    await leaf('b1').trigger('click');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(api.subscribe).not.toHaveBeenCalled();
    expect(api.subscribeBatch).toHaveBeenCalledTimes(1);
    const [list, sentRss, deleteFiles, selections] = api.subscribeBatch.mock.calls[0];
    expect(list.map((b: BangumiRule) => [b.title_raw, b.official_title, b.filter])).toEqual([
      ['A', 'Title A', ['720']],
      ['B', 'Pending B', ['720', '简']],
    ]);
    expect([sentRss, deleteFiles, selections]).toEqual([
      rss,
      false,
      [
        { included_hashes: ['h-a1'], excluded_hashes: ['h-a2'] },
        { included_hashes: ['h-b1'], excluded_hashes: [] },
      ],
    ]);
    expect(api.message.success).toHaveBeenCalledWith('rss.subscribe_success_count');
  });

  it('matches each pending bangumi by its season feed, as the pending API returns no title_raw', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({
      data,
      pending: [
        bangumiApi({ title_raw: '', official_title: 'Stored Feed', rss_link: rss.url }),
        bangumiApi({ title_raw: '', official_title: 'Stored B', rss_link: seasonUrl }),
      ],
    });

    expect(wrapper!.find('[data-rule="A"]').attributes('data-official-title')).toBe('Title A');
    expect(wrapper!.find('[data-rule="B"]').attributes('data-official-title')).toBe('Stored B');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    const sent = api.subscribeBatch.mock.calls[0][0].map((b: BangumiRule) => b.official_title);
    expect(sent).toEqual(['Title A', 'Stored B']);
  });

  it('expands one card at a time and reloads its preview on expand', async () => {
    api.analysisTorrents.mockImplementation(previewFor);
    await openRecreate({ data });
    await waitDebounce();
    api.analysisTorrents.mockClear();

    await wrapper!.findAll('div').find((d) => d.element.children.length === 0 && d.text() === 'rss.bangumi #2')!.trigger('click');
    await flushPromises();
    expect(isShown('b1')).toBe(true);
    expect(isShown('a1')).toBe(false);
    expect(api.analysisTorrents.mock.calls).toEqual([[{ ...rss, url: seasonUrl }, '720,简']]);
  });
});

it('keeps the new batch selections when a previous single preview arrives late', async () => {
  let finishOld!: (rows: ReturnType<typeof torrent>[]) => void;
  api.analysisTorrents.mockImplementationOnce(
    () => new Promise<ReturnType<typeof torrent>[]>((resolve) => { finishOld = resolve; })
  );
  api.analysisTorrents.mockImplementation(async (_rss, _filter, raw) => [torrent(raw || 'Old', false)]);
  await openRecreate({data: [bangumiApi({title_raw: 'Old'})]});
  await waitDebounce();
  const popup = wrapper!.getComponent(PopupStub);
  popup.vm.$emit('update:show', false);
  await flushPromises();
  const nextRss = {...rss, id: 8, url: 'https://mikan.test/next'};
  api.rssGet.mockResolvedValue([nextRss]);
  api.recreate.mockResolvedValue(['New A','New B'].map(title_raw => bangumiApi({title_raw, rss_link: nextRss.url, rss_id: nextRss.id})));
  await (wrapper!.vm as unknown as {open: (id:number)=>Promise<void>}).open(nextRss.id);
  await waitDebounce();
  finishOld([torrent('ForeignExcluded', true)]);
  await flushPromises();
  await wrapper!.findAll('button').at(-1)!.trigger('click');
  await flushPromises();
  const choices = api.subscribeBatch.mock.calls[0][3];
  expect(choices?.[0]).toEqual({included_hashes:['h-New A'],excluded_hashes:[]});
});

it('keeps the first preview when its identical duplicate fails', async () => {
  let settle!: (rows: ReturnType<typeof torrent>[]) => void;
  api.analysisTorrents.mockImplementationOnce(
    () => new Promise<ReturnType<typeof torrent>[]>((resolve) => { settle = resolve; })
  );
  api.analysisTorrents.mockRejectedValueOnce(new Error('temporary feed error'));
  await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
  await waitDebounce();
  await flushPromises();
  settle([torrent('ep1', false), torrent('ep2', true)]);
  await flushPromises();
  expect(wrapper!.text()).toContain('ep1');
  await wrapper!.find('button').trigger('click');
  await flushPromises();
  expect(api.subscribe.mock.calls[0].slice(3)).toEqual([['h-ep1'], ['h-ep2']]);
});

it('keeps the first preview while its identical duplicate is pending', async () => {
  let finishFirst!: (rows: ReturnType<typeof torrent>[]) => void;
  api.analysisTorrents.mockImplementationOnce(
    () => new Promise<ReturnType<typeof torrent>[]>((resolve) => { finishFirst = resolve; })
  );
  api.analysisTorrents.mockImplementationOnce(() => new Promise<ReturnType<typeof torrent>[]>(() => {}));
  await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
  await waitDebounce();
  finishFirst([torrent('ep1', false)]);
  await flushPromises();
  expect(wrapper!.text()).toContain('ep1');
  expect(wrapper!.getComponent(PopupStub).attributes('escape-close')).toBe('true');
  await wrapper!.find('button').trigger('click');
  await flushPromises();
  expect(api.subscribe.mock.calls[0].slice(3)).toEqual([['h-ep1'], []]);
});

it('shows the identical duplicate preview when the first request fails', async () => {
  let failFirst!: (error: Error) => void;
  api.analysisTorrents.mockImplementationOnce(
    () => new Promise<ReturnType<typeof torrent>[]>((_resolve, reject) => { failFirst = reject; })
  );
  api.analysisTorrents.mockResolvedValueOnce([torrent('ep', false)]);
  await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
  await waitDebounce();
  failFirst(new Error('temporary feed error'));
  await flushPromises();
  expect(wrapper!.text()).toContain('ep');
  await wrapper!.find('button').trigger('click');
  await flushPromises();
  expect(api.subscribe.mock.calls[0].slice(3)).toEqual([['h-ep'], []]);
});

it('keeps a manual exclusion when an older identical preview arrives after it', async () => {
  type Rows = ReturnType<typeof torrent>[];
  let finishFirst!: (rows: Rows) => void;
  let finishSecond!: (rows: Rows) => void;
  api.analysisTorrents.mockReset();
  api.analysisTorrents
    .mockReturnValueOnce(new Promise<Rows>((resolve) => { finishFirst = resolve; }))
    .mockReturnValueOnce(new Promise<Rows>((resolve) => { finishSecond = resolve; }));
  await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
  await waitDebounce();
  finishSecond([torrent('ep1', false)]);
  await flushPromises();
  await leaf('ep1').trigger('click');
  finishFirst([torrent('ep1', false)]);
  await flushPromises();
  await wrapper!.find('button').trigger('click');
  await flushPromises();
  expect(api.subscribe.mock.calls[0].slice(3)).toEqual([[], ['h-ep1']]);
});

describe('preview replies applied in request order', () => {
  type Rows = ReturnType<typeof torrent>[];
  function pendingRows() {
    let finish!: (rows: Rows) => void;
    const promise = new Promise<Rows>((resolve) => { finish = resolve; });
    return { resolve: finish, promise };
  }

  it('shows a card-expand reload that returns after the automatic preview', async () => {
    const automatic = pendingRows();
    const expanded = pendingRows();
    let bCount = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (_feed, _filter, title) => {
      if (title !== 'B') return [torrent('a', false)];
      bCount++;
      if (bCount === 1) return [torrent('ep1', false)];
      return (bCount === 2 ? automatic : expanded).promise;
    });
    await openRecreate({ data: ['A', 'B'].map((title_raw) => bangumiApi({ title_raw })) });
    await waitDebounce();
    await leaf('rss.bangumi #2').trigger('click');
    automatic.resolve([torrent('ep1', false)]);
    await flushPromises();
    expanded.resolve([torrent('ep1', false), torrent('ep2', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep2');
    await wrapper!.findAll('button').at(-1)!.trigger('click');
    await flushPromises();
    expect(api.subscribeBatch.mock.calls[0][3]?.[1]).toEqual({
      included_hashes: ['h-ep1', 'h-ep2'],
      excluded_hashes: [],
    });
  });

  it('shows the latest reply after the filter returns to an earlier value', async () => {
    const older = pendingRows();
    const current = pendingRows();
    let count720 = 0;
    api.analysisTorrents.mockReset();
    api.analysisTorrents.mockImplementation(async (_feed, filter) => {
      if (filter !== '720') return new Promise<Rows>(() => {});
      count720++;
      if (count720 === 1) return [torrent('ep1', false)];
      return (count720 === 2 ? older : current).promise;
    });
    await openRecreate({ data: [bangumiApi({ title_raw: 'Solo' })] });
    await waitDebounce();
    const form = wrapper!.getComponent(RuleStub);
    for (const filter of ['1080', '720']) {
      form.vm.$emit('update:rule', { ...form.props('rule'), filter: [filter] });
      await waitDebounce();
    }
    older.resolve([torrent('ep1', false)]);
    await flushPromises();
    current.resolve([torrent('ep1', false), torrent('ep2', false)]);
    await flushPromises();
    expect(wrapper!.text()).toContain('ep2');
    await wrapper!.find('button').trigger('click');
    await flushPromises();
    expect(api.subscribe.mock.calls[0].slice(3)).toEqual([['h-ep1', 'h-ep2'], []]);
  });
});
