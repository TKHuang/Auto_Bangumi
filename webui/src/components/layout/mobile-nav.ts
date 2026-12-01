/**
 * The phone's bottom bar has room for four entries and a "more" button
 * (each about 72px on a 360-400px screen). Home, RSS, Mikan and settings
 * stay in the bar; every other visible entry goes in the "more" sheet,
 * whose button carries their badge or dot and shows active while one of
 * them is the page shown.
 */
export interface NavEntry {
  id: number;
  path: string;
  hidden?: boolean;
  badge?: () => number;
  dot?: () => boolean;
}

export const MOBILE_BAR_IDS = [1, 3, 12, 7];

export function splitMobileNav<T extends NavEntry>(
  items: T[],
  excluded: number[] = []
): { bar: T[]; more: T[] } {
  const shown = items.filter((i) => !i.hidden && !excluded.includes(i.id));
  const bar = MOBILE_BAR_IDS.map((id) => shown.find((i) => i.id === id)).filter(
    (i): i is T => i !== undefined
  );
  const more = shown.filter((i) => !MOBILE_BAR_IDS.includes(i.id));
  return { bar, more };
}

export function moreSignal(more: NavEntry[], currentPath: string) {
  return {
    active: more.some((i) => i.path === currentPath),
    badge: more.reduce((sum, i) => sum + (i.badge ? i.badge() : 0), 0),
    dot: more.some((i) => (i.dot ? i.dot() : false)),
  };
}
