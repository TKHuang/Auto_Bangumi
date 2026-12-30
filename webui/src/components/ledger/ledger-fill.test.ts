// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { expect, it, vi } from 'vitest';
import LedgerCenter from './ledger-center.vue';
import LedgerCardPanel from './ledger-card-panel.vue';
import rawFixture from './missing-current-fixture.json?raw';
import { apiLedger } from '@/api/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';
import type {
  BatchReply,
  LedgerAttention,
  LedgerDecision,
  LedgerOverview,
} from '#/ledger';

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
vi.mock('@/hooks/useMessage', () => ({
  useMessage: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

/**
 * EP01 as the real API answered it: the old version has no file ID, the look
 * found no video under the official name, and a TV and an uncensored cut wait.
 */
function fixture(related: unknown[] = []) {
  const read: { overview: LedgerOverview; attention: LedgerAttention } =
    JSON.parse(rawFixture);
  read.overview.shows[0].episodes[0].legacy_binding!.audit!.related =
    related as never;
  return read;
}

async function mountOn(surface: string, related: unknown[] = []) {
  vi.clearAllMocks();
  setActivePinia(createPinia());
  const read = fixture(related);
  const api = vi.mocked(apiLedger);
  api.overview.mockResolvedValue(read.overview);
  api.attention.mockResolvedValue(read.attention);
  const global = {
    plugins: [useMyI18n().i18n],
    stubs: { AbPopup: PopupStub },
  };
  const wrapper =
    surface === 'center'
      ? mount(LedgerCenter, { attachTo: document.body, global })
      : mount(LedgerCardPanel, {
          attachTo: document.body,
          global,
          props: { bangumiId: 1 },
        });
  await flushPromises();
  return { wrapper, api, slot: read.overview.shows[0].episodes[0] };
}

function replied(reply: LedgerDecision): BatchReply {
  return {
    results: [{ ...reply, http_status: reply.status ? 200 : 202 }],
    summary: {} as BatchReply['summary'],
  };
}

it.each(['center', 'card'])(
  'fills the official place with the one cut the owner picked on the %s',
  async (surface) => {
    const { wrapper, api, slot } = await mountOn(surface);
    try {
      const episode = wrapper.get(`[data-testid="episode-${slot.slot_id}"]`);
      expect(episode.get('[data-testid="fill-hint"]').text()).toContain(
        '用这支补上'
      );
      for (const candidate of slot.awaiting) {
        const row = episode.get(
          `[data-testid="awaiting-${candidate.member_id}"]`
        );
        expect(row.find('[data-testid="pick-replace"]').exists()).toBe(false);
        expect(
          row.get('[data-testid="pick-fill"]').attributes('disabled')
        ).toBeUndefined();
      }
      const [, uncensored] = slot.awaiting;
      const row = episode.get(
        `[data-testid="awaiting-${uncensored.member_id}"]`
      );
      await row.get('[data-testid="pick-fill"]').trigger('click');
      expect(
        row.get('[data-testid="pick-fill"]').attributes('aria-pressed')
      ).toBe('true');
      expect(episode.find('[data-testid="fill-asking"]').exists()).toBe(false);
      expect(episode.get('[data-testid="pick-summary"]').text()).toContain(
        uncensored.file!.name
      );

      api.decide.mockResolvedValue(
        replied({
          status: true,
          action: 'fill',
          result: 'done',
          slot_id: slot.slot_id,
          member_id: uncensored.member_id,
          op_id: 1,
          op_state: 'committed',
          code: null,
          detail: '',
        })
      );
      await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
      const confirm = wrapper.get('[data-testid="ledger-confirm"]');
      expect(confirm.text()).toContain(uncensored.file!.name);
      expect(confirm.text()).toContain(slot.official_name);
      await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
      await flushPromises();
      expect(api.decide).toHaveBeenCalledOnce();
      expect(api.decide).toHaveBeenCalledWith([
        {
          slot_id: slot.slot_id,
          member_id: uncensored.member_id,
          action: 'fill',
          shown_slot_version: slot.slot_version,
          shown_active_member_id: slot.legacy_binding!.member_id,
          fingerprint: slot.legacy_binding!.audit!.fingerprint,
        },
      ]);
      expect(wrapper.get('[data-testid="ledger-results"]').text()).toContain(
        '用这支补上'
      );
    } finally {
      wrapper.unmount();
    }
  }
);

it('offers no fill while the Season folder holds another video of the episode', async () => {
  const related = [
    { file_id: 'F9', name: 'Show S01E01 [TV].mkv', size: 1, why: 'other_name' },
  ];
  const { wrapper, api, slot } = await mountOn('center', related);
  try {
    const episode = wrapper.get(`[data-testid="episode-${slot.slot_id}"]`);
    for (const candidate of slot.awaiting) {
      const fill = episode
        .get(`[data-testid="awaiting-${candidate.member_id}"]`)
        .get('[data-testid="pick-fill"]');
      expect(fill.attributes('disabled')).toBeDefined();
      expect(fill.attributes('title')).toBe(
        '季文件夹里有这一集的其他视频，请先处理'
      );
    }
    expect(api.decide).not.toHaveBeenCalled();
  } finally {
    wrapper.unmount();
  }
});

it.each(['center', 'card'])(
  'blocks the fill and names an old subtitle of the official name on the %s',
  async (surface) => {
    const related = [
      {
        file_id: 'F7',
        name: 'Show S01E01.eng.srt',
        size: 40,
        why: 'subtitle',
      },
    ];
    const { wrapper, api, slot } = await mountOn(surface, related);
    try {
      const episode = wrapper.get(`[data-testid="episode-${slot.slot_id}"]`);
      expect(episode.find('[data-testid="fill-hint"]').exists()).toBe(false);
      const block = episode.get('[data-testid="fill-subtitle-block"]');
      expect(block.text()).toContain('Show S01E01.eng.srt');
      expect(block.text()).toContain('不会移动或删除');
      for (const candidate of slot.awaiting) {
        const fill = episode
          .get(`[data-testid="awaiting-${candidate.member_id}"]`)
          .get('[data-testid="pick-fill"]');
        expect(fill.attributes('disabled')).toBeDefined();
        expect(fill.attributes('title')).toContain('Show S01E01.eng.srt');
      }
      expect(api.decide).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  }
);

it.each([
  ['fill_season_changed', '季文件夹被改名、移走，或规则改了'],
  ['fill_scope_missing', '没有记下核准时的季文件夹'],
  ['old_subtitle_present', '不属于这支视频'],
])('says why a fill op stopped with %s', async (code, text) => {
  const { wrapper, api, slot } = await mountOn('center');
  try {
    const episode = wrapper.get(`[data-testid="episode-${slot.slot_id}"]`);
    const [tv] = slot.awaiting;
    const row = episode.get(`[data-testid="awaiting-${tv.member_id}"]`);
    await row.get('[data-testid="pick-fill"]').trigger('click');
    api.decide.mockResolvedValue(
      replied({
        status: true,
        action: 'fill',
        result: 'needs_owner',
        slot_id: slot.slot_id,
        member_id: tv.member_id,
        op_id: 1,
        op_state: 'needs_owner',
        code,
        detail: 'step 1: details',
      })
    );
    await wrapper.get('[data-testid="ledger-batch-apply"]').trigger('click');
    await wrapper.get('[data-testid="ledger-confirm-send"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="ledger-results"]').text()).toContain(
      text
    );
  } finally {
    wrapper.unmount();
  }
});
