// @vitest-environment jsdom
import { effectScope, nextTick } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useVisibleInterval } from './useVisibleInterval';

let hidden = false;

async function setHidden(next: boolean) {
  hidden = next;
  document.dispatchEvent(new Event('visibilitychange'));
  await nextTick();
}

function start(interval: number, options?: { immediate?: boolean }) {
  const callback = vi.fn();
  const scope = effectScope();
  const poll = scope.run(() =>
    useVisibleInterval(callback, interval, options)
  )!;
  return { callback, poll, scope };
}

describe('useVisibleInterval', () => {
  beforeEach(() => {
    hidden = false;
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => (hidden ? 'hidden' : 'visible'),
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('runs at once on resume, then every interval', () => {
    const { callback, poll, scope } = start(15_000);
    poll.resume();
    expect(callback).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(45_000);
    expect(callback).toHaveBeenCalledTimes(4);
    scope.stop();
  });

  it('waits a full interval first when not immediate', () => {
    const { callback, poll, scope } = start(30_000, { immediate: false });
    poll.resume();
    expect(callback).not.toHaveBeenCalled();
    vi.advanceTimersByTime(30_000);
    expect(callback).toHaveBeenCalledTimes(1);
    scope.stop();
  });

  it('stops while the page is hidden and catches up when it shows', async () => {
    const { callback, poll, scope } = start(15_000);
    poll.resume();
    await setHidden(true);
    vi.advanceTimersByTime(120_000);
    expect(callback).toHaveBeenCalledTimes(1);

    await setHidden(false);
    expect(callback).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(15_000);
    expect(callback).toHaveBeenCalledTimes(3);
    scope.stop();
  });

  it('does not run again on showing when the last run is recent', async () => {
    const { callback, poll, scope } = start(15_000);
    poll.resume();
    await setHidden(true);
    vi.advanceTimersByTime(5_000);
    await setHidden(false);
    expect(callback).toHaveBeenCalledTimes(1);
    scope.stop();
  });

  it('stays stopped across visibility changes after pause', async () => {
    const { callback, poll, scope } = start(15_000);
    poll.resume();
    poll.pause();
    await setHidden(true);
    vi.advanceTimersByTime(60_000);
    await setHidden(false);
    vi.advanceTimersByTime(60_000);
    expect(callback).toHaveBeenCalledTimes(1);
    scope.stop();
  });

  it('waits for the page to show when started hidden', async () => {
    hidden = true;
    const { callback, poll, scope } = start(15_000);
    poll.resume();
    vi.advanceTimersByTime(60_000);
    expect(callback).not.toHaveBeenCalled();
    await setHidden(false);
    expect(callback).toHaveBeenCalledTimes(1);
    scope.stop();
  });
});
