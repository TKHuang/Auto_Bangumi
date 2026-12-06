// @vitest-environment jsdom
/**
 * The version center has one way to answer: every standard action is a pick
 * in `useLedgerBatch`, sent by Apply through `POST /ledger/decisions` or
 * `POST /ledger/answers`. No component may call a one-off endpoint for one
 * (the split that made "Fill with this" and the Needs you buttons go one by
 * one, Item 27). Only answers that need typed input stay their own request:
 * confirm a download's files, assign an episode, look at or bind an old
 * video, and the leftover swaps of before the ledger.
 */
import { describe, expect, it } from 'vitest';
import { apiLedger } from '@/api/ledger';

const ALLOWED = new Set([
  'overview',
  'episode',
  'attention',
  'legacySwaps',
  'decide',
  'answer',
  'confirmFiles',
  'assignEpisode',
  'auditLegacy',
  'bindLegacy',
  'probeSwap',
  'restoreSwap',
  'dismissSwap',
]);

const sources = import.meta.glob(
  [
    '../../components/ledger/*.vue',
    '../../hooks/useLedgerBatch.ts',
    '../../store/ledger.ts',
  ],
  { query: '?raw', import: 'default', eager: true }
) as Record<string, string>;

describe('the version center answers through one batch', () => {
  it('has no one-off endpoint for a standard action', () => {
    expect(Object.keys(apiLedger).filter((key) => !ALLOWED.has(key))).toEqual(
      []
    );
  });

  it('calls no ledger endpoint outside the allowed set from any component', () => {
    const called = new Set<string>();
    for (const source of Object.values(sources)) {
      for (const found of source.matchAll(/apiLedger\.(\w+)/g))
        called.add(found[1]);
    }
    expect(Object.keys(sources).length).toBeGreaterThan(5);
    expect([...called].filter((name) => !ALLOWED.has(name))).toEqual([]);
  });
});
