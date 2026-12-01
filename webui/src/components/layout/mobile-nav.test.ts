import { describe, expect, it } from 'vitest';
import { moreSignal, splitMobileNav } from './mobile-nav';

const items = [
  { id: 1, path: '/bangumi' },
  { id: 2, path: '/calendar', hidden: true },
  { id: 3, path: '/rss' },
  { id: 12, path: '/mikan', dot: () => false },
  { id: 4, path: '/player' },
  { id: 6, path: '/log' },
  { id: 7, path: '/config' },
  { id: 8, path: '/series' },
  { id: 9, path: '/pending-resolution' },
  { id: 10, path: '/merge-history' },
  { id: 11, path: '/version-center', badge: () => 3 },
];

describe('splitMobileNav', () => {
  it('keeps four entries in the bar and every other visible one reachable', () => {
    const { bar, more } = splitMobileNav(items, [4]);
    expect(bar.map((i) => i.path)).toEqual([
      '/bangumi',
      '/rss',
      '/mikan',
      '/config',
    ]);
    expect(more.map((i) => i.path)).toEqual([
      '/log',
      '/series',
      '/pending-resolution',
      '/merge-history',
      '/version-center',
    ]);
    const reachable = [...bar, ...more].map((i) => i.path).sort();
    const visible = items
      .filter((i) => !i.hidden && i.id !== 4)
      .map((i) => i.path)
      .sort();
    expect(reachable).toEqual(visible);
  });

  it('carries the badge of a hidden entry and shows active on its page', () => {
    const { more } = splitMobileNav(items, [4]);
    expect(moreSignal(more, '/series')).toEqual({
      active: true,
      badge: 3,
      dot: false,
    });
    expect(moreSignal(more, '/bangumi').active).toBe(false);
  });
});
