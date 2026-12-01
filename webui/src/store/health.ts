import type { MikanHealth } from '../api/health';

export const useHealthStore = defineStore('health', () => {
  const mikan = ref<MikanHealth | null>(null);
  const interval = ref(30_000);

  async function refresh() {
    try {
      mikan.value = await apiHealth.mikan();
    } catch {
      // keep last-known on error
    }
  }

  const poll = useVisibleInterval(refresh, interval);

  function startPolling(intervalMs = 30_000) {
    interval.value = intervalMs;
    poll.resume();
  }

  function stopPolling() {
    poll.pause();
  }

  return { mikan, refresh, startPolling, stopPolling };
});
