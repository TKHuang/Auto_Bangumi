import type { ApiMessage, RenameConflict } from '#/episode-version';

function field(source: object, key: string): unknown {
  return key in source ? Reflect.get(source, key) : undefined;
}

function isNullable<T>(
  value: unknown,
  isT: (item: unknown) => item is T
): value is T | null {
  return value === null || isT(value);
}

function isNumber(value: unknown): value is number {
  return typeof value === 'number';
}

function isString(value: unknown): value is string {
  return typeof value === 'string';
}

function isRenameConflict(value: unknown): value is RenameConflict {
  if (typeof value !== 'object' || value === null) return false;
  return (
    isNumber(field(value, 'torrent_id')) &&
    isNullable(field(value, 'bangumi_id'), isNumber) &&
    isString(field(value, 'bangumi_title')) &&
    isString(field(value, 'torrent_name')) &&
    isNullable(field(value, 'torrent_hash'), isString) &&
    isNullable(field(value, 'conflict_target'), isString) &&
    ['conflict', 'error', undefined].includes(
      field(value, 'status') as string | undefined
    ) &&
    (field(value, 'error') === undefined ||
      isNullable(field(value, 'error'), isString))
  );
}

/** The `GET /bangumi/rename-conflicts` body; throws on anything else, such as a login page served with 200. */
export function parseRenameConflicts(body: unknown): RenameConflict[] {
  const conflicts =
    typeof body === 'object' && body !== null
      ? field(body, 'conflicts')
      : undefined;
  if (!Array.isArray(conflicts) || !conflicts.every(isRenameConflict)) {
    throw new Error('Unexpected reply from GET /bangumi/rename-conflicts');
  }
  return conflicts.map((conflict) => ({
    ...conflict,
    status: conflict.status ?? 'conflict',
    error: conflict.error ?? null,
  }));
}

/** The `{ msg_en, msg_zh }` receipt of a write; throws when the reply is not one. */
export function parseApiMessage(body: unknown): ApiMessage {
  if (typeof body !== 'object' || body === null) {
    throw new Error('Unexpected reply: not a JSON object');
  }
  const msgEn = field(body, 'msg_en');
  const msgZh = field(body, 'msg_zh');
  if (!isString(msgEn) && !isString(msgZh)) {
    throw new Error('Unexpected reply: no msg_en or msg_zh');
  }
  return {
    msg_en: isString(msgEn) ? msgEn : '',
    msg_zh: isString(msgZh) ? msgZh : '',
  };
}
