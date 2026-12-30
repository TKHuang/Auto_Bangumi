import { describe, expect, it } from 'vitest';
import {
  cardState,
  errorKey,
  filterGroups,
  mikanDate,
  remedyOf,
  sortDayGroups,
  subgroupAbState,
} from '@/utils/mikan';
import type { AbRule, MikanCard, MikanSubgroup } from '#/mikan';

function rule(over: Partial<AbRule> = {}): AbRule {
  return {
    bangumi_id: 1,
    subgroup_id: 583,
    group_name: 'ANi',
    active: true,
    deleted: false,
    pending_review: false,
    unsubscribed: false,
    source_type: 'mikan_aggregate',
    rss_id: 1,
    ...over,
  };
}

function card(over: Partial<MikanCard> = {}): MikanCard {
  return {
    bangumi_id: 4031,
    title: '天是红河岸',
    poster_path: null,
    poster_url: null,
    update_date: '2026/11/25',
    mikan_subscribed: false,
    ab_rules: [],
    ...over,
  };
}

describe('cardState', () => {
  it('names the subtitle group of each active rule', () => {
    const one = cardState(
      card({ ab_rules: [rule({ group_name: 'ANi' })] }),
      true
    );
    expect([one.activeRules, one.activeGroups]).toEqual([1, ['ANi']]);
  });

  it('flags a show Mikan subscribes but AutoBangumi turned off', () => {
    const disabled = rule({ active: false, deleted: true });
    expect(
      cardState(card({ mikan_subscribed: true, ab_rules: [disabled] }), true)
    ).toMatchObject({
      mikan: true,
      ab: 'disabled',
      outOfSync: true,
    });
  });

  it('flags a MyBangumi rule whose show Mikan no longer subscribes', () => {
    expect(cardState(card({ ab_rules: [rule()] }), true).outOfSync).toBe(true);
  });

  it('does not flag a single feed, or a page that cannot know Mikan’s side', () => {
    expect(
      cardState(card({ ab_rules: [rule({ source_type: 'single_rss' })] }), true)
        .outOfSync
    ).toBe(false);
    expect(cardState(card({ ab_rules: [rule()] }), false).outOfSync).toBe(
      false
    );
  });

  it('tells an unsubscribed show from a disabled one', () => {
    const gone = rule({ active: false, deleted: true, unsubscribed: true });
    expect(cardState(card({ ab_rules: [gone] }), true).ab).toBe('unsubscribed');
    const both = [gone, rule({ bangumi_id: 2, active: false, deleted: true })];
    expect(cardState(card({ ab_rules: both }), true).ab).toBe('disabled');
  });
});

describe('subgroupAbState', () => {
  const base = {
    ab_bangumi_id: 7,
    ab_active: false,
    ab_unsubscribed: false,
  } as MikanSubgroup;
  it('reads the subgroup’s rule', () => {
    expect(subgroupAbState({ ...base, ab_bangumi_id: null })).toBe('none');
    expect(subgroupAbState({ ...base, ab_active: true })).toBe('active');
    expect(subgroupAbState({ ...base, ab_unsubscribed: true })).toBe(
      'unsubscribed'
    );
    expect(subgroupAbState(base)).toBe('disabled');
  });
});

describe('filterGroups', () => {
  const groups = [
    { day_of_week: 0, label: '星期日', cards: [card({ bangumi_id: 1 })] },
    {
      day_of_week: 8,
      label: 'OVA',
      cards: [card({ bangumi_id: 2, mikan_subscribed: true })],
    },
    {
      day_of_week: 1,
      label: '星期一',
      cards: [card({ bangumi_id: 3, ab_rules: [rule()] })],
    },
  ];

  it('starts the week on Monday and ends with movies and OVA', () => {
    expect(sortDayGroups(groups).map((g) => g.day_of_week)).toEqual([1, 0, 8]);
  });

  it('keeps one day, or only what Mikan or AutoBangumi follows', () => {
    expect(
      filterGroups(groups, { day: 8, onlySubscribed: false }).map(
        (g) => g.day_of_week
      )
    ).toEqual([8]);
    const followed = filterGroups(groups, { day: null, onlySubscribed: true });
    expect(followed.flatMap((g) => g.cards.map((c) => c.bangumi_id))).toEqual([
      3, 2,
    ]);
  });
});

describe('mikanDate', () => {
  it('reads Mikan’s start date like its other dates', () => {
    expect(mikanDate('7/7/2026')).toBe('2026/07/07');
    expect(mikanDate('2026/11/25')).toBe('2026/11/25');
    expect(mikanDate(null)).toBe('—');
  });
});

describe('errors', () => {
  const err = (error_code: string | null, status = 409) => ({
    status,
    error_code: error_code as never,
    msg_en: '',
    msg_zh: '',
  });

  it('sends a login problem to the settings, never a logout', () => {
    expect(remedyOf(err('mikan_auth_failed'))).toBe('login');
    expect(remedyOf(err('mikan_login_required'))).toBe('login');
  });

  it('offers a retry for an unreachable Mikan and for no answer at all', () => {
    expect(remedyOf(err('mikan_unreachable', 502))).toBe('retry');
    expect(remedyOf(err(null, 0))).toBe('retry');
  });

  it('words known codes itself and leaves the rest to the server', () => {
    expect(errorKey(err('mikan_unexpected', 502))).toBe(
      'mikan.errors.mikan_unexpected'
    );
    expect(errorKey(err('invalid_query', 422))).toBeNull();
  });

  it('leaves to the server what is known after a change Mikan did', () => {
    for (const code of ['local_changed', 'local_failed', 'op_in_flight']) {
      expect(errorKey({ ...err(code), remote: 'unsubscribed' })).toBeNull();
    }
  });

  it('does not blame Mikan when AutoBangumi itself gave no answer', () => {
    expect(errorKey(err(null, 0))).toBe('mikan.errors.no_answer');
    expect(errorKey({ ...err(null, 0), remote_state: 'unknown' })).toBe(
      'mikan.errors.no_answer_change'
    );
  });

  it('words a request a newer one of the same show overtook', () => {
    expect(errorKey(err('superseded', 409))).toBe('mikan.errors.superseded');
  });

  it('never says nothing changed on Mikan when a sent change went unanswered', () => {
    for (const code of ['mikan_unreachable', 'mikan_unexpected']) {
      expect(errorKey({ ...err(code, 502), remote_state: 'unknown' })).toBe(
        'mikan.errors.remote_unknown'
      );
    }
    // The server's message names both: the login, and what is not known.
    expect(
      errorKey({ ...err('mikan_auth_failed'), remote_state: 'unknown' })
    ).toBeNull();
  });
});
