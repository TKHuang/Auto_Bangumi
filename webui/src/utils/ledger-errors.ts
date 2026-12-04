import type { LedgerDecision } from '#/ledger';

export interface LedgerError {
  status: number | null;
  code: string | null;
  msg_en: string;
  msg_zh: string;
}

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * The decision a refused request carried. The axios interceptor rejects a 422
 * with the body itself and every other status with `{ status, detail }`.
 */
export function toDecision(error: unknown): LedgerDecision | null {
  const outer = record(error);
  if (!outer) return null;
  for (const body of [outer, record(outer.detail)]) {
    if (
      body &&
      typeof body.result === 'string' &&
      typeof body.action === 'string'
    ) {
      return body as unknown as LedgerDecision;
    }
  }
  return null;
}

export function toLedgerError(error: unknown): LedgerError {
  const outer = record(error) ?? {};
  const body = record(outer.detail) ?? outer;
  const text = (value: unknown) => (typeof value === 'string' ? value : '');
  return {
    status: typeof outer.status === 'number' ? outer.status : null,
    code: text(body.code) || null,
    msg_en: text(body.msg_en),
    msg_zh: text(body.msg_zh),
  };
}
