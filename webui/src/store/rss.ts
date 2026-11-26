import type { RSS } from '#/rss';
import {
  getPendingReviewSources,
  getPendingReviewTotal,
} from '@/components/layout/pending-review';

export const useRSSStore = defineStore('rss', () => {
  const rss = ref<RSS[]>([]);
  const selectedRSS = ref<number[]>([]);
  const pendingCounts = ref<Record<number, number>>({});
  let pendingRefresh: Promise<void> | null = null;
  let pendingRefreshRequested = false;
  // Several callers refresh the list at once (subscribe, cancel, page load).
  // A reply older than the one already shown is dropped, so a slow old reply
  // never brings back a deleted RSS or hides a new one; a newer request that
  // fails does not hide an older reply that succeeded.
  let listRequest = 0;
  let appliedRequest = 0;
  const deletedAfterRequest = new Map<number, number>();
  const pendingCountConcurrency = 4;

  const pendingReviewSources = computed(() =>
    getPendingReviewSources(rss.value, pendingCounts.value)
  );
  const pendingReviewTotal = computed(() =>
    getPendingReviewTotal(pendingReviewSources.value)
  );

  async function getAll(options?: { silent?: boolean }) {
    const request = ++listRequest;
    const res = await apiRSS.get(options);
    if (request < appliedRequest) return;
    appliedRequest = request;
    // A request sent before an RSS was deleted may still list it.
    const current = res.filter(
      (e) => (deletedAfterRequest.get(e.id) ?? 0) < request
    );

    function sort(arr: RSS[]) {
      return arr.sort((a, b) => b.id - a.id);
    }

    const enabled = sort(current.filter((e) => e.enabled));
    const disabled = sort(current.filter((e) => !e.enabled));

    rss.value = [...enabled, ...disabled];
    const listed = new Set(rss.value.map(({ id }) => id));
    if (selectedRSS.value.some((id) => !listed.has(id))) {
      selectedRSS.value = selectedRSS.value.filter((id) => listed.has(id));
    }
  }

  // An RSS deleted now leaves the list at once, and replies to requests sent
  // before the delete never bring it back; the rest of those replies (an RSS
  // subscribed meanwhile) still show.
  function forgetDeleted(id: number) {
    deletedAfterRequest.set(id, listRequest);
    rss.value = rss.value.filter((e) => e.id !== id);
    selectedRSS.value = selectedRSS.value.filter((selected) => selected !== id);
  }

  async function deleteOne(id: number, file = false) {
    const res = await apiRSS.delete(id, file, true);
    forgetDeleted(id);
    return res;
  }

  // A batch delete that succeeds removed every listed feed. One that fails
  // partway is told apart only by the reread after it.
  async function deleteFeeds(ids: number[], file = false) {
    const res = await apiRSS.deleteMany(ids, file);
    for (const id of ids) forgetDeleted(id);
    return res;
  }

  async function refreshListAndPending() {
    await getAll();
    await refreshPendingCounts(true);
  }

  async function updatePendingCounts() {
    const snapshot = [...rss.value];
    const results: Array<{ id: number; count: number }> = [];

    for (
      let index = 0;
      index < snapshot.length;
      index += pendingCountConcurrency
    ) {
      const batch = snapshot.slice(index, index + pendingCountConcurrency);
      results.push(
        ...(await Promise.all(
          batch.map(async (item) => {
            try {
              const res = await apiRSS.getPendingCount(item.id);
              return { id: item.id, count: res.pending_count };
            } catch {
              return { id: item.id, count: pendingCounts.value[item.id] ?? 0 };
            }
          })
        ))
      );
    }

    const currentIds = new Set(rss.value.map(({ id }) => id));
    pendingCounts.value = Object.fromEntries(
      results
        .filter(({ id }) => currentIds.has(id))
        .map(({ id, count }) => [id, count])
    );

    if (
      snapshot.length !== currentIds.size ||
      snapshot.some(({ id }) => !currentIds.has(id))
    ) {
      pendingRefreshRequested = true;
    }
  }

  async function refreshPendingCounts(force = false) {
    if (pendingRefresh) {
      if (force) pendingRefreshRequested = true;
      return pendingRefresh;
    }

    pendingRefresh = (async () => {
      do {
        pendingRefreshRequested = false;
        await updatePendingCounts();
      } while (pendingRefreshRequested);
    })();

    try {
      await pendingRefresh;
    } finally {
      pendingRefresh = null;
    }
  }

  const opts = {
    showMessage: true,
    async onSuccess() {
      selectedRSS.value = [];
      await refreshAfterMutation();
    },
  };
  // A batch delete commits feed by feed, so one that fails partway has
  // deleted some feeds already: read the list again. Not after a 401, where
  // the read would fail too and show a second error. The read is silent: the
  // delete has shown its error, and a server that is down fails both.
  const deleteOpts = {
    ...opts,
    onError(error: { status?: number } | undefined) {
      if (error?.status !== 401) void refreshAfterMutation({ silent: true });
    },
  };

  async function refreshAfterMutation(options?: { silent?: boolean }) {
    try {
      await getAll(options);
      await refreshPendingCounts(true);
    } catch (error) {
      console.error('[RSS] Failed to refresh after mutation:', error);
    }
  }

  const { execute: updateRSS } = useApi(apiRSS.update, opts);
  const { execute: disableRSS } = useApi(apiRSS.disableMany, opts);
  const { execute: deleteRSS } = useApi(deleteFeeds, deleteOpts);
  const { execute: enableRSS } = useApi(apiRSS.enableMany, opts);
  const { execute: refreshRSS } = useApi(apiRSS.refresh, opts);

  const disableSelected = () => disableRSS(selectedRSS.value);
  const deleteSelected = (file = false) => deleteRSS(selectedRSS.value, file);
  const enableSelected = () => enableRSS(selectedRSS.value);

  return {
    rss,
    selectedRSS,
    pendingCounts,
    pendingReviewSources,
    pendingReviewTotal,

    getAll,
    forgetDeleted,
    deleteOne,
    refreshListAndPending,
    refreshPendingCounts,
    updateRSS,
    disableRSS,
    deleteRSS,
    enableRSS,
    refreshRSS,
    disableSelected,
    deleteSelected,
    enableSelected,
  };
});
