import { getCurrentScope, onScopeDispose } from 'vue';
import type { Shown } from '#/shown';

/** The 409 a change gets when the page it came from is out of date. */
export const STALE_VIEW = 'stale_view';

const EVENT = 'stale-view';
const pages = new EventTarget();

/** True for a rejected request the server refused as `stale_view`. */
export function isStaleView(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false;
  const e = error as {
    error_type?: string;
    error_code?: string;
    detail?: { error_type?: string; error_code?: string };
  };
  return [
    e.error_type,
    e.error_code,
    e.detail?.error_type,
    e.detail?.error_code,
  ].includes(STALE_VIEW);
}

/** Tell every page listening that what it shows is out of date. */
export function announceStaleView() {
  pages.dispatchEvent(new Event(EVENT));
}

/**
 * Reload what a page shows when a change from it was refused as stale.
 * Stops listening with the component or effect scope that called it.
 */
export function onStaleView(reload: () => void) {
  const listener = () => reload();
  pages.addEventListener(EVENT, listener);
  const stop = () => pages.removeEventListener(EVENT, listener);
  if (getCurrentScope()) onScopeDispose(stop);
  return stop;
}

/** The `Shown` of cards as a list showed them. */
export function cardsShown(
  cards: Iterable<{ id: number; version?: number | null }>
): Shown {
  const shown: Record<string, number> = {};
  for (const card of cards) {
    if (typeof card.version === 'number') shown[String(card.id)] = card.version;
  }
  return { cards: shown };
}
