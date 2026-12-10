import { describe, expect, it } from 'vitest';

// The homepage card's X/Y exists so the owner sees PikPak errors at a glance,
// the moment the page opens, and sees a re-download at once
// (docs/agents/card-status.md). These read the sources so a change that
// brings back the slow second request, or drops the polling or the
// re-download refresh, fails here even when no behavior test covers it.

const sources = import.meta.glob(
  ['./**/*.ts', './**/*.vue', '!./**/*.test.ts'],
  { query: '?raw', import: 'default', eager: true }
) as Record<string, string>;

const source = (path: string) => {
  const found = sources[path];
  if (found === undefined) throw new Error(`no source ${path}`);
  return found;
};

describe('the homepage card status', () => {
  it('is read with the list, never from a second endpoint', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(50);
    const callers = Object.entries(sources)
      .filter(([, text]) => text.includes('completion-status'))
      .map(([path]) => path);
    expect(callers).toEqual([]);
    expect(source('./api/bangumi.ts')).not.toContain('getCompletionStatus');
  });

  it('is read again every minute while the homepage is visible', () => {
    const page = source('./pages/index/bangumi.vue');
    expect(page).toContain('useVisibleInterval(');
    expect(page).toContain('HOME_POLL = 60_000');
  });

  it('is read again at once after a re-download', () => {
    const torrents = source('./components/ab-bangumi-torrents.vue');
    expect(
      torrents.match(/useBangumiStore\(\)\.getAll\(\{ force: true \}\)/g)
    ).toHaveLength(2);
  });
});
