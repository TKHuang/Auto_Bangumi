import type {
  LedgerAttention,
  LedgerDecision,
  LedgerOverview,
  LegacyProbe,
  LegacySwap,
} from '#/ledger';
import { apiLedger } from '@/api/ledger';
import { indexEpisodes } from '@/utils/ledger';
import type { LedgerError } from '@/utils/ledger-errors';
import { freshRead } from '@/utils/fresh-read';

/** How long a read of the ledger answers for the sidebar badge. */
export const LEDGER_TTL = 60_000;

/** What one button on a waiting item got back. */
export type ItemReply =
  | { phase: 'running' }
  | { phase: 'answered'; reply: LedgerDecision }
  | { phase: 'failed'; error: LedgerError };

/** An old episode to bind is already counted as a new release waiting. */
function attentionBadge(attention: LedgerAttention) {
  return attention.count - attention.legacy_bindings.length;
}

export const useLedgerStore = defineStore('ledger', () => {
  /** Which version center this install has; null until the server said. */
  const mode = ref<'ledger' | 'swap' | null>(null);
  const overview = ref<LedgerOverview | null>(null);
  const attention = ref<LedgerAttention | null>(null);
  const swaps = ref<LegacySwap[] | null>(null);
  const loading = ref(false);
  const loadFailed = ref(false);
  const replies = ref<Record<string, ItemReply>>({});
  const probes = ref<Record<number, LegacyProbe>>({});
  const badgeWaiting = ref(0);
  const badgeAttention = ref(0);
  let seq = 0;

  const shows = computed(() => overview.value?.shows ?? []);
  const entries = computed(() => indexEpisodes(shows.value));
  const badgeCount = computed(() => badgeWaiting.value + badgeAttention.value);
  const waitingCount = computed(() => overview.value?.waiting_count ?? 0);
  const busy = computed(() =>
    [...entries.value.values()].filter((e) => e.episode.busy)
  );

  /**
   * An op being answered is running, so a read taken meanwhile no longer
   * lists it. Its card stays until the answer is back.
   */
  function holdAnswering(next: LedgerAttention): LedgerAttention {
    const held = (attention.value?.ops ?? []).filter(
      (op) =>
        replies.value[`op:${op.op_id}`]?.phase === 'running' &&
        !next.ops.some((other) => other.op_id === op.op_id)
    );
    if (held.length === 0) return next;
    return {
      ...next,
      count: next.count + held.length,
      ops: [...next.ops, ...held].sort((a, b) => a.op_id - b.op_id),
    };
  }

  function takeAttention(read: LedgerAttention) {
    const next = holdAnswering(read);
    attention.value = next;
    mode.value = next.ledger_enabled ? 'ledger' : 'swap';
    badgeAttention.value = attentionBadge(next);
    const listed = new Set([
      ...next.ops.map((op) => `op:${op.op_id}`),
      ...next.attempts.map((a) => `attempt:${a.attempt_id}`),
      ...next.subtitles.map((s) => `subtitles:${s.slot_id}`),
    ]);
    for (const [key, run] of Object.entries(replies.value)) {
      if (/^(swap|legacy|leftover):/.test(key) || run.phase === 'running') {
        continue;
      }
      if (!listed.has(key)) delete replies.value[key];
    }
  }

  /**
   * Read the version center again. Each part keeps its last good value when
   * its read fails, and a read a later one overtook is dropped.
   */
  async function refresh() {
    const mine = ++seq;
    loading.value = true;
    const [episodes, waiting, history] = await Promise.allSettled([
      apiLedger.overview(),
      apiLedger.attention(),
      apiLedger.legacySwaps(),
    ]);
    if (mine !== seq) return false;
    if (episodes.status === 'fulfilled') {
      overview.value = episodes.value;
      badgeWaiting.value = episodes.value.waiting_count;
    }
    if (waiting.status === 'fulfilled') takeAttention(waiting.value);
    if (history.status === 'fulfilled') swaps.value = history.value;
    loadFailed.value = [episodes, waiting, history].some(
      (part) => part.status === 'rejected'
    );
    loading.value = false;
    return !loadFailed.value;
  }

  const badgeRead = freshRead(async () => {
    try {
      const next = await apiLedger.attention();
      mode.value = next.ledger_enabled ? 'ledger' : 'swap';
      badgeAttention.value = attentionBadge(next);
      if (next.ledger_enabled) {
        const waiting = await apiLedger.overview({ waitingOnly: true });
        badgeWaiting.value = waiting.waiting_count;
      }
      return true;
    } catch {
      return false;
    }
  }, LEDGER_TTL);

  function refreshBadge() {
    return badgeRead.read();
  }

  async function act(key: string, call: () => Promise<LedgerDecision>) {
    if (replies.value[key]?.phase === 'running') return null;
    replies.value[key] = { phase: 'running' };
    let answer: LedgerDecision | null = null;
    try {
      answer = await call();
      replies.value[key] = { phase: 'answered', reply: answer };
      if (answer.probe) probes.value[answer.probe.swap_id] = answer.probe;
    } catch (error) {
      replies.value[key] = { phase: 'failed', error: error as LedgerError };
    }
    await refresh();
    return answer;
  }

  async function probe(swapId: number) {
    const key = `swap:${swapId}`;
    if (replies.value[key]?.phase === 'running') return;
    replies.value[key] = { phase: 'running' };
    try {
      probes.value[swapId] = await apiLedger.probeSwap(swapId);
      delete replies.value[key];
    } catch (error) {
      delete probes.value[swapId];
      replies.value[key] = { phase: 'failed', error: error as LedgerError };
    }
  }

  function restore(swapId: number) {
    return act(`swap:${swapId}`, () => apiLedger.restoreSwap(swapId));
  }

  /** Leave a leftover swap as it is: only its row is noted, nothing moves. */
  function dismiss(swapId: number) {
    return act(`swap:${swapId}`, () => apiLedger.dismissSwap(swapId));
  }

  return {
    mode,
    overview,
    attention,
    swaps,
    shows,
    entries,
    loading,
    loadFailed,
    replies,
    probes,
    badgeCount,
    waitingCount,
    busy,
    refresh,
    refreshBadge,
    act,
    probe,
    restore,
    dismiss,
  };
});
