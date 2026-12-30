// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { defineComponent, h } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeFile,
  makeOverview,
  makeStep,
  makeStop,
  makeStoppedRestore,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  InboxLeftover,
  LedgerAttention,
  LedgerDecision,
  WaitingAttempt,
  WaitingOp,
} from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(async () => []),
    answer: vi.fn(),
    confirmFiles: vi.fn(),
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
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

const api = vi.mocked(apiLedger);

async function opened(
  waiting: Partial<LedgerAttention>,
  leftovers: InboxLeftover[] = [],
  tab = 'attention'
) {
  api.overview.mockResolvedValue({ ...makeOverview([]), leftovers });
  api.attention.mockResolvedValue(makeAttention(waiting));
  const wrapper = mount(LedgerCenter, {
    attachTo: document.body,
    global: {
      plugins: [useMyI18n().i18n],
      stubs: { AbPopup: PopupStub },
    },
  });
  await flushPromises();
  await wrapper.get(`[data-testid="tab-${tab}"]`).trigger('click');
  const at = (id: string) => wrapper.get(`[data-testid="${id}"]`);
  return {
    wrapper,
    at,
    async press(id: string) {
      await at(id).trigger('click');
      await flushPromises();
    },
  };
}

function answers(reply: Partial<LedgerDecision>) {
  api.answer.mockResolvedValue({
    results: [{ ...makeDecision(reply), http_status: 200 }],
    summary: {} as never,
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  document.body.innerHTML = '';
});

/** A deletion of a card's files PikPak did not carry out. */
function stoppedDeletion(error_code: string): WaitingOp {
  return {
    ...makeStoppedRestore(4, 0),
    op_id: 70,
    purpose: 'purge',
    legacy_swap_id: null,
    slots: [],
    error_code,
    stop: makeStop(1),
    steps: [
      makeStep(1, {
        action: 'trash',
        state: error_code === 'write_unconfirmed' ? 'sent' : 'failed',
        from_parent_id: 'SEASON',
        to_placement: 'trash',
        file: makeFile({ name: 'Show S01E03.mkv', source_rel_path: '' }),
      }),
    ],
    actions: ['retry', 'discard'],
  };
}

describe('a stopped deletion of a card’s files', () => {
  it.each(['write_refused', 'write_unconfirmed'])(
    'can be given up (%s), and the result says where each file stays',
    async (code) => {
      const page = await opened({ ops: [stoppedDeletion(code)] });
      expect(page.at('op-discard').text()).toBe('放弃删除，留下剩余文件');
      expect(page.at('op-give-up').text()).toContain('卡片不能修改');
      expect(page.at('op-70').text()).not.toMatch(/这一集先停住|请让这些文件/);
      expect(page.at('op-files').text()).toMatch(
        /季文件夹正式位置.*仍在送出时的文件夹（季文件夹正式位置）/
      );

      await page.press('op-discard');
      await page.press('ledger-batch-apply');
      expect(page.wrapper.text()).toContain('还没进回收站的文件留在原处');
      answers({
        action: 'discard',
        op_id: 70,
        left: [
          { name: 'E03.mkv', folder: '/番/S1', read: true, may_go: false },
          { name: 'E04.mkv', folder: '/番/S1', read: false, may_go: true },
          { name: 'E05.mkv', folder: null, read: false, may_go: false },
        ],
      });
      api.attention.mockResolvedValue(makeAttention());
      await page.press('ledger-confirm-send');

      expect(api.answer).toHaveBeenCalledWith([
        { kind: 'op', id: 70, action: 'discard' },
      ]);
      const said = page.at('ledger-results').text();
      expect(said).toContain('归你处理的文件：3 个');
      expect(said).toContain('E03.mkv：在 /番/S1。');
      expect(said).toContain('E04.mkv：最后看到在 /番/S1');
      expect(said).toContain('之后仍可能把它丢进回收站');
      expect(said).toContain('E05.mkv：PikPak 没有显示它在哪里');
    }
  );
});

describe('a deletion whose end the database did not save', () => {
  const LEFT = [
    { name: 'E03.mkv', folder: '/番/S1', read: true, may_go: false },
  ];

  async function given(reply: Partial<LedgerDecision>) {
    const page = await opened({ ops: [stoppedDeletion('ledger_write_lost')] });
    await page.press('op-discard');
    await page.press('ledger-batch-apply');
    answers({ op_id: 70, ...reply });
    await page.press('ledger-confirm-send');
    return page.at('ledger-results').text();
  }

  it('is not said to have ended', async () => {
    const said = await given({
      action: 'discard',
      result: 'needs_owner',
      status: false,
      code: 'ledger_write_lost',
      left: LEFT,
    });
    expect(said).toContain('不算完成');
    expect(said).not.toContain('这次删除已结束');
  });

  it('names what stays once a retry ends it', async () => {
    const said = await given({ action: 'retry', result: 'done', left: LEFT });
    expect(said).toContain('这次删除已结束');
    expect(said).toContain('E03.mkv：在 /番/S1。');
  });
});

describe('a request whose answer was lost', () => {
  it.each(['zh-CN', 'en'] as const)(
    'is said to be sent, never accepted (%s)',
    (lang) => {
      const { ledger } = JSON.parse(
        readFileSync(resolve(process.cwd(), `src/i18n/${lang}.json`), 'utf8')
      );
      const { purge_body, take_back_body } = ledger.unconfirmed;
      for (const said of [purge_body, take_back_body]) {
        expect(said).not.toMatch(/accepted|接受/);
        expect(said).toMatch(/was sent|已经送出/);
      }
    }
  );
});

/** A reject of a waiting release PikPak did not carry out. */
function stoppedReject(error_code: string): WaitingOp {
  const op = stoppedDeletion(error_code);
  return {
    ...op,
    op_id: 71,
    purpose: 'reject',
    attempt_id: 40,
    slots: [4],
    steps: op.steps.map((step) => ({
      ...step,
      from_parent_id: 'DOWNLOAD',
      file: makeFile({
        name: 'Show - 03 [2160p].mkv',
        source_rel_path: '',
        placement: 'inbox',
        seen_parent_id: 'DOWNLOAD',
      }),
    })),
  };
}

describe('a stopped reject of a version', () => {
  it.each(['write_refused', 'write_unconfirmed'])(
    'can be given up (%s), and the version stays rejected',
    async (code) => {
      const page = await opened({ ops: [stoppedReject(code)] });
      expect(page.at('op-discard').text()).toBe('放弃删除，留下剩余文件');
      expect(page.at('op-give-up').text()).toContain('归你自己处理');
      expect(page.at('op-71').text()).not.toMatch(/这一集先停住|请让这些文件/);

      await page.press('op-discard');
      await page.press('ledger-batch-apply');
      expect(page.wrapper.text()).toContain('这个版本仍算不要的，不会再问你');
      answers({
        action: 'discard',
        op_id: 71,
        left: [
          {
            name: 'Show - 03 [2160p].mkv',
            folder: '/inbox/a/40',
            read: true,
            may_go: code === 'write_unconfirmed',
          },
        ],
      });
      api.attention.mockResolvedValue(makeAttention());
      await page.press('ledger-confirm-send');

      expect(api.answer).toHaveBeenCalledWith([
        { kind: 'op', id: 71, action: 'discard' },
      ]);
      const said = page.at('ledger-results').text();
      expect(said).toContain('放弃删除，留下剩余文件');
      expect(said).toContain('Show - 03 [2160p].mkv：在 /inbox/a/40。');
      expect(said.includes('之后仍可能把它丢进回收站')).toBe(
        code === 'write_unconfirmed'
      );
    }
  );
});

/** A download without a file list whose card was deleted, ended in PikPak. */
function unproven(): WaitingAttempt {
  return {
    attempt_id: 41,
    torrent_id: null,
    torrent_name: 'pack',
    bangumi_id: null,
    state: 'inventorying',
    unwanted: true,
    problem: 'manifest_missing',
    message: '',
    duplicate_unverified: false,
    missing: [],
    foreign: [],
    downloading: [],
    lost: [],
    confirmable: true,
    assigned_episode: null,
    candidates: {
      fingerprint: 'fp-41',
      count: 1,
      total_size: 700,
      files: [{ path: 'pack/owner.mkv', size: 700 }],
    },
    next_check_at: null,
    created_at: null,
    files: [],
    actions: ['confirm_files', 'recheck', 'abandon'],
    expected_files: [],
    seen_files: [],
    checks_stopped: false,
  };
}

describe('a removed download whose files nothing proves its own', () => {
  it('asks before it trashes them, and says that they are in the trash', async () => {
    const page = await opened({ attempts: [unproven()] });
    expect(page.at('unwanted').text()).toContain('下载已经结束，但无法证明');
    expect(page.at('unwanted').text()).not.toContain('没有自己结束');
    expect(page.at('unwanted-hint').text()).toContain('丢进回收站');
    expect(page.at('attempt-41').text()).toContain('pack/owner.mkv');
    api.confirmFiles.mockResolvedValue(
      makeDecision({ action: 'confirm_files', trashed: 1 })
    );

    expect(page.at('attempt-confirm_files').text()).toBe(
      '这 1 个文件都是它的，丢进回收站'
    );
    await page.press('attempt-confirm_files');
    expect(page.at('asking').text()).toContain('会丢进 PikPak 的回收站');
    expect(api.confirmFiles).not.toHaveBeenCalled();
    await page.press('attempt-confirm_files');

    expect(api.confirmFiles).toHaveBeenCalledWith(41, 'fp-41');
    expect(page.at('item-reply').text()).toContain('1 个文件已丢进回收站。');
  });

  it.each([
    ['still_downloading', 'refused', 'PikPak 还在下载它'],
    ['task_unlisted', 'waiting', '还不能确认它停了没有'],
  ] as const)(
    'says why it was not given up (%s)',
    async (code, result, why) => {
      const page = await opened({ attempts: [unproven()] });
      answers({ action: 'abandon', result, code, status: false, op_id: null });
      await page.press('attempt-abandon');
      await page.press('ledger-batch-apply');
      await page.press('ledger-confirm-send');

      expect(page.at('ledger-results').text()).toContain(why);
    }
  );
});

it('says that giving a download up did not trash a file the owner moved', async () => {
  const page = await opened({ attempts: [unproven()] });
  answers({
    action: 'abandon',
    result: 'needs_owner',
    code: 'not_trashed',
    not_trashed: 1,
  });
  await page.press('attempt-abandon');
  await page.press('ledger-batch-apply');
  await page.press('ledger-confirm-send');

  expect(page.at('ledger-results').text()).toContain('有 1 个没有丢进回收站');
});

it('never says an inbox file it did not trash is gone', async () => {
  const page = await opened(
    {},
    [
      {
        attempt_id: 40,
        file_id: 'L1',
        name: 'E03.mkv',
        size: 1200,
        folder: '/inbox/a/40',
        show: 'Show',
        season: null,
        release: 'Show - 03',
        episode: null,
        seen_at: null,
        held: false,
        yours: false,
        given_up: false,
        can_trash: true,
      },
    ],
    'shelf'
  );
  answers({
    action: 'trash',
    result: 'needs_owner',
    code: 'not_trashed',
    not_trashed: 1,
  });
  await page.press('leftover-trash');
  await page.press('leftover-confirm-send');

  const said = page.at('leftover-40').text();
  expect(said).toContain('有 1 个没有丢进回收站');
  expect(said).not.toContain('没有丢任何文件');
});

it('lists an inbox file whose deletion was given up as the owner’s', async () => {
  const page = await opened(
    {},
    [
      {
        attempt_id: 40,
        file_id: 'L2',
        name: 'E03.mkv',
        size: 1200,
        folder: '/inbox/a/40',
        show: 'Show',
        season: null,
        release: 'Show - 03',
        episode: null,
        seen_at: null,
        held: false,
        yours: true,
        given_up: true,
        can_trash: false,
      },
    ],
    'shelf'
  );
  const card = page.at('leftover-40');
  expect(card.text()).toContain('/inbox/a/40');
  expect(card.text()).toContain('你放弃了对它的删除');
  expect(card.find('[data-testid="leftover-trash"]').exists()).toBe(false);
});
