import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// Read the files as written: the i18n plugin compiles imported locale JSON
// into message ASTs, whose shape differs from message to message.
const readLocale = (name: string): unknown =>
  JSON.parse(readFileSync(new URL(`../i18n/${name}`, import.meta.url), 'utf8'));
const en = readLocale('en.json');
const zhCN = readLocale('zh-CN.json');

function keys(node: unknown, prefix = ''): string[] {
  if (typeof node !== 'object' || node === null) return [prefix];
  return Object.entries(node).flatMap(([key, value]) =>
    keys(value, prefix ? `${prefix}.${key}` : key)
  );
}

describe('i18n', () => {
  it.each([
    'versions',
    'ledger',
    'config.jellyfin_set',
    'config.manage_set',
    'sidebar',
    'mikan',
  ])('%s has the same keys in English and Chinese', (path) => {
    const pick = (root: unknown) =>
      path
        .split('.')
        .reduce<unknown>(
          (node, part) =>
            typeof node === 'object' && node !== null
              ? Reflect.get(node, part)
              : undefined,
          root
        );
    expect(keys(pick(zhCN)).sort()).toEqual(keys(pick(en)).sort());
  });
});
