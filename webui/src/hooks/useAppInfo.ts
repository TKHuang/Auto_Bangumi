import type { QueueWarning } from '@/api/program';
import { createSharedComposable } from '@vueuse/core';

const STATUS_INTERVAL = 15_000;

export const useAppInfo = createSharedComposable(() => {
  const { isLoggedIn } = useAuth();
  const running = ref<boolean>(false);
  const version = ref<string>('');
  const queueWarnings = ref<QueueWarning[]>([]);

  function getStatus() {
    if (isLoggedIn.value) {
      apiProgram
        .status()
        .then((res) => {
          running.value = res.status;
          version.value = res.version;
          queueWarnings.value = res.queue_warnings ?? [];
        })
        .catch(() => {
          // keep the last status; the next poll tries again
        });
    }
  }

  const {
    pause: offUpdate,
    resume: onUpdate,
    runNow: refreshStatus,
  } = useVisibleInterval(getStatus, STATUS_INTERVAL);

  return {
    running,
    version,
    queueWarnings,

    onUpdate,
    offUpdate,
    refreshStatus,
  };
});
