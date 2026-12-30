// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { type VueWrapper, flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeLedgerMember,
  makeLostPackEpisode,
  makeOldPackEpisode,
  makePack,
  makePackEpisode,
  makePackFiles,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMessage } from '@/hooks/useMessage';
import { useMyI18n } from '@/hooks/useMyI18n';
import { formatFileSize } from '@/utils/episode-versions';
import type {
  BatchReply,
  InboxLeftover,
  LedgerDecision,
  LedgerPack,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(),
    decide: vi.fn(),
    answer: vi.fn(),
    auditLegacy: vi.fn(),
  },
}));
vi.mock('@/api/episode-versions', () => ({
  apiEpisodeVersions: {
    listConflicts: vi.fn(async () => []),
    listRenameConflicts: vi.fn(async () => []),
    listLeftFiles: vi.fn(async () => []),
    listSwaps: vi.fn(async () => []),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});

const PopupStub = defineComponent({
  props: { show: Boolean, title: String },
  setup(props, { slots }) {
    return () =>
      props.show
        ? h('section', [h('h1', props.title), slots.default?.()])
        : null;
  },
});

const api = vi.mocked(apiLedger);

/** The overview holds these packs and, for each episode, its waiting video. */
function serve(packs: LedgerPack[], leftovers: InboxLeftover[] = []) {
  const episodes = packs
    .flatMap((p) => p.episodes)
    .filter((e) => e.state === 'waiting')
    .map((e) =>
      makeEpisode(e.slot_id!, {
        awaiting: [makeLedgerMember(e.member_id!, { in_pack: true })],
      })
    );
  api.overview.mockResolvedValue({
    inbox_path: '/Bangumi-dev-inbox',
    ledger_enabled: true,
    waiting_count: packs.filter((p) => p.status === 'waiting').length,
    shows: [
      {
        series_id: 1,
        season: 1,
        title: '迷宫饭',
        bangumi_ids: [1],
        waiting_count: episodes.length,
        episodes,
      },
    ],
    collections: packs,
    leftovers,
  });
  api.attention.mockResolvedValue(makeAttention());
  api.legacySwaps.mockResolvedValue([]);
}

function answered(...replies: LedgerDecision[]): BatchReply {
  return {
    results: replies.map((r) => ({ ...r, http_status: 200 })),
    summary: {} as BatchReply['summary'],
  };
}

async function open(tab?: 'attention' | 'shelf') {
  const wrapper: VueWrapper = mount(LedgerCenter, {
    attachTo: document.body,
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbPopup: PopupStub },
    },
  });
  await flushPromises();
  if (tab) await click(wrapper, `tab-${tab}`);
  return wrapper;
}

async function click(wrapper: VueWrapper, testid: string) {
  await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
  await flushPromises();
}

async function send(wrapper: VueWrapper) {
  await click(wrapper, 'ledger-batch-apply');
  await click(wrapper, 'ledger-confirm-send');
}

const text = (wrapper: VueWrapper, testid: string) =>
  wrapper.get(`[data-testid="${testid}"]`).text();

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  api.auditLegacy.mockResolvedValue(makeDecision({ action: 'legacy_audit' }));
  api.answer.mockResolvedValue(
    answered(
      makeDecision({ action: 'pack_drop', slot_id: null, member_id: null })
    )
  );
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('a waiting pack', () => {
  it('is one card, not one card per episode', async () => {
    serve([makePack()]);
    const wrapper = await open();

    expect(wrapper.findAll('article.lg-pack')).toHaveLength(1);
    expect(wrapper.find('[data-testid^="awaiting-"]').exists()).toBe(false);
    expect(text(wrapper, 'pack-9')).toContain('第 1～3 集的合集');
  });

  it('counts one pack in the bar and how many episodes change', async () => {
    serve([makePack()]);
    const wrapper = await open();

    await wrapper.get('[data-testid="pack-tick-E02"]').setValue(true);
    await click(wrapper, 'pack_replace');

    const bar = text(wrapper, 'ledger-batch-bar');
    expect(bar).toContain('已选 1 包');
    expect(bar).toContain('换 1 集、保留 2 集');
  });

  it('lists the files it binds and the episodes it skips before sending', async () => {
    const unbound = { bound: false } as const;
    const episodes = [
      makePackEpisode(1, {
        current: { ...makePackEpisode(1).current!, ...unbound },
        bind: {
          member_id: 101,
          file_id: 'F1',
          name: '旧的 01.mp4',
          size: 100,
          fingerprint: 'fp1',
        },
      }),
      makePackEpisode(2, {
        current: { ...makePackEpisode(2).current!, ...unbound },
        bind_skip: 'ambiguous',
      }),
      makePackEpisode(3),
    ];
    serve([makePack({ episodes })]);
    const wrapper = await open();

    await click(wrapper, 'pack_replace');
    await click(wrapper, 'ledger-batch-apply');
    const confirm = text(wrapper, 'ledger-confirm');
    expect(confirm).toContain('旧的 01.mp4');
    expect(text(wrapper, 'confirm-skip')).toContain('这一集名下不止一个视频');
    expect(wrapper.find('h1').text()).toBe('确认取代 2 集');

    await click(wrapper, 'ledger-confirm-send');
    expect(api.answer).toHaveBeenCalledWith([
      {
        kind: 'pack',
        id: 9,
        action: 'pack_replace',
        attempt_id: 40,
        files: [],
        episodes: [
          {
            slot_id: 1,
            member_id: 501,
            shown_slot_version: 2,
            bind: { member_id: 101, file_id: 'F1', fingerprint: 'fp1' },
          },
          { slot_id: 2, member_id: 502, shown_slot_version: 2 },
          { slot_id: 3, member_id: 503, shown_slot_version: 2 },
        ],
      },
    ]);
  });

  it('counts, confirms and sends one list: every unused file of this download, none kept before', async () => {
    const episodes = [1, 2, 3].map((n) => makePackEpisode(n));
    const files = makePackFiles(episodes);
    const kept = files.map((f) => ({
      ...f,
      id: `K${f.id}`,
      goes: false,
      spare: false,
    }));
    const cut = { ...files[1], id: 'CUT', size: 50_000_000, goes: false };
    serve([makePack({ episodes, inbox: [...kept, ...files, cut] })]);
    const wrapper = await open();

    await wrapper.get('[data-testid="pack-tick-E01"]').setValue(true);
    const size = formatFileSize(272_000_000);
    expect(text(wrapper, 'pack-9')).toContain(
      `没用到的 3 个文件丢进回收站（${size}）`
    );
    await click(wrapper, 'pack_replace');
    await click(wrapper, 'ledger-batch-apply');
    expect(text(wrapper, 'confirm-trashed')).toContain(
      `3 个文件（${size}）丢进回收站`
    );
    expect(text(wrapper, 'confirm-stays')).toContain('3 个文件');

    await click(wrapper, 'ledger-confirm-send');
    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({
        action: 'pack_replace',
        files: ['F502', 'F503', 'CUT'],
      }),
    ]);
  });

  it('reads the folders it has not looked at when a replace is picked', async () => {
    const episodes = [
      makePackEpisode(1, {
        current: { ...makePackEpisode(1).current!, bound: false },
        bind_skip: 'not_audited',
        standing: 'unsure',
      }),
      makePackEpisode(2),
    ];
    serve([makePack({ episodes })]);
    const wrapper = await open();

    await click(wrapper, 'pack_replace');

    expect(api.auditLegacy).toHaveBeenCalledExactlyOnceWith(1);
  });

  describe('that filled an episode and was downloaded again', () => {
    /** Two downloads: E03 plays the first one's, a copy of it waits. */
    function filledTwice() {
      const episodes = [
        makePackEpisode(1),
        makePackEpisode(2),
        makePackEpisode(3, {
          state: 'official',
          replaceable: false,
          current: { ...makePackEpisode(3).current!, from_pack: true },
        }),
      ];
      const newest = makePackFiles(episodes).map((f, i) => ({
        ...f,
        size: [100_000_000, 120_000_000, 150_000_000][i],
      }));
      const first = newest
        .slice(0, 2)
        .map((f) => ({ ...f, id: `K${f.id}`, goes: false, spare: false }));
      return makePack({ episodes, inbox: [...first, ...newest] });
    }
    const said = (n: number, bytes: number) =>
      `没用到的 ${n} 个文件丢进回收站（${formatFileSize(bytes)}）`;
    const trashLabel = (wrapper: VueWrapper) =>
      wrapper
        .get('[data-testid="pack-trash"]')
        .element.closest('label')!
        .textContent!.trim();

    it('counts on the card the files the ticks leave unused', async () => {
      serve([filledTwice()]);
      const wrapper = await open();
      const tick = (key: string, on: boolean) =>
        wrapper.get(`[data-testid="pack-tick-${key}"]`).setValue(on);
      expect(trashLabel(wrapper)).toBe(said(5, 590_000_000));

      await tick('E01', true);
      expect(trashLabel(wrapper)).toBe(said(2, 270_000_000));
      await tick('E02', true);
      expect(trashLabel(wrapper)).toBe(said(1, 150_000_000));
      await tick('E01', false);
      await tick('E02', false);
      expect(trashLabel(wrapper)).toBe(said(5, 590_000_000));
    });

    it('says on the replace button how many episodes it takes', async () => {
      serve([filledTwice()]);
      const wrapper = await open();
      expect(text(wrapper, 'pack_replace')).toBe('其他 2 集也取代');
      await wrapper.get('[data-testid="pack-tick-E01"]').setValue(true);
      expect(text(wrapper, 'pack_replace')).toBe('取代勾选的 1 集');
      await wrapper.get('[data-testid="pack-tick-E01"]').setValue(false);
      expect(text(wrapper, 'pack_replace')).toBe('其他 2 集也取代');
    });

    it.each([
      {
        name: 'a replace of the ticked episode',
        ticks: ['E01'],
        action: 'pack_replace',
        files: ['F502', 'F503'],
        bytes: 270_000_000,
      },
      {
        name: 'a replace of every episode',
        ticks: [],
        action: 'pack_replace',
        files: ['F503'],
        bytes: 150_000_000,
      },
      {
        name: 'keeping the rest, which takes no ticks',
        ticks: ['E01'],
        action: 'pack_drop',
        files: ['KF501', 'KF502', 'F501', 'F502', 'F503'],
        bytes: 590_000_000,
      },
    ])(
      'counts, confirms and sends one list: $name',
      async ({ ticks, action, files, bytes }) => {
        serve([filledTwice()]);
        const wrapper = await open();
        for (const key of ticks) {
          await wrapper.get(`[data-testid="pack-tick-${key}"]`).setValue(true);
        }
        await click(wrapper, action);
        expect(trashLabel(wrapper)).toBe(said(files.length, bytes));

        await click(wrapper, 'ledger-batch-apply');
        const confirm = text(wrapper, 'ledger-confirm');
        expect(confirm).toContain(
          `${files.length} 个文件（${formatFileSize(bytes)}）丢进回收站`
        );
        await click(wrapper, 'ledger-confirm-send');
        expect(api.answer).toHaveBeenCalledWith([
          expect.objectContaining({ action, files }),
        ]);
      }
    );
  });

  it('asks only about the rest when missing episodes were filled', async () => {
    const filled = makePackEpisode(3, {
      state: 'official',
      replaceable: false,
      member_id: null,
      current: { ...makePackEpisode(3).current!, from_pack: true },
    });
    serve([
      makePack({
        episodes: [makePackEpisode(1), makePackEpisode(2), filled],
      }),
    ]);
    const wrapper = await open();

    const card = text(wrapper, 'pack-9');
    expect(card).toContain('第 3 集已用合集补上，其他 2 集要换吗？');
    await click(wrapper, 'pack_drop');
    await send(wrapper);
    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({
        action: 'pack_drop',
        files: ['F501', 'F502'],
      }),
    ]);
  });
});

describe('a pack PikPak cut short', () => {
  function short(overrides: Partial<LedgerPack> = {}) {
    return makePack({
      status: 'incomplete',
      answers: ['pack_drop', 'pack_redownload'],
      attempt_state: 'inventorying',
      received: 1,
      promised: 3,
      episodes: [1, 2, 3].map((n) =>
        makePackEpisode(n, {
          state: 'none',
          replaceable: false,
          member_id: null,
          received: n === 2,
          guessed: n === 2,
        })
      ),
      inbox: [
        {
          id: 'H1',
          name: 'aaaa',
          size: 178_104_299,
          slot_id: null,
          goes: false,
          spare: false,
        },
      ],
      ...overrides,
    });
  }

  it('says what arrived, that nothing is lost, and drops with the trash ticked', async () => {
    serve([short()]);
    const wrapper = await open('attention');

    const card = text(wrapper, 'pack-9');
    expect(card).toContain('PikPak 只给了 1／3 个文件');
    expect(card).toContain('不会少任何一集');
    expect(card).toContain('算作第 2 集');
    const box = wrapper.get<HTMLInputElement>('[data-testid="pack-trash"]');
    expect(box.element.checked).toBe(true);
    await box.setValue(false);
    await click(wrapper, 'pack_drop');
    await send(wrapper);

    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({
        action: 'pack_drop',
        files: null,
        episodes: [],
      }),
    ]);
    expect(text(wrapper, 'result-pack:9')).toContain('现有 3 集没有变动');
  });

  it('suggests downloading again when an episode would stay missing', async () => {
    const episodes = short().episodes;
    episodes[0] = { ...episodes[0], current: null, standing: 'none' };
    serve([short({ episodes })]);
    const wrapper = await open('attention');

    const card = text(wrapper, 'pack-9');
    expect(card).toContain('第 1 集还没有正式视频');
    const buttons = wrapper
      .get('[data-testid="pack-9"]')
      .findAll('button')
      .map((b) => b.attributes('data-testid'));
    expect(buttons.indexOf('pack_redownload')).toBeLessThan(
      buttons.indexOf('pack_drop')
    );
  });

  it('says PikPak refused the send, and whether the owner has to ask again', async () => {
    const history = [1, 2].map((number) => ({
      number,
      attempt_id: 39 + number,
      state: 'failed',
      sent_at: null,
      received: number === 1 ? 1 : 0,
      promised: 3,
      refused: number === 2,
    }));
    serve([short({ refused: 'owner', received: 0, history })]);
    const wrapper = await open('attention');

    const card = text(wrapper, 'pack-9');
    expect(card).toContain('PikPak 拒绝接收');
    expect(card).toContain('不会自动再送');
    expect(card).not.toContain('PikPak 只给了');
    expect(card).not.toContain('晚点再试一次');
    expect(card).toContain('第 1 次');
    expect(card).toContain('拿到 1／3 个文件');
    expect(card).toContain('第 2 次');

    serve([short({ refused: 'auto', received: 0 })]);
    await click(wrapper, 'ledger-refresh');

    expect(text(wrapper, 'pack-9')).toContain('会自动再送一次');
    expect(text(wrapper, 'pack-9')).not.toContain('不会自动再送');
  });

  it.each([
    {
      how: 'PikPak refused some',
      reply: {
        result: 'needs_owner',
        code: 'trash_stopped',
        stopped: 2,
      },
      said: ['没有把 2 个文件丢进回收站', '需要处理'],
      never: '现有 3 集没有变动',
    },
    {
      how: 'some are on their way',
      reply: { result: 'done', code: null, trashed: 1, leaving: 2 },
      said: ['1 个文件已丢进回收站', '还有 2 个文件正在丢进回收站'],
      never: '留在原处',
    },
    {
      how: 'another operation moves its files',
      reply: { result: 'conflict', code: 'op_in_flight', status: false },
      said: ['还在移动或删除这包的文件', '什么都没有改'],
      never: '这一集',
    },
  ] as const)('says how far the trash got: $how', async (c) => {
    serve([short()]);
    api.answer.mockResolvedValue(
      answered(
        makeDecision({
          action: 'pack_drop',
          slot_id: null,
          member_id: null,
          ...c.reply,
        })
      )
    );
    const wrapper = await open('attention');

    await click(wrapper, 'pack_drop');
    await send(wrapper);

    const result = text(wrapper, 'result-pack:9');
    for (const words of c.said) expect(result).toContain(words);
    expect(result).not.toContain(c.never);
  });

  it('lets the owner keep the files of one of several stopped packs', async () => {
    serve([short(), short({ torrent_id: 8, attempt_id: 41 })]);
    const wrapper = await open('attention');
    const card = wrapper.get('[data-testid="pack-9"]');
    const boxes = card.findAll<HTMLInputElement>('[data-testid="pack-trash"]');
    expect(boxes).toHaveLength(1);
    expect(boxes[0].element.closest('details')).toBeNull();
    expect(boxes[0].element.checked).toBe(true);

    await boxes[0].setValue(false);
    await click(wrapper, 'bulk-drop-packs');
    await click(wrapper, 'ledger-batch-apply');
    expect(text(wrapper, 'confirm-pack:9')).toContain('1 个文件留着不动');
    expect(text(wrapper, 'confirm-pack:8')).toContain('丢进回收站');
    await click(wrapper, 'ledger-confirm-send');

    expect(api.answer.mock.calls[0][0]).toEqual([
      expect.objectContaining({ id: 9, action: 'pack_drop', files: null }),
      expect.objectContaining({ id: 8, action: 'pack_drop', files: ['H1'] }),
    ]);
  });

  it('tells several stopped packs apart without opening them', async () => {
    const names = ['[A] 迷宫饭 01-03 [AVC]', '[A] 迷宫饭 01-03 [HEVC]'];
    serve([
      short({ torrent_name: names[0] }),
      short({ torrent_id: 8, attempt_id: 41, torrent_name: names[1] }),
    ]);
    const wrapper = await open('attention');

    ['pack-9', 'pack-8'].forEach((id, i) => {
      const card = wrapper.get(`[data-testid="${id}"]`);
      card.findAll('details').forEach((folded) => folded.element.remove());
      expect(card.text()).toContain(names[i]);
      expect(card.text()).not.toContain(names[1 - i]);
    });
  });

  it('says when a counted file did not go to the trash', async () => {
    serve([short()]);
    api.answer.mockResolvedValue(
      answered(
        makeDecision({
          status: false,
          action: 'pack_drop',
          result: 'needs_owner',
          code: 'not_trashed',
          slot_id: null,
          member_id: null,
          trashed: 2,
          not_trashed: 1,
        })
      )
    );
    const wrapper = await open('attention');

    await click(wrapper, 'pack_drop');
    await send(wrapper);

    const result = text(wrapper, 'result-pack:9');
    expect(result).toContain('这包已放弃');
    expect(result).toContain('有 1 个没有丢进回收站');
    expect(result).toContain('2 个文件已丢进回收站');
    expect(result).not.toContain('没列在确认框里');
  });

  it.each(['trash_stopped', 'not_trashed', 'files_left'])(
    'says every fact of an answer, whichever its code names (%s)',
    async (code) => {
      serve([short()]);
      api.answer.mockResolvedValue(
        answered(
          makeDecision({
            status: false,
            action: 'pack_drop',
            result: 'needs_owner',
            code,
            slot_id: null,
            member_id: null,
            stopped: 2,
            not_trashed: 3,
            uncounted: 4,
            folders_left: 5,
          })
        )
      );
      const wrapper = await open('attention');

      await click(wrapper, 'pack_drop');
      await send(wrapper);

      const result = text(wrapper, 'result-pack:9');
      expect(result).toContain('没有把 2 个文件丢进回收站');
      expect(result).toContain('有 3 个没有丢进回收站');
      expect(result).toContain('还有 4 个文件没列在确认框里');
      expect(result).toContain('有 5 个下载文件夹没有动');
    }
  );

  it.each([false, true])(
    'offers nothing while an operation holds its files (compact: %s)',
    async (compact) => {
      const busy = short({ answers: [], busy: true });
      serve(
        compact ? [busy, short({ torrent_id: 8, attempt_id: 41 })] : [busy]
      );
      const wrapper = await open('attention');

      const card = wrapper.get('[data-testid="pack-9"]');
      for (const id of ['pack_drop', 'pack_redownload', 'pack-trash']) {
        expect(card.find(`[data-testid="${id}"]`).exists()).toBe(false);
      }
      expect(card.text()).toContain('「需要处理」');
      expect(wrapper.find('[data-testid="bulk-drop-packs"]').exists()).toBe(
        false
      );
    }
  );

  it('shows a pack queued again as queued, whatever became of the download before', async () => {
    serve([
      short({
        status: 'downloading',
        answers: [],
        attempt_state: 'complete',
        queued: true,
      }),
    ]);
    const wrapper = await open('attention');

    expect(text(wrapper, 'pack-running')).toContain('已排队');
    expect(text(wrapper, 'pack-9')).toContain('重新下载');
  });

  it('lets the owner skip the trash when no file is seen to go', async () => {
    serve([short({ inbox: [], received: 0 })]);
    const wrapper = await open('attention');

    await wrapper.get('[data-testid="pack-trash"]').setValue(false);
    await click(wrapper, 'pack_drop');
    await send(wrapper);

    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({ action: 'pack_drop', files: null }),
    ]);
  });

  it('answers two packs that lose no episode together', async () => {
    serve([short(), short({ torrent_id: 8, attempt_id: 41 })]);
    const wrapper = await open('attention');

    await click(wrapper, 'bulk-drop-packs');
    expect(text(wrapper, 'ledger-batch-bar')).toContain('不要合集 2');
    await send(wrapper);

    expect(api.answer.mock.calls[0][0]).toEqual([
      expect.objectContaining({ id: 9, action: 'pack_drop' }),
      expect.objectContaining({ id: 8, action: 'pack_drop' }),
    ]);
  });
});

describe('an episode whose video in use is not found', () => {
  const PROMISES = [
    '都已有正式视频',
    '都有正式视频',
    '不会少',
    '照常播放',
    '集数都齐',
  ];
  function promisesNothing(said: string) {
    for (const promise of PROMISES) expect(said).not.toContain(promise);
  }
  const episodes = () => [
    makeOldPackEpisode(1, null),
    makeLostPackEpisode(2),
    makeOldPackEpisode(3, null),
  ];
  /** A waiting pack as the server sends it: the file of E02 is held. */
  function lostPack(overrides: Partial<LedgerPack> = {}) {
    const [e01, e02, e03] = overrides.episodes ?? episodes();
    return makePack({
      episodes: [e01, e02, e03],
      inbox: makePackFiles([e01, e03]),
      held: makePackFiles([e02]),
      ...overrides,
    });
  }
  const trashLabel = (wrapper: VueWrapper) =>
    wrapper
      .get('[data-testid="pack-trash"]')
      .element.closest('label')!
      .textContent!.trim();
  /** Named, kept in the inbox, and where it can be used from. */
  function keepsE02(said: string) {
    expect(said).toContain('第 2 集找不到现有视频');
    expect(said).toContain('改名');
    expect(said).toContain('第 2 集的合集文件会留在收件匣');
    expect(said).toContain('「版本架」');
    expect(said).toContain('「用这支补上」');
  }

  it('is not promised, and giving the whole pack up keeps its file', async () => {
    serve([lostPack()]);
    const wrapper = await open();

    const card = text(wrapper, 'pack-9');
    promisesNothing(card);
    keepsE02(card);
    expect(card).not.toContain('建议');
    expect(text(wrapper, 'pack-episode-E02')).toContain('找不到');
    expect(trashLabel(wrapper)).toContain('2 个文件');

    await click(wrapper, 'pack_drop');
    await click(wrapper, 'ledger-batch-apply');
    const confirm = text(wrapper, 'ledger-confirm');
    keepsE02(confirm);
    expect(confirm).toContain('2 个文件');
    expect(confirm).toContain('1 个文件留着不动');
    expect(confirm).not.toContain('3 集不变');
    await click(wrapper, 'ledger-confirm-send');

    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({
        action: 'pack_drop',
        files: ['F501', 'F503'],
      }),
    ]);
    const result = text(wrapper, 'result-pack:9');
    expect(result).not.toContain('3 集没有变动');
    expect(result).toContain('第 2 集的合集文件会留在收件匣');
  });

  it('keeps its pack out of the answer for packs that lose no episode', async () => {
    const found = [1, 2, 3].map((n) => makeOldPackEpisode(n, null));
    serve([lostPack(), lostPack({ torrent_id: 8, attempt_id: 41 })]);
    const wrapper = await open();
    expect(wrapper.find('[data-testid="bulk-drop-packs"]').exists()).toBe(
      false
    );

    serve([
      lostPack(),
      makePack({ torrent_id: 7, attempt_id: 42, episodes: found }),
      makePack({ torrent_id: 8, attempt_id: 41, episodes: found }),
    ]);
    await click(wrapper, 'ledger-refresh');
    expect(text(wrapper, 'bulk-drop-packs')).toContain('现有集数都齐的 2 包');
    await click(wrapper, 'bulk-drop-packs');
    await send(wrapper);
    expect(api.answer.mock.calls[0][0].map((item) => item.id)).toEqual([7, 8]);
  });

  it.each([
    { name: 'one ticked', ticks: ['E01'], slots: [1], files: ['F503'] },
    { name: 'every episode', ticks: [], slots: [1, 3], files: [] },
  ])(
    'is left out of a replace, its file kept: $name',
    async ({ ticks, slots, files }) => {
      serve([lostPack()]);
      const wrapper = await open();
      expect(wrapper.find('[data-testid="pack-tick-E02"]').exists()).toBe(
        false
      );
      for (const key of ticks) {
        await wrapper.get(`[data-testid="pack-tick-${key}"]`).setValue(true);
        expect(text(wrapper, 'pack-9')).toContain('没用到的 1 个文件');
      }
      await click(wrapper, 'pack_replace');
      await click(wrapper, 'ledger-batch-apply');

      expect(wrapper.find('h1').text()).toBe(`确认取代 ${slots.length} 集`);
      keepsE02(text(wrapper, 'confirm-lost'));
      expect(text(wrapper, 'confirm-stays')).toContain('1 个文件');
      expect(wrapper.find('[data-testid="confirm-trashed"]').exists()).toBe(
        files.length > 0
      );
      await click(wrapper, 'ledger-confirm-send');
      const [sent] = api.answer.mock.calls[0][0];
      expect(sent).toMatchObject({ action: 'pack_replace', files });
      expect('episodes' in sent && sent.episodes.map((e) => e.slot_id)).toEqual(
        slots
      );
    }
  );

  it('is still not found on the card once the pack replaced the others', async () => {
    const own = (n: number) =>
      makePackEpisode(n, {
        state: 'official',
        replaceable: false,
        member_id: null,
        current: { ...makePackEpisode(n).current!, from_pack: true },
      });
    serve([
      lostPack({
        episodes: [own(1), episodes()[1], own(3)],
        answers: ['pack_drop'],
      }),
    ]);
    const wrapper = await open();

    const card = text(wrapper, 'pack-9');
    promisesNothing(card);
    keepsE02(card);
    expect(card).not.toContain('保留现有');
    expect(card).not.toContain('也取代');
    expect(wrapper.find('[data-testid="pack-trash"]').exists()).toBe(false);
    await click(wrapper, 'pack_drop');
    await click(wrapper, 'ledger-batch-apply');
    keepsE02(text(wrapper, 'ledger-confirm'));
    await click(wrapper, 'ledger-confirm-send');
    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({ action: 'pack_drop', files: [] }),
    ]);
  });

  it('is not taken for filled when the pack itself played it before the ledger', async () => {
    const own = [1, 2, 3].map((n) => {
      const old =
        n === 2 ? makeLostPackEpisode(n) : makeOldPackEpisode(n, null);
      return {
        ...old,
        bind: null,
        current: { ...old.current!, from_pack: true },
      };
    });
    serve([lostPack({ episodes: own })]);
    const wrapper = await open();

    const card = text(wrapper, 'pack-9');
    promisesNothing(card);
    keepsE02(card);
    expect(card).not.toContain('第 1～3 集已用合集补上');
    await click(wrapper, 'pack_drop');
    await send(wrapper);
    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({ files: ['F501', 'F503'] }),
    ]);
  });

  it('keeps the file a stopped pack got of it, and suggests downloading again', async () => {
    const file = (n: number) => ({
      id: `H${n}`,
      name: `${n}.mkv`,
      size: 100,
      slot_id: n,
      goes: false,
      spare: false,
    });
    const none = {
      state: 'none',
      replaceable: false,
      member_id: null,
    } as const;
    serve([
      makePack({
        status: 'incomplete',
        answers: ['pack_drop', 'pack_redownload'],
        received: 2,
        episodes: [
          makeOldPackEpisode(1, null, none),
          makeLostPackEpisode(2, none),
          makeOldPackEpisode(3, null, { ...none, received: false }),
        ],
        inbox: [file(1)],
        held: [file(2)],
      }),
    ]);
    const wrapper = await open('attention');

    const card = text(wrapper, 'pack-9');
    promisesNothing(card);
    expect(card).toContain('第 2 集找不到现有视频');
    // No release of it waits, so the shelf would have nothing to offer.
    expect(card).not.toContain('用这支补上');
    expect(card).toContain('1 个文件丢进回收站');
    const buttons = wrapper
      .get('[data-testid="pack-9"]')
      .findAll('button')
      .map((b) => b.attributes('data-testid'));
    expect(buttons.indexOf('pack_redownload')).toBeLessThan(
      buttons.indexOf('pack_drop')
    );
    await click(wrapper, 'pack_drop');
    await click(wrapper, 'ledger-batch-apply');
    const confirm = text(wrapper, 'ledger-confirm');
    expect(confirm).toContain('第 2 集找不到现有视频');
    expect(confirm).toContain('1 个文件留着不动');
    expect(confirm).not.toContain('用这支补上');
    await click(wrapper, 'ledger-confirm-send');
    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({ action: 'pack_drop', files: ['H1'] }),
    ]);
  });

  describe('is told from one nobody looked at and one that was found', () => {
    const stopped = (
      skip: string | null,
      standing: 'unsure' | 'found',
      id = 9
    ) =>
      makePack({
        torrent_id: id,
        status: 'incomplete',
        answers: ['pack_drop', 'pack_redownload'],
        received: 1,
        episodes: [1, 2, 3].map((n) =>
          makeOldPackEpisode(n, skip, {
            state: 'none',
            standing,
            replaceable: false,
            member_id: null,
          })
        ),
        inbox: [],
      });

    it.each(['not_audited', 'read_failed', 'season_folder_missing'])(
      'promises nothing while the folder is not read (%s)',
      async (skip) => {
        serve([stopped(skip, 'unsure')]);
        const wrapper = await open('attention');
        const card = text(wrapper, 'pack-9');
        promisesNothing(card);
        expect(card).toContain('还没确认视频还在不在');
        expect(card).not.toContain('找不到现有视频，');
        await click(wrapper, 'pack_drop');
        await click(wrapper, 'ledger-batch-apply');
        const confirm = text(wrapper, 'ledger-confirm');
        expect(confirm).toContain('还没确认视频还在不在');
        expect(confirm).not.toContain('3 集不变');
        await click(wrapper, 'ledger-confirm-send');
        expect(text(wrapper, 'result-pack:9')).not.toContain('3 集没有变动');

        serve([stopped(skip, 'unsure'), stopped(skip, 'unsure', 8)]);
        await click(wrapper, 'ledger-refresh');
        promisesNothing(text(wrapper, 'ledger-center'));
        await click(wrapper, 'bulk-drop-packs');
        expect(text(wrapper, 'ledger-batch-bar')).toContain('不要合集 2');
      }
    );

    it.each([null, 'ambiguous', 'size_mismatch'])(
      'promises what a look found (%s)',
      async (skip) => {
        serve([stopped(skip, 'found')]);
        const wrapper = await open('attention');
        const card = text(wrapper, 'pack-9');
        expect(card).toContain('第 1～3 集都已有正式视频。');
        expect(card).toContain('不会少任何一集');
        expect(card).toContain('现有 3 集照常播放');
        await click(wrapper, 'pack_drop');
        await click(wrapper, 'ledger-batch-apply');
        expect(text(wrapper, 'ledger-confirm')).toContain('现有 3 集不变');
      }
    );
  });
});

describe('a dropped pack', () => {
  it('can be downloaded again from the shelf', async () => {
    serve([
      makePack({
        status: 'unwanted',
        answers: ['pack_redownload'],
        excluded_at: '2026-12-25T05:05:00',
        episodes: [makePackEpisode(1), makePackEpisode(2)].map((e) => ({
          ...e,
          state: 'rejected' as const,
          replaceable: false,
        })),
      }),
    ]);
    const wrapper = await open('shelf');

    expect(text(wrapper, 'unwanted-9')).toContain('不会再自动抓');
    await click(wrapper, 'pack_redownload');
    await send(wrapper);

    expect(api.answer).toHaveBeenCalledWith([
      expect.objectContaining({ action: 'pack_redownload', attempt_id: 40 }),
    ]);
  });

  it('is not offered again while its deletion is unfinished', async () => {
    serve([
      makePack({
        status: 'unwanted',
        answers: [],
        busy: true,
        excluded_at: '2026-12-25T05:05:00',
      }),
    ]);
    const wrapper = await open('shelf');

    const card = wrapper.get('[data-testid="unwanted-9"]');
    expect(card.find('button').exists()).toBe(false);
    expect(card.text()).toContain('「需要处理」');
  });
});

describe('what given-up downloads left in the inbox', () => {
  function leftover(overrides: Partial<InboxLeftover> = {}): InboxLeftover {
    return {
      attempt_id: 40,
      file_id: 'L2',
      name: '迷宫饭 - 02.mkv',
      size: 1200,
      folder: '/Bangumi-dev-inbox/a/40/迷宫饭 01-03',
      show: '迷宫饭',
      season: 1,
      release: '[字幕组] 迷宫饭 01-03',
      episode: '第 2 集',
      seen_at: '2026-12-25T05:05:00',
      held: false,
      yours: false,
      given_up: false,
      can_trash: true,
      ...overrides,
    };
  }
  const mine = leftover({
    file_id: 'M1',
    name: 'my-episode.mkv',
    episode: null,
    seen_at: null,
    yours: true,
    can_trash: false,
  });

  it('is on the shelf with where it was last seen, though no pack is', async () => {
    serve([], [leftover({ held: true }), mine]);
    const wrapper = await open('shelf');

    expect(wrapper.find('[data-testid="ledger-empty"]').exists()).toBe(false);
    expect(text(wrapper, 'tab-shelf')).toContain('1');
    const card = text(wrapper, 'leftover-40');
    for (const words of [
      '迷宫饭 - 02.mkv',
      '第 2 集',
      '/Bangumi-dev-inbox/a/40/迷宫饭 01-03',
      '最后看到',
      '可能是唯一一份',
      'my-episode.mkv',
    ]) {
      expect(card).toContain(words);
    }
    // Only the download's own file can be trashed from here.
    expect(wrapper.findAll('[data-testid="leftover-trash"]')).toHaveLength(1);
  });

  it('trashes the one chosen file only after a warning that it may be the only copy', async () => {
    serve([], [leftover({ held: true }), leftover({ file_id: 'L3' }), mine]);
    api.answer.mockResolvedValue(
      answered(makeDecision({ action: 'trash', trashed: 1 }))
    );
    const wrapper = await open('shelf');

    await wrapper.findAll('[data-testid="leftover-trash"]')[0].trigger('click');
    await flushPromises();
    expect(api.answer).not.toHaveBeenCalled();
    expect(text(wrapper, 'leftover-confirm')).toContain('可能是唯一一份');
    serve([], [mine]);
    await click(wrapper, 'leftover-confirm-send');

    expect(api.answer).toHaveBeenCalledWith([
      { kind: 'leftover', id: 40, action: 'trash', files: ['L2'] },
    ]);
    expect(useMessage().success).toHaveBeenCalledWith('1 个文件已丢进回收站。');
    expect(text(wrapper, 'inbox-leftovers')).not.toContain('迷宫饭 - 02.mkv');
  });

  it('trashes every file of a download but the ones that are not its own', async () => {
    serve([], [leftover(), leftover({ file_id: 'L3' }), mine]);
    api.answer.mockResolvedValue(
      answered(makeDecision({ action: 'trash', trashed: 1, leaving: 1 }))
    );
    const wrapper = await open('shelf');

    await click(wrapper, 'leftover-trash-all');
    await click(wrapper, 'leftover-confirm-send');

    expect(api.answer.mock.calls[0][0]).toEqual([
      { kind: 'leftover', id: 40, action: 'trash', files: ['L2', 'L3'] },
    ]);
    expect(useMessage().success).toHaveBeenCalledWith(
      expect.stringContaining('还有 1 个文件正在丢进回收站')
    );
  });

  it('says on its card why nothing was trashed', async () => {
    serve([], [leftover()]);
    api.answer.mockResolvedValue(
      answered(
        makeDecision({
          status: false,
          action: 'trash',
          result: 'refused',
          code: 'folder_untouchable',
        })
      )
    );
    const wrapper = await open('shelf');

    await click(wrapper, 'leftover-trash');
    await click(wrapper, 'leftover-confirm-send');

    expect(text(wrapper, 'leftover-40')).toContain('这次什么都没有丢');
    expect(useMessage().success).not.toHaveBeenCalled();
  });

  it('is found by its show or its release', async () => {
    serve([], [leftover(), leftover({ attempt_id: 41, show: '葬送的芙莉莲' })]);
    const wrapper = await open('shelf');

    await wrapper.get('[data-testid="ledger-search"]').setValue('芙莉莲');

    expect(wrapper.find('[data-testid="leftover-41"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="leftover-40"]').exists()).toBe(false);
  });
});

describe('a pick on a pack', () => {
  it('is let go when another download of it started', async () => {
    serve([makePack()]);
    const wrapper = await open();
    await click(wrapper, 'pack_replace');

    serve([makePack({ attempt_id: 41 })]);
    await click(wrapper, 'ledger-refresh');

    expect(wrapper.find('[data-testid="ledger-batch-bar"]').exists()).toBe(
      false
    );
    expect(text(wrapper, 'dropped')).toContain('1');
  });
});
