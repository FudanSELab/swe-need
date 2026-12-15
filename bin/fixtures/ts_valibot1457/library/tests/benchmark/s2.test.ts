import { describe, expect, test } from 'vitest';
import { load, run } from './helpers.ts';

const sep = '_';

describe('toSnakeCase', () => {
  test('[S2.R1] joins the lowercase words with a separator', async () => {
    const f = await load('toSnakeCase');
    expect(typeof f).toBe('function');
    const cases: [string, string[]][] = [
      ['hello world', ['hello', 'world']],
      ['Hello_World-foo bar', ['hello', 'world', 'foo', 'bar']],
      ['helloWorld', ['hello', 'world']],
      ['parseURLValue', ['parse', 'url', 'value']],
      ['item2Name', ['item2', 'name']],
      ['  padded\tinput  ', ['padded', 'input']],
      ['single', ['single']],
      ['', []],
    ];
    for (const [input, words] of cases) {
      expect(run(f(), input)).toBe(words.join(sep));
    }
  });
  test('[S2.R2] is a transformation action named to_snake_case', async () => {
    const f = await load('toSnakeCase');
    expect(typeof f).toBe('function');
    const a = f();
    expect(a.kind).toBe('transformation');
    expect(a.type).toBe('to_snake_case');
    expect(a.reference).toBe(f);
  });
});
