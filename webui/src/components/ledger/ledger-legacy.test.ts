// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import {
  makeAttention,
  makeDecision,
  makeEpisode,
  makeFile,
  makeOverview,
} from './ledger.fixtures';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import { useLedgerStore } from '@/store/ledger';
import type { LedgerEpisode, LegacyAudit, LegacyCandidate } from '#/ledger';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;

vi.mock('@/api/ledger', () => ({
  apiLedger: {
    overview: vi.fn(),
    attention: vi.fn(),
    legacySwaps: vi.fn(async () => []),
    decide: vi.fn(),
    auditLegacy: vi.fn(),
    bindLegacy: vi.fn(),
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

function candidate(
  fileId: string,
  overrides: Partial<LegacyCandidate> = {}
): LegacyCandidate {
  return {
    file_id: fileId,
    name: `迷宫饭 S01E01.${fileId}.mkv`,
    size: 700,
    mime_type: 'video/x-matroska',
    size_match: true,
    id_match: null,
    blocked: null,
    ...overrides,
  };
}

function audit(overrides: Partial<LegacyAudit> = {}): LegacyAudit {
  return {
    account_key: 'fake:0000000000000000',
    reason: 'candidate',
    season_path: '/Bangumi-dev/迷宫饭/Season 1',
    season_folder_id: 'SEASON',
    fingerprint: 'f'.repeat(64),
    candidates: [candidate('A')],
    related: [],
    audited_at: '2026-12-05T01:00:00',
    ...overrides,
  };
}

function legacyEpisode(
  slotId: number,
  found: LegacyAudit | null,
  overrides: Partial<LedgerEpisode> = {}
) {
  return makeEpisode(slotId, {
    legacy_without_file_id: true,
    legacy_binding: {
      member_id: 100 + slotId,
      kind: 'no_file_id',
      recorded_file_id: null,
      recorded_size: 700,
      audit: found,
    },
    ...overrides,
  });
}

function serve(episodes: LedgerEpisode[], todo: LedgerEpisode[] = []) {
  api.overview.mockResolvedValue(makeOverview(episodes));
  api.attention.mockResolvedValue(
    makeAttention({
      legacy_bindings: todo.map((episode) => ({
        slot_id: episode.slot_id,
        series_id: 1,
        season: 1,
        title: '迷宫饭',
        episode,
      })),
    })
  );
}

async function open() {
  const wrapper = mount(LedgerCenter, {
    attachTo: document.body,
    global: { plugins: [useMyI18n().i18n], stubs: { AbPopup: PopupStub } },
  });
  await flushPromises();
  return wrapper;
}

type Page = Awaited<ReturnType<typeof open>>;

async function click(wrapper: Page, testid: string) {
  await wrapper.get(`[data-testid="${testid}"]`).trigger('click');
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('videos from before the ledger', () => {
  it('lists them without looking at any, and looks only when asked', async () => {
    const quiet = [1, 2].map((slot) =>
      legacyEpisode(slot, null, { awaiting: [], has_new_version: false })
    );
    serve(quiet);
    api.auditLegacy.mockResolvedValue(
      makeDecision({ action: 'legacy_audit', code: 'candidate' })
    );
    const wrapper = await open();

    await click(wrapper, 'tab-legacy');
    expect(wrapper.find('[data-testid="legacy-audit"]').exists()).toBe(false);
    await click(wrapper, 'legacy-show-1-1');
    expect(api.auditLegacy).not.toHaveBeenCalled();
    await wrapper
      .get('[data-testid="legacy-binding-2"] [data-testid="legacy-audit"]')
      .trigger('click');
    await flushPromises();

    expect(api.auditLegacy.mock.calls).toEqual([[2]]);
  });

  it('binds one file only after asking again, with what the page showed', async () => {
    const found = audit({
      reason: 'ambiguous',
      candidates: [
        candidate('A'),
        candidate('B', { size_match: false }),
        candidate('C', { blocked: 'already_in_ledger' }),
      ],
    });
    serve([legacyEpisode(1, found)]);
    api.bindLegacy.mockResolvedValue(
      makeDecision({ action: 'legacy_bind', op_id: null, op_state: null })
    );
    const wrapper = await open();

    expect(wrapper.get('[data-testid="legacy-reason"]').text()).toContain(
      '系统不替你选'
    );
    expect(wrapper.findAll('[data-testid="legacy-pick"]')).toHaveLength(2);
    expect(wrapper.find('[data-testid="legacy-asking"]').exists()).toBe(false);
    await wrapper
      .get('[data-testid="legacy-candidate-B"] [data-testid="legacy-pick"]')
      .trigger('click');
    expect(api.bindLegacy).not.toHaveBeenCalled();
    await click(wrapper, 'legacy-confirm');

    expect(api.bindLegacy.mock.calls).toEqual([
      [
        1,
        {
          member_id: 101,
          file_id: 'B',
          fingerprint: 'f'.repeat(64),
          shown_slot_version: 2,
        },
      ],
    ]);
    expect(api.decide).not.toHaveBeenCalled();
    expect(
      wrapper.get('[data-testid="pick-replace"]').attributes('disabled')
    ).toBeDefined();
  });

  it('says why a confirm did not run', async () => {
    serve([legacyEpisode(1, audit())]);
    api.bindLegacy.mockResolvedValue(
      makeDecision({
        action: 'legacy_bind',
        status: false,
        result: 'conflict',
        code: 'file_changed',
        op_id: null,
        op_state: null,
      })
    );
    const wrapper = await open();

    await click(wrapper, 'legacy-pick');
    await click(wrapper, 'legacy-confirm');

    expect(wrapper.get('[data-testid="item-reply"]').text()).toContain(
      '没有绑定'
    );
  });

  it('asks for the owner only where a new release waits, counted once', async () => {
    const waiting = legacyEpisode(1, audit());
    const quiet = legacyEpisode(2, null, {
      awaiting: [],
      has_new_version: false,
    });
    serve([waiting, quiet], [waiting]);
    const wrapper = await open();

    await click(wrapper, 'tab-attention');

    expect(wrapper.find('[data-testid="legacy-todo-1"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="legacy-todo-2"]').exists()).toBe(false);
    expect(useLedgerStore().badgeCount).toBe(1);
  });

  it('says a folder renamed during the confirm bound nothing', async () => {
    serve([legacyEpisode(1, audit())]);
    api.bindLegacy.mockResolvedValue(
      makeDecision({
        action: 'legacy_bind',
        status: false,
        result: 'conflict',
        code: 'season_folder_moved',
        op_id: null,
        op_state: null,
      })
    );
    const wrapper = await open();

    await click(wrapper, 'legacy-pick');
    await click(wrapper, 'legacy-confirm');

    const reply = wrapper.get('[data-testid="item-reply"]').text();
    expect(reply).toContain('改名或移走');
    expect(reply).not.toContain('未识别');
  });

  it('shows an old subtitle beside a bound video, read only', async () => {
    serve([
      makeEpisode(1, {
        legacy_subtitles: {
          official: true,
          season_path: '/Bangumi-dev/迷宫饭/Season 1',
          audited_at: '2026-12-05T01:00:00',
          files: [{ file_id: 'S9', name: '迷宫饭 S01E01.zh.ass', size: 7 }],
        },
      }),
    ]);
    const wrapper = await open();

    const note = wrapper.get('[data-testid="legacy-subtitles"]').text();
    expect(note).toContain('迷宫饭 S01E01.zh.ass');
    expect(note).toContain('S9');
    expect(note).toContain('留在新视频旁边');
    expect(note).toContain('不代表文件夹现在的完整内容');
    expect(
      wrapper.find('[data-testid="legacy-subtitles"] button').exists()
    ).toBe(false);
  });

  it('names the old subtitle that holds a new subtitle out', async () => {
    api.overview.mockResolvedValue(makeOverview([makeEpisode(1)]));
    api.attention.mockResolvedValue(
      makeAttention({
        subtitles: [
          {
            slot_id: 1,
            episode_key: 'E01',
            official_name: '迷宫饭 S01E01',
            files: [
              {
                ...makeFile({ file_ref: 49, kind: 'subtitle' }),
                code: 'name_taken',
                detail: null,
                blocked_by: {
                  name: '迷宫饭 S01E01.zh.ass',
                  file_id: 'S9',
                  in_ledger: false,
                },
              },
            ],
            actions: ['retry_subtitles'],
          },
        ],
      })
    );
    const wrapper = await open();

    await click(wrapper, 'tab-attention');

    const note = wrapper.get('[data-testid="subtitle-blocked-by-old"]').text();
    expect(note).toContain('迷宫饭 S01E01.zh.ass');
    expect(note).toContain('S9');
    expect(note).toContain('不会认领、移动或删除');
    expect(wrapper.find('[data-testid="subtitle-reason"]').exists()).toBe(
      false
    );
  });
});
