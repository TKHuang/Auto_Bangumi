import { describe, expect, it } from 'vitest';
import { makeDecision } from '@/components/ledger/ledger.fixtures';
import { toDecision, toLedgerError } from '@/utils/ledger-errors';

const refused = makeDecision({
  status: false,
  action: 'rollback',
  result: 'refused',
  code: 'cannot_roll_back',
});

describe('ledger refusals', () => {
  it('reads a 422, which the interceptor rejects as the body itself', () => {
    expect(toDecision(refused)).toEqual(refused);
  });

  it('reads a decision that came inside a 409 or 404 error', () => {
    expect(toDecision({ status: 409, detail: refused })).toEqual(refused);
  });

  it('keeps the message of a refusal that carries no decision', () => {
    const error = {
      status: 409,
      msg_en: 'busy',
      msg_zh: '忙碌中',
      detail: { code: 'op_in_flight', msg_en: 'busy', msg_zh: '忙碌中' },
    };

    expect(toDecision(error)).toBeNull();
    expect(toLedgerError(error)).toEqual({
      status: 409,
      code: 'op_in_flight',
      msg_en: 'busy',
      msg_zh: '忙碌中',
    });
  });

  it('treats a lost connection as an unknown outcome', () => {
    expect(toDecision(new Error('timeout'))).toBeNull();
    expect(toLedgerError(new Error('timeout')).status).toBeNull();
  });
});
