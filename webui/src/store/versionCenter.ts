import type {
  ResolveResult,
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

export interface BatchOutcome {
  done: number;
  failed: number;
  replies: string[];
}

export interface PickedConflict {
  conflict: VersionConflict;
  decision: ConflictDecision;
}

export const useVersionCenterStore = defineStore('versionCenter', () => {
  const conflicts = ref<VersionConflict[]>([]);
  const swaps = ref<VersionSwapRecord[]>([]);
  const loading = ref(false);
  const loadFailed = ref(false);
  const decisions = ref<Record<string, ConflictDecision>>({});
  const runs = ref<Record<string, ConflictRun>>({});
  const applying = ref(false);
  const applyProgress = ref({ finished: 0, total: 0 });

  const conflictCount = computed(() => conflicts.value.length);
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
  }

  async function refreshConflicts() {
    try {
      conflicts.value = await apiEpisodeVersions.listConflicts();
      forgetGone();
      return true;
    } catch {
      return false;
    }
  }

  async function refresh() {
    loading.value = true;
    try {
      const [conflictsOk, nextSwaps] = await Promise.all([
        refreshConflicts(),
        apiEpisodeVersions.listSwaps({ limit: 20 }).catch(() => null),
      ]);
      if (nextSwaps !== null) swaps.value = nextSwaps;
      loadFailed.value = !conflictsOk || nextSwaps === null;
    } finally {
      loading.value = false;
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
      await refresh();
    } finally {
      applying.value = false;
    }
    return outcome;
  }

  return {
    conflicts,
    swaps,
    loading,
    loadFailed,
    conflictCount,
    decisions,
    runs,
    applying,
    applyProgress,
    selected,
    refresh,
    refreshConflicts,
    decide,
    clearDecisions,
    applyDecisions,
  };
});
