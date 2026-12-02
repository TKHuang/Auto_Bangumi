import { describe, expect, it, vi } from 'vitest';
import {
  announceStaleView,
  cardsShown,
  isStaleView,
  onStaleView,
} from '@/utils/stale-view';

describe('isStaleView', () => {
  it('knows the refusal by its error_type, error_code or body', () => {
    expect(isStaleView({ status: 409, error_type: 'stale_view' })).toBe(true);
    expect(isStaleView({ status: 409, error_code: 'stale_view' })).toBe(true);
    expect(
      isStaleView({ status: 409, detail: { error_code: 'stale_view' } })
    ).toBe(true);
  });

  it('is not any other conflict', () => {
    expect(isStaleView({ status: 409, error_type: 'version_conflict' })).toBe(
      false
    );
    expect(isStaleView(undefined)).toBe(false);
    expect(isStaleView('stale_view')).toBe(false);
  });
});

describe('cardsShown', () => {
  it('keys each card by id with the version the page loaded', () => {
    expect(
      cardsShown([
        { id: 3, version: 7 },
        { id: 4, version: 1 },
      ])
    ).toEqual({ cards: { '3': 7, '4': 1 } });
  });

  it('leaves out a card it never read a version of, so the server refuses', () => {
    expect(cardsShown([{ id: 3 }, { id: 4, version: null }])).toEqual({
      cards: {},
    });
  });
});

describe('onStaleView', () => {
  it('reloads on every refusal until it stops listening', () => {
    const reload = vi.fn();
    const stop = onStaleView(reload);

    announceStaleView();
    announceStaleView();
    stop();
    announceStaleView();

    expect(reload).toHaveBeenCalledTimes(2);
  });
});
