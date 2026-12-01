import { useDocumentVisibility, useIntervalFn } from '@vueuse/core';
import { type MaybeRefOrGetter, toValue } from 'vue';

/**
 * Run `callback` every `interval` ms while started and the page is visible.
 * A hidden page stops the timer; coming back runs the callback at once when
 * a full interval passed since the last run, then starts the timer again.
 * `resume` starts it (running the callback at once unless `immediate` is
 * false), `pause` stops it, and `runNow` runs it out of turn.
 */
export function useVisibleInterval(
  callback: () => unknown,
  interval: MaybeRefOrGetter<number>,
  { immediate = true }: { immediate?: boolean } = {}
) {
  const visibility = useDocumentVisibility();
  let started = false;
  let lastRun = Number.NEGATIVE_INFINITY;

  function runNow() {
    lastRun = Date.now();
    callback();
  }

  const timer = useIntervalFn(runNow, interval, { immediate: false });

  function resume() {
    started = true;
    if (!immediate) lastRun = Date.now();
    if (visibility.value === 'hidden') return;
    if (immediate) runNow();
    timer.resume();
  }

  function pause() {
    started = false;
    timer.pause();
  }

  watch(visibility, (state) => {
    if (!started) return;
    if (state === 'hidden') {
      timer.pause();
      return;
    }
    if (Date.now() - lastRun >= toValue(interval)) runNow();
    timer.resume();
  });

  return { resume, pause, runNow, isActive: timer.isActive };
}
