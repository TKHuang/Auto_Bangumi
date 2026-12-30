import { describe, expect, it } from 'vitest';
import {
  isOffered,
  requestsFor,
  runBySlot,
  sameDecision,
} from './conflict-batch';
import { makeConflict, makeHeld } from '@/components/episode-versions.fixtures';

const twoHeld = makeConflict({
  reason: 'pre_existing',
  hold_kind: 'same_line',
  removes_files: true,
  held: [makeHeld({ member_id: 21 }), makeHeld({ member_id: 22 })],
  actions: ['keep_both', 'keep_current', 'use_this'],
});

describe('requestsFor', () => {
  it('answers every held release for keep_current and keep_both', () => {
    expect(requestsFor(twoHeld, { kind: 'keep_current' })).toEqual([
      { action: 'keep_current', member_id: 21 },
      { action: 'keep_current', member_id: 22 },
    ]);
    expect(requestsFor(twoHeld, { kind: 'keep_both' })).toEqual([
      { action: 'keep_both', member_id: 21 },
      { action: 'keep_both', member_id: 22 },
    ]);
  });

  it('switches to the one release picked on the right', () => {
    expect(requestsFor(twoHeld, { kind: 'use_this', memberId: 22 })).toEqual([
      { action: 'use_this', member_id: 22 },
    ]);
  });

  it('reparses or dismisses the whole group with one call', () => {
    const parse = makeConflict();
    expect(requestsFor(parse, { kind: 'reparse' })).toEqual([
      { action: 'reparse' },
    ]);
    expect(
      requestsFor(parse, {
        kind: 'assign_episode',
        memberId: 12,
        episodeKey: 'E04',
      })
    ).toEqual([
      { action: 'assign_episode', member_id: 12, episode_key: 'E04' },
    ]);
  });
});

describe('isOffered', () => {
  it('refuses a choice the API did not send or a release not held', () => {
    expect(isOffered(makeConflict(), { kind: 'keep_current' })).toBe(false);
    expect(isOffered(twoHeld, { kind: 'use_this', memberId: 99 })).toBe(false);
    expect(isOffered(twoHeld, { kind: 'use_this', memberId: 21 })).toBe(true);
  });

  it('refuses what the settings or a disabled rule stop, for that release only', () => {
    const blocked = makeConflict({
      ...twoHeld,
      held: [
        makeHeld({
          member_id: 21,
          blocked_actions: {
            keep_current: 'rule_disabled',
            use_this: 'rule_disabled',
          },
        }),
        makeHeld({ member_id: 22 }),
      ],
    });

    expect(isOffered(blocked, { kind: 'use_this', memberId: 21 })).toBe(false);
    expect(isOffered(blocked, { kind: 'use_this', memberId: 22 })).toBe(true);
    // It answers every held release, so one that is stopped stops it.
    expect(isOffered(blocked, { kind: 'keep_current' })).toBe(false);
    expect(isOffered(blocked, { kind: 'keep_both' })).toBe(true);
  });
});

describe('sameDecision', () => {
  it('tells apart switches to two releases', () => {
    expect(
      sameDecision(
        { kind: 'use_this', memberId: 21 },
        { kind: 'use_this', memberId: 22 }
      )
    ).toBe(false);
    expect(sameDecision({ kind: 'keep_both' }, { kind: 'keep_both' })).toBe(
      true
    );
  });
});

describe('runBySlot', () => {
  it('runs slots in parallel lanes and one slot in order', async () => {
    const log: string[] = [];
    let running = 0;
    let peak = 0;
    const items = [
      { slot: 1, name: 'a1' },
      { slot: 2, name: 'b' },
      { slot: 1, name: 'a2' },
      { slot: 3, name: 'c' },
      { slot: 4, name: 'd' },
      { slot: 5, name: 'e' },
    ];
    const slotBusy = new Set<number>();

    await runBySlot({
      items,
      slotOf: (item) => item.slot,
      concurrency: 3,
      work: async (item) => {
        expect(slotBusy.has(item.slot)).toBe(false);
        slotBusy.add(item.slot);
        running += 1;
        peak = Math.max(peak, running);
        await new Promise((resolve) => setTimeout(resolve, 5));
        log.push(item.name);
        running -= 1;
        slotBusy.delete(item.slot);
      },
    });

    expect(peak).toBe(3);
    expect(log.indexOf('a1')).toBeLessThan(log.indexOf('a2'));
    expect([...log].sort()).toEqual(['a1', 'a2', 'b', 'c', 'd', 'e']);
  });
});
