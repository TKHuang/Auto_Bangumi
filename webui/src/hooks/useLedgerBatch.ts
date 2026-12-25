import type {
  AnswerAction,
  AnswerKind,
  LedgerAttention,
  LedgerDecision,
  LedgerEpisode,
  LedgerPack,
  PackAction,
} from '#/ledger';
import { apiLedger } from '@/api/ledger';
import {
  type PackChoice,
  defaultChoice,
  episodeRange,
  packAnswer,
  prunePacks,
} from '@/utils/ledger-pack';
import {
  type Answers,
  type BatchLine,
  type EpisodeEntry,
  type MemberAction,
  type PackLine,
  type Selection,
  answerKey,
  answerLines,
  blockReason,
  choiceLines,
  offeredAnswers,
  pruneAnswers,
  pruneSelection,
  toggleAnswer,
  toggleKeep,
  toggleMember,
  useAction,
} from '@/utils/ledger';
import type { LedgerError } from '@/utils/ledger-errors';

/** The most decisions one request takes. */
export const BATCH_LIMIT = 500;

export interface LedgerOutcome {
  line: BatchLine;
  reply: LedgerDecision;
}

/**
 * Every pick of the version center, episodes and Needs you alike, and the
 * one Apply that sends them: one item or many, the same way. `reload` reads
 * everything again after every send, whatever it answered; it says whether
 * the read came back (anything but `false`). `attention` is what waits
 * under Needs you, whose answers are checked against each new read.
 */
export function useLedgerBatch(
  entries: () => ReadonlyMap<number, EpisodeEntry>,
  reload: () => Promise<unknown>,
  attention: () => LedgerAttention | null = () => null,
  packs: () => readonly LedgerPack[] = () => []
) {
  const selection = ref<Selection>({});
  const answers = ref<Answers>({});
  const packChoices = ref<Record<number, PackChoice>>({});
  const dropped = ref(0);
  const sending = ref(0);
  /**
   * The picks were made on a read that may be stale (the owner left the page
   * and came back): nothing is sent until a new read checked them.
   */
  const verifying = ref(false);
  const outcomes = ref<LedgerOutcome[]>([]);
  const failure = ref<LedgerError | null>(null);

  const { t } = useMyI18n();

  function packLines(): PackLine[] {
    return packs().flatMap((pack) => {
      const choice = packChoices.value[pack.torrent_id];
      if (!choice?.action) return [];
      const range = episodeRange(pack);
      return [
        {
          kind: 'pack' as const,
          key: `pack:${pack.torrent_id}`,
          item: packAnswer(pack, choice),
          pack,
          title: pack.title,
          episode: t('ledger.pack.of', {
            range: range
              ? t('ledger.pack.range', { first: range[0], last: range[1] })
              : t('ledger.pack.count', { n: pack.episodes.length }),
          }),
          official: null,
          current: null,
          target: pack.torrent_name,
          group: null,
          fromShelf: false,
        },
      ];
    });
  }

  const lines = computed<BatchLine[]>(() => [
    ...choiceLines(selection.value, entries()),
    ...answerLines(answers.value, attention(), entries()),
    ...packLines(),
  ]);

  function locked() {
    return sending.value > 0;
  }

  function packChoice(pack: LedgerPack): PackChoice {
    return packChoices.value[pack.torrent_id] ?? defaultChoice(pack);
  }

  function setPack(pack: LedgerPack, patch: Partial<PackChoice>) {
    const next = { ...packChoice(pack), ...patch };
    packChoices.value = { ...packChoices.value, [pack.torrent_id]: next };
  }

  /** Pick an action for a pack, or unpick it. One per pack. */
  function pickPack(pack: LedgerPack, action: PackAction) {
    if (locked()) return;
    const picked = packChoice(pack).action === action ? null : action;
    setPack(pack, { action: picked, shown: pack.attempt_id });
  }

  function tickPack(pack: LedgerPack, slotId: number) {
    if (locked()) return;
    const chosen = packChoice(pack).chosen;
    setPack(pack, {
      chosen: chosen.includes(slotId)
        ? chosen.filter((id) => id !== slotId)
        : [...chosen, slotId],
      shown: pack.attempt_id,
    });
  }

  function trashPack(pack: LedgerPack, trash: boolean) {
    if (locked()) return;
    setPack(pack, { trash });
  }

  /** Pick "keep what plays" for every listed pack not yet picked. */
  function dropEach(list: readonly LedgerPack[]) {
    if (locked()) return;
    for (const pack of list) {
      if (packChoice(pack).action !== 'pack_drop') {
        pickPack(pack, 'pack_drop');
      }
    }
  }

  /**
   * Read the Season folder of each episode whose old video was never looked
   * at, so the confirm can list the file a replace binds.
   */
  async function audit(slotIds: readonly number[]) {
    for (const slotId of slotIds) {
      await apiLedger.auditLegacy(slotId).catch(() => undefined);
    }
    await revalidate();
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

  /** Pick an answer for an item under Needs you, or unpick it. */
  function answer(kind: AnswerKind, id: number, action: AnswerAction) {
    if (locked()) return;
    answers.value = toggleAnswer(answers.value, kind, id, action);
  }

  function answered(kind: AnswerKind, id: number): AnswerAction | null {
    return answers.value[answerKey(kind, id)]?.action ?? null;
  }

  /** Pick `action` for every listed item that offers it and has no answer yet. */
  function answerEach(
    items: readonly { kind: AnswerKind; id: number }[],
    action: AnswerAction
  ) {
    if (locked()) return;
    for (const { kind, id } of items) {
      if (answered(kind, id) === action) continue;
      if (!offeredAnswers(attention(), kind, id).includes(action)) continue;
      answers.value = toggleAnswer(answers.value, kind, id, action);
    }
  }

  /**
   * Pick fill or place for every episode with no usable official video and
   * exactly one release that may go there.
   */
  function fillAll(episodes: readonly LedgerEpisode[]) {
    if (locked()) return;
    for (const episode of episodes) {
      const [member, ...others] = episode.awaiting;
      if (!member || others.length > 0) continue;
      const action = useAction(episode);
      if (action === 'replace') continue;
      if (blockReason(episode, member, action)) continue;
      if (
        selection.value[episode.slot_id]?.members[member.member_id] !== action
      ) {
        choose(episode, member.member_id, action);
      }
    }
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
    answers.value = {};
    packChoices.value = {};
    dropped.value = 0;
  }

  /** Call after the episodes and Needs you were read again. */
  function prune() {
    if (locked()) return;
    const next = pruneSelection(
      selection.value,
      new Map([...entries()].map(([id, entry]) => [id, entry.episode]))
    );
    selection.value = next.selection;
    const left = pruneAnswers(answers.value, attention());
    answers.value = left.answers;
    const kept = prunePacks(packChoices.value, packs());
    packChoices.value = kept.choices;
    dropped.value += next.dropped + left.dropped + kept.dropped;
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

  async function submit(batch: readonly BatchLine[] = lines.value) {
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
    let sent = false;
    const decisions = batch.filter((line) => line.kind === 'decision');
    const replies = batch.filter((line) => line.kind !== 'decision');
    try {
      if (decisions.length > 0) {
        const reply = await apiLedger.decide(decisions.map((l) => l.item));
        outcomes.value = reply.results.map((result, index) => ({
          line: decisions[index],
          reply: result,
        }));
        const next = { ...selection.value };
        for (const line of decisions) delete next[line.item.slot_id];
        selection.value = next;
      }
      if (replies.length > 0) {
        const reply = await apiLedger.answer(replies.map((l) => l.item));
        outcomes.value = [
          ...outcomes.value,
          ...reply.results.map((result, index) => ({
            line: replies[index],
            reply: result,
          })),
        ];
        const next = { ...answers.value };
        const nextPacks = { ...packChoices.value };
        for (const line of replies) {
          if (line.kind === 'pack') delete nextPacks[line.item.id];
          else delete next[answerKey(line.item.kind, line.item.id)];
        }
        answers.value = next;
        packChoices.value = nextPacks;
      }
      sent = true;
    } catch (error) {
      failure.value = error as LedgerError;
    }
    try {
      await reload();
    } finally {
      sending.value = 0;
      prune();
    }
    return sent;
  }

  function dismissOutcomes() {
    outcomes.value = [];
    failure.value = null;
  }

  return {
    selection,
    answers,
    packChoices,
    packChoice,
    pickPack,
    tickPack,
    trashPack,
    dropEach,
    audit,
    lines,
    dropped,
    sending,
    verifying,
    outcomes,
    failure,
    choose,
    keep,
    answer,
    answered,
    answerEach,
    fillAll,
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
