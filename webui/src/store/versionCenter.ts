import type { VersionConflict, VersionSwapRecord } from '#/episode-version';

export const useVersionCenterStore = defineStore('versionCenter', () => {
  const conflicts = ref<VersionConflict[]>([]);
  const swaps = ref<VersionSwapRecord[]>([]);
  const loading = ref(false);
  const loadFailed = ref(false);

  const conflictCount = computed(() => conflicts.value.length);

  async function refreshConflicts() {
    try {
      conflicts.value = await apiEpisodeVersions.listConflicts();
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

  return {
    conflicts,
    swaps,
    loading,
    loadFailed,
    conflictCount,
    refresh,
    refreshConflicts,
  };
});
