import { readFileSync, readdirSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { TRADITIONAL_ONLY } from '@/utils/traditional-chars';

const src = new URL('../', import.meta.url);

function strings(node: unknown, prefix = ''): [string, string][] {
  if (typeof node === 'string') return [[prefix, node]];
  if (typeof node !== 'object' || node === null) return [];
  return Object.entries(node).flatMap(([key, value]) =>
    strings(value, prefix ? `${prefix}.${key}` : key)
  );
}

const traditionalIn = (text: string) =>
  [...new Set(text)].filter((char) => TRADITIONAL_ONLY.has(char)).join('');

describe('zh-CN is written in simplified Chinese', () => {
  it('has no traditional character in zh-CN.json', () => {
    const zhCN = JSON.parse(
      readFileSync(new URL('../i18n/zh-CN.json', import.meta.url), 'utf8')
    );
    const found = strings(zhCN)
      .map(([key, text]) => [key, traditionalIn(text)])
      .filter(([, chars]) => chars)
      .map(([key, chars]) => `${key}: ${chars}`);
    expect(found).toEqual([]);
  });

  // Text the WebUI shows that is not in a locale file. Tests and fixtures
  // are left out: they quote torrent names, which are often traditional.
  it('has no traditional character in the WebUI source', () => {
    const files = readdirSync(src, { recursive: true, encoding: 'utf8' })
      .filter((file) => /\.(vue|ts|tsx)$/.test(file))
      .filter((file) => !/\.(test|fixtures)\.ts$/.test(file))
      .filter((file) => !file.endsWith('traditional-chars.ts'));
    const found = files.flatMap((file) =>
      readFileSync(new URL(file, src), 'utf8')
        .split('\n')
        .map((line, index) => [index + 1, traditionalIn(line)] as const)
        .filter(([, chars]) => chars)
        .map(([line, chars]) => `${file}:${line}: ${chars}`)
    );
    expect(found).toEqual([]);
  });
});
