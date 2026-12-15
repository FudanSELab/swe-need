import { describe, expect, test } from 'vitest';
import { load, run } from './helpers.ts';

describe('toPascalCase', () => {
  test('[S4.R1] capitalizes every word and joins them directly', async () => {
    const f = await load('toPascalCase');
    expect(typeof f).toBe('function');
    const cases: [string, string][] = [
      ['hello world', 'HelloWorld'],
      ['hello_world-foo bar', 'HelloWorldFooBar'],
      ['parseURLValue', 'ParseUrlValue'],
      ['item2Name', 'Item2Name'],
      ['élan vital', 'ÉlanVital'],
      ['  x  ', 'X'],
      ['', ''],
    ];
    for (const [input, expected] of cases) {
      expect(run(f(), input)).toBe(expected);
    }
  });
  test('[S4.R2] is a transformation action named to_pascal_case', async () => {
    const f = await load('toPascalCase');
    expect(typeof f).toBe('function');
    const a = f();
    expect(a.kind).toBe('transformation');
    expect(a.type).toBe('to_pascal_case');
    expect(a.reference).toBe(f);
  });
});
