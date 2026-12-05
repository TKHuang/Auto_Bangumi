import type { LedgerDecision, LedgerEpisode } from '#/ledger';
import { apiLedger } from '@/api/ledger';
import {
  type ChoiceLine,
  type EpisodeEntry,
  type MemberAction,
  type Selection,
  blockReason,
  choiceLines,
  pruneSelection,
  toggleKeep,
  toggleMember,
} from '@/utils/ledger';
import type { LedgerError } from '@/utils/ledger-errors';

/** The most decisions one request takes. */
export const BATCH_LIMIT = 500;

export interface LedgerOutcome {
  line: ChoiceLine;
  reply: LedgerDecision;
}

/**
 * The owner's picks on a set of episodes and the one request that sends them.
 * `reload` reads the episodes again after every send, whatever it answered;
 * it says whether the read came back (anything but `false`).
 */
export function useLedgerBatch(
  entries: () => ReadonlyMap<number, EpisodeEntry>,
  reload: () => Promise<unknown>
) {
  const selection = ref<Selection>({});
  const dropped = ref(0);
  const sending = ref(0);
  /**
   * The picks were made on a read that may be stale (the owner left the page
   * and came back): nothing is sent until a new read checked them.
   */
  const verifying = ref(false);
  const outcomes = ref<LedgerOutcome[]>([]);
  const failure = ref<LedgerError | null>(null);

  const lines = computed(() => choiceLines(selection.value, entries()));

  function locked() {
    return sending.value > 0;
  }

  function choose(
    episode: LedgerEpisode,
    memberId: number,
    action: MemberAction
  ) {
    if (locked()) return;
    selection.value = toggleMember(selection.value, episode, memberId, action);
  }

  function keep(episode: LedgerEpisode) {
    if (locked()) return;
    selection.value = toggleKeep(selection.value, episode);
  }

  /** Pick replace for every episode with exactly one release that may be taken. */
  function replaceAll(episodes: readonly LedgerEpisode[]) {
    if (locked()) return;
    for (const episode of episodes) {
      const [member, ...others] = episode.awaiting;
      if (!member || others.length > 0) continue;
      // Another cut of the very download that plays is shelved, not swapped in.
      if (member.extra_cut) continue;
      if (blockReason(episode, member, 'replace')) continue;
      if (
        selection.value[episode.slot_id]?.members[member.member_id] !==
        'replace'
      ) {
        choose(episode, member.member_id, 'replace');
      }
    }
  }

  /** Pick shelve for every waiting extra cut of an episode that already plays. */
  function shelveExtras(episodes: readonly LedgerEpisode[]) {
    if (locked()) return;
    for (const episode of episodes) {
      for (const member of episode.awaiting) {
        if (!member.extra_cut) continue;
        if (blockReason(episode, member, 'shelve')) continue;
        if (
          selection.value[episode.slot_id]?.members[member.member_id] !==
          'shelve'
        ) {
          choose(episode, member.member_id, 'shelve');
        }
      }
    }
  }

  function keepAll(episodes: readonly LedgerEpisode[]) {
    if (locked()) return;
    for (const episode of episodes) {
      if (episode.busy || episode.awaiting.length === 0) continue;
      if (!selection.value[episode.slot_id]?.keep) keep(episode);
    }
  }

  function clear() {
    if (locked()) return;
    selection.value = {};
    dropped.value = 0;
  }

  /** Call after the episodes were read again. */
  function prune() {
    if (locked()) return;
    const next = pruneSelection(
      selection.value,
      new Map([...entries()].map(([id, entry]) => [id, entry.episode]))
    );
    selection.value = next.selection;
    dropped.value += next.dropped;
  }

  /** A read of the episodes came back: check the picks, then let them go. */
  function checked() {
    prune();
    verifying.value = false;
  }

  /** Read again, then check the picks against it before any can be sent. */
  async function revalidate() {
    verifying.value = true;
    const fresh = (await reload().catch(() => false)) !== false;
    if (fresh) checked();
    else prune();
    return fresh;
  }

  async function submit(batch: readonly ChoiceLine[] = lines.value) {
    if (
      locked() ||
      verifying.value ||
      batch.length === 0 ||
      batch.length > BATCH_LIMIT
    ) {
      return false;
    }
    sending.value = batch.length;
    outcomes.value = [];
    failure.value = null;
    dropped.value = 0;
    let answered = false;
    try {
      const reply = await apiLedger.decide(batch.map((line) => line.item));
      outcomes.value = reply.results.map((result, index) => ({
        line: batch[index],
        reply: result,
      }));
      const next = { ...selection.value };
      for (const line of batch) delete next[line.item.slot_id];
      selection.value = next;
      answered = true;
    } catch (error) {
      failure.value = error as LedgerError;
    }
    try {
      await reload();
    } finally {
      sending.value = 0;
      prune();
    }
    return answered;
  }

  function dismissOutcomes() {
    outcomes.value = [];
    failure.value = null;
  }

  return {
    selection,
    lines,
    dropped,
    sending,
    verifying,
    outcomes,
    failure,
    choose,
    keep,
    replaceAll,
    shelveExtras,
    keepAll,
    clear,
    prune,
    checked,
    revalidate,
    submit,
    dismissOutcomes,
  };
}

export type LedgerBatch = ReturnType<typeof useLedgerBatch>;
