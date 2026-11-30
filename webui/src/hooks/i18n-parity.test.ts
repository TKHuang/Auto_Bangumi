import { describe, expect, it } from 'vitest';
import en from '@/i18n/en.json';
import zhCN from '@/i18n/zh-CN.json';

function keys(node: unknown, prefix = ''): string[] {
  if (typeof node !== 'object' || node === null) return [prefix];
  return Object.entries(node).flatMap(([key, value]) =>
    keys(value, prefix ? `${prefix}.${key}` : key)
  );
}

describe('i18n', () => {
  it.each(['versions', 'config.manage_set', 'sidebar'])(
    '%s has the same keys in English and Chinese',
    (path) => {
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
    }
  );
});
