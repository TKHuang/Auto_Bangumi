export const useProgramStore = defineStore('program', () => {
  // The status is polled slowly, so read it again right after a change.
  const { refreshStatus } = useAppInfo();
  const opts = { onFinally: refreshStatus };
  const { execute: start } = useApi(apiProgram.start, opts);
  const { execute: pause } = useApi(apiProgram.stop, opts);
  const { execute: shutdown } = useApi(apiProgram.shutdown, opts);
  const { execute: restart } = useApi(apiProgram.restart, opts);
  const { execute: resetRule } = useApi(apiBangumi.resetAll);

  return {
    start,
    pause,
    shutdown,
    restart,
    resetRule,
  };
});
