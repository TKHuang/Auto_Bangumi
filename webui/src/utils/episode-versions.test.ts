import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import {
  formatFileSize,
  formatLocalTime,
  isSlotSwapping,
  normalizeEpisodeKey,
  oldFileKey,
  orderedActions,
  parseUtcIso,
  swapStage,
  toVersionApiError,
} from './episode-versions';
import { makeSwap } from '@/components/episode-versions.fixtures';
import type { EpisodeSlot } from '#/episode-version';

const slot: EpisodeSlot = {
  slot_id: 1,
  slot_version: 2,
  series_id: 1,
  season: 1,
  episode_key: 'E06',
  label: '第 6 集',
  official_name: 'Show S01E06',
  state: 'auto',
  needs_attention: false,
  auto_paused: false,
  active: { member_id: 1, label: '初版 #1' },
  pinned_member_id: null,
  version_count: 1,
  replaced_count: 0,
  held_count: 0,
  newer_available: false,
  swap: null,
};

describe('parseUtcIso', () => {
  it('reads a time without a zone as UTC', () => {
    expect(parseUtcIso('2026-11-09T02:23:00')?.getTime()).toBe(
      Date.UTC(2026, 10, 9, 2, 23)
    );
  });

  it('keeps microseconds to the millisecond', () => {
    expect(parseUtcIso('2026-11-30T09:42:33.011896')?.getTime()).toBe(
      Date.UTC(2026, 10, 30, 9, 42, 33, 11)
    );
  });

  it('honours a zone the string already has', () => {
    expect(parseUtcIso('2026-11-09T10:23:00+08:00')?.getTime()).toBe(
      Date.UTC(2026, 10, 9, 2, 23)
    );
  });

  it('returns null for nothing or garbage', () => {
    expect(parseUtcIso(null)).toBeNull();
    expect(parseUtcIso('not a time')).toBeNull();
  });
});

describe('formatLocalTime in Asia/Taipei', () => {
  const original = process.env.TZ;
  beforeAll(() => {
    process.env.TZ = 'Asia/Taipei';
  });
  afterAll(() => {
    process.env.TZ = original;
  });

  it('shows the UTC time in the local zone', () => {
    const now = new Date(Date.UTC(2026, 10, 30));
    expect(formatLocalTime('2026-11-09T02:23:00', now)).toBe('11/09 10:23');
  });

  it('crosses midnight into the next local day', () => {
    const now = new Date(Date.UTC(2026, 10, 30));
    expect(formatLocalTime('2026-11-09T18:30:00', now)).toBe('11/10 02:30');
  });

  it('adds the year when it is not this year', () => {
    const now = new Date(Date.UTC(2026, 10, 30));
    expect(formatLocalTime('2025-07-28T05:35:00', now)).toBe(
      '2025/07/28 13:35'
    );
  });

  it('shows a dash for a missing time', () => {
    expect(formatLocalTime(null)).toBe('—');
  });
});

describe('helpers', () => {
  it('formats sizes in binary units and hides an unknown size', () => {
    expect(formatFileSize(129_793_802)).toBe('123.78 MiB');
    expect(formatFileSize(0)).toBe('—');
    expect(formatFileSize(null)).toBe('—');
  });

  it('maps each swap step to one of the three steps shown', () => {
    expect(swapStage('requested')).toBe(1);
    expect(swapStage('fetching')).toBe(1);
    expect(swapStage('staged')).toBe(2);
    expect(swapStage('old_retired')).toBe(3);
    expect(swapStage('placed')).toBe(3);
  });

  it.each([
    ['timeout', null, null, 'safe'],
    ['name_taken', 'a:0', 'delete', 'old_deleted'],
    ['source_dead', 'a:0', 'delete', 'old_maybe_deleted'],
    ['source_lost', 'a:0', 'delete', 'old_deleted'],
    ['downloader_error', 'a:0', 'delete', 'old_deleted'],
    ['in_use_not_held', null, null, 'safe'],
    ['same_file', null, null, 'safe'],
    ['source_lost', null, null, 'none_deleted'],
    ['cannot_see_disk', 'a:0', 'delete', 'safe'],
    ['name_taken', 'VN1', 'trash', 'old_in_trash'],
  ] as const)(
    'says what became of the old file after %s with %s %s',
    (error_code, retired_file_id, retired_action, key) => {
      expect(
        oldFileKey(
          makeSwap({
            step: 'failed',
            error_code,
            retired_file_id,
            retired_action,
          })
        )
      ).toBe(`versions.failed.${key}`);
    }
  );

  it('treats a slot with an unfinished swap as swapping', () => {
    expect(isSlotSwapping(slot)).toBe(false);
    expect(isSlotSwapping({ ...slot, state: 'pinned_swapping' })).toBe(true);
    const failed = {
      ...slot,
      state: 'pinned_unfinished' as const,
      swap: {
        swap_id: 3,
        step: 'failed' as const,
        trigger: 'manual_switch' as const,
        error_code: 'source_dead' as const,
        error_detail: null,
      },
    };
    expect(isSlotSwapping(failed)).toBe(false);
  });

  it('orders the offered actions and never adds one', () => {
    expect(orderedActions(['dismiss', 'reparse', 'assign_episode'])).toEqual([
      'reparse',
      'assign_episode',
      'dismiss',
    ]);
    expect(orderedActions(['keep_both'])).toEqual(['keep_both']);
    expect(orderedActions([])).toEqual([]);
  });

  it('normalizes episode keys the resolve API accepts', () => {
    expect(normalizeEpisodeKey('E4')).toBe('E04');
    expect(normalizeEpisodeKey(' e12 ')).toBe('E12');
    expect(normalizeEpisodeKey('7')).toBe('E07');
    expect(normalizeEpisodeKey('sp1')).toBe('SP01');
    expect(normalizeEpisodeKey('E6.5')).toBe('E06.5');
    expect(normalizeEpisodeKey('movie')).toBe('MOVIE');
    expect(normalizeEpisodeKey('S01E04')).toBeNull();
    expect(normalizeEpisodeKey('')).toBeNull();
  });

  it('reads the error type of a rejected call of any shape', () => {
    expect(
      toVersionApiError({
        status: 409,
        msg_en: 'stale',
        msg_zh: '過期',
        error_type: 'version_conflict',
      })
    ).toEqual({
      errorType: 'version_conflict',
      msg_en: 'stale',
      msg_zh: '過期',
    });
    expect(toVersionApiError(new Error('x'))).toEqual({
      errorType: null,
      msg_en: '',
      msg_zh: '',
    });
    expect(toVersionApiError(undefined).errorType).toBeNull();
  });
});
