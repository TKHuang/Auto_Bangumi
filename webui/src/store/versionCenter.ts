import type {
  ApiMessage,
  LeftFiles,
  RenameConflict,
  ResolveResult,
  VersionApiError,
  VersionConflict,
  VersionSwapRecord,
} from '#/episode-version';
import {
  type ConflictDecision,
  type ConflictRun,
  conflictKey,
  isOffered,
  requestsFor,
  runBySlot,
  sameDecision,
} from '@/utils/conflict-batch';
import { toVersionApiError } from '@/utils/episode-versions';

const APPLY_CONCURRENCY = 3;
const RETRY_CONCURRENCY = 3;
/** How long a read of the conflicts answers for the sidebar and the page. */
export const CONFLICTS_TTL = 60_000;

export interface BatchOutcome {
  done: number;
  failed: number;
  replies: string[];
}

export interface PickedConflict {
  conflict: VersionConflict;
  decision: ConflictDecision;
}

export type RenameRetryRun =
  | { phase: 'queued' }
  | { phase: 'running' }
  | { phase: 'done' }
  | { phase: 'error'; error: VersionApiError };

export interface RetryOutcome {
  done: number;
  /** Failed and still listed: the row shows why, and Retry works again. */
  failed: number;
  /** Failed and no longer listed after the reread, e.g. removed elsewhere. */
  gone: number;
}

export const useVersionCenterStore = defineStore('versionCenter', () => {
  const conflicts = ref<VersionConflict[]>([]);
  const renameConflicts = ref<RenameConflict[]>([]);
  const leftFiles = ref<LeftFiles[]>([]);
  const swaps = ref<VersionSwapRecord[]>([]);
  const loading = ref(false);
  const conflictsFailed = ref(false);
  const conflictsRead = ref(false);
  const swapsFailed = ref(false);
  const loadFailed = computed(() => conflictsFailed.value || swapsFailed.value);
  const decisions = ref<Record<string, ConflictDecision>>({});
  const runs = ref<Record<string, ConflictRun>>({});
  const applying = ref(false);
  const applyProgress = ref({ finished: 0, total: 0 });
  const renameRuns = ref<Record<number, RenameRetryRun>>({});
  const retrying = ref(false);
  let conflictsSeq = 0;
  let refreshSeq = 0;

  const conflictCount = computed(
    () =>
      conflicts.value.length +
      renameConflicts.value.length +
      leftFiles.value.length
  );
  const allClear = computed(
    () => conflictsRead.value && !loadFailed.value && conflictCount.value === 0
  );
  const selected = computed<PickedConflict[]>(() =>
    conflicts.value.flatMap((conflict) => {
      const decision = decisions.value[conflictKey(conflict)];
      return decision ? [{ conflict, decision }] : [];
    })
  );

  function forgetGone() {
    const byKey = new Map(
      conflicts.value.map((conflict) => [conflictKey(conflict), conflict])
    );
    for (const [key, decision] of Object.entries(decisions.value)) {
      const conflict = byKey.get(key);
      if (!conflict || !isOffered(conflict, decision)) {
        delete decisions.value[key];
      }
    }
    for (const key of Object.keys(runs.value)) {
      if (!byKey.has(key)) delete runs.value[key];
    }
    const listed = new Set(renameConflicts.value.map((c) => c.torrent_id));
    for (const [key, run] of Object.entries(renameRuns.value)) {
      const id = Number(key);
      if (!listed.has(id) || run.phase === 'done') delete renameRuns.value[id];
    }
  }

  /**
   * Read the held versions, the skipped renames and the files that stayed.
   * Each list keeps its last good value when its read fails. A read that a
   * later one overtook is dropped, so an old reply never puts back what a
   * newer read removed.
   */
  async function readConflicts() {
    const seq = ++conflictsSeq;
    const [versions, renames, left] = await Promise.allSettled([
      apiEpisodeVersions.listConflicts(),
      apiEpisodeVersions.listRenameConflicts(),
      apiEpisodeVersions.listLeftFiles(),
    ]);
    if (seq !== conflictsSeq) return false;
    if (versions.status === 'fulfilled') conflicts.value = versions.value;
    if (renames.status === 'fulfilled') renameConflicts.value = renames.value;
    if (left.status === 'fulfilled') leftFiles.value = left.value;
    forgetGone();
    conflictsFailed.value = [versions, renames, left].some(
      (read) => read.status === 'rejected'
    );
    if (!conflictsFailed.value) conflictsRead.value = true;
    return !conflictsFailed.value;
  }

  // The sidebar badge and the page share one read; a read within
  // CONFLICTS_TTL is reused unless a write went out since or `force` is set.
  const conflictsCache = freshRead(readConflicts, CONFLICTS_TTL);

  function refreshConflicts(options?: { force?: boolean }) {
    return conflictsCache.read(options);
  }

  /**
   * Read the conflicts and the recent switches. Only the latest call writes
   * the switches and ends `loading`: an older call that answers later must
   * not put back an older list or end the load the newer call still runs.
   */
  async function refresh(options?: { force?: boolean }) {
    const seq = ++refreshSeq;
    loading.value = true;
    try {
      const [, nextSwaps] = await Promise.all([
        refreshConflicts(options),
        apiEpisodeVersions.listSwaps({ limit: 20 }).catch(() => null),
      ]);
      if (seq !== refreshSeq) return;
      if (nextSwaps !== null) swaps.value = nextSwaps;
      swapsFailed.value = nextSwaps === null;
    } finally {
      if (seq === refreshSeq) loading.value = false;
    }
  }

  /** Pick `decision` for the conflict; picking the same one again unpicks it. */
  function decide(conflict: VersionConflict, decision: ConflictDecision) {
    if (applying.value || !isOffered(conflict, decision)) return;
    const key = conflictKey(conflict);
    const current = decisions.value[key];
    if (current && sameDecision(current, decision)) {
      delete decisions.value[key];
    } else {
      decisions.value[key] = decision;
    }
    delete runs.value[key];
  }

  function clearDecisions() {
    if (applying.value) return;
    decisions.value = {};
    runs.value = {};
  }

  /**
   * Send every call of the decision, in order. A refused call does not stop
   * the calls after it; the first refusal is thrown once all of them ran.
   */
  async function resolveAll(
    conflict: VersionConflict,
    decision: ConflictDecision
  ) {
    const replies: ResolveResult[] = [];
    const failures: unknown[] = [];
    for (const request of requestsFor(conflict, decision)) {
      try {
        replies.push(
          await apiEpisodeVersions.resolveConflict(conflict.slot_id, request)
        );
      } catch (err) {
        failures.push(err);
      }
    }
    if (failures.length > 0) throw failures[0];
    return replies;
  }

  /**
   * Send `batch` (the picks the owner confirmed, by default every pick):
   * slots in parallel lanes, one slot's calls in order. Reads the conflicts
   * and switches once, after all of them ran. A failed decision stays picked
   * so it can be sent again.
   */
  async function applyDecisions(
    summarize: (reply: ResolveResult) => string,
    batch: readonly PickedConflict[] = selected.value
  ): Promise<BatchOutcome> {
    const outcome: BatchOutcome = { done: 0, failed: 0, replies: [] };
    if (applying.value || batch.length === 0) return outcome;
    applying.value = true;
    applyProgress.value = { finished: 0, total: batch.length };
    for (const { conflict } of batch) {
      runs.value[conflictKey(conflict)] = { phase: 'queued' };
    }
    try {
      await runBySlot({
        items: batch,
        slotOf: (item) => item.conflict.slot_id,
        concurrency: APPLY_CONCURRENCY,
        work: async ({ conflict, decision }) => {
          const key = conflictKey(conflict);
          runs.value[key] = { phase: 'running' };
          try {
            const replies = await resolveAll(conflict, decision);
            const reply = replies.map(summarize).filter(Boolean).join(' ');
            runs.value[key] = { phase: 'done', reply };
            delete decisions.value[key];
            outcome.done += 1;
            if (reply) outcome.replies.push(reply);
          } catch (err) {
            runs.value[key] = {
              phase: 'failed',
              error: toVersionApiError(err),
            };
            outcome.failed += 1;
          }
          applyProgress.value.finished += 1;
        },
      });
      await refresh({ force: true });
    } finally {
      applying.value = false;
    }
    return outcome;
  }

  /**
   * Ask the renamer to try each skipped torrent again on its next tick, a few
   * at a time. A failed one does not stop the others and keeps its error; the
   * list is read once, after all of them ran. A failure whose row is gone
   * after that read counts as `gone`, not `failed`: there is nothing to retry.
   */
  async function retryRenameConflicts(
    torrentIds: readonly number[]
  ): Promise<RetryOutcome> {
    const outcome: RetryOutcome = { done: 0, failed: 0, gone: 0 };
    const ids = [...new Set(torrentIds)];
    if (retrying.value || ids.length === 0) return outcome;
    retrying.value = true;
    for (const id of ids) renameRuns.value[id] = { phase: 'queued' };
    const failedIds: number[] = [];
    try {
      await runBySlot({
        items: ids,
        slotOf: (id) => id,
        concurrency: RETRY_CONCURRENCY,
        work: async (id) => {
          renameRuns.value[id] = { phase: 'running' };
          try {
            await apiEpisodeVersions.retryRenameConflict(id);
            renameRuns.value[id] = { phase: 'done' };
            outcome.done += 1;
          } catch (err) {
            renameRuns.value[id] = {
              phase: 'error',
              error: toVersionApiError(err),
            };
            failedIds.push(id);
          }
        },
      });
      await refreshConflicts({ force: true });
      for (const id of failedIds) {
        if (renameRuns.value[id]?.phase === 'error') outcome.failed += 1;
        else outcome.gone += 1;
      }
    } finally {
      retrying.value = false;
    }
    return outcome;
  }

  /** The owner needs no more word of these files. Nothing is deleted. */
  async function dismissLeftFiles(infoHash: string) {
    try {
      return await apiEpisodeVersions.dismissLeftFiles(infoHash);
    } finally {
      await refreshConflicts({ force: true });
    }
  }

  /** Give up a file its episode cannot use; what the server answered. */
  async function letGo(
    torrentId: number
  ): Promise<{ ok: boolean; reply: ApiMessage }> {
    retrying.value = true;
    try {
      const reply = await apiEpisodeVersions.letGoOfTorrent(torrentId);
      return { ok: true, reply };
    } catch (err) {
      return { ok: false, reply: toVersionApiError(err) };
    } finally {
      await refreshConflicts({ force: true });
      retrying.value = false;
    }
  }

  return {
    conflicts,
    renameConflicts,
    leftFiles,
    swaps,
    loading,
    loadFailed,
    conflictCount,
    allClear,
    decisions,
    runs,
    applying,
    applyProgress,
    renameRuns,
    retrying,
    selected,
    refresh,
    refreshConflicts,
    decide,
    clearDecisions,
    applyDecisions,
    retryRenameConflicts,
    dismissLeftFiles,
    letGo,
  };
});
