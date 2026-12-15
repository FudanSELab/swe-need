import { describe, expect, test } from 'vitest';
import { load, run } from './helpers.ts';

describe('toCamelCase', () => {
  test('[S1.R1] joins separated words in camel case', async () => {
    const f = await load('toCamelCase');
    expect(typeof f).toBe('function');
    const cases: [string, string][] = [
      ['hello world', 'helloWorld'],
      ['Hello_World-foo bar', 'helloWorldFooBar'],
      ['tab\tseparated\nlines\vand\fmore\rwords', 'tabSeparatedLinesAndMoreWords'],
      ['  leading and trailing  ', 'leadingAndTrailing'],
      ['double__dash--gap', 'doubleDashGap'],
      ['already', 'already'],
      ['', ''],
      ['___', ''],
      ['fooBarBaz', 'fooBarBaz'],
      ['FooBar', 'fooBar'],
    ];
    for (const [input, expected] of cases) {
      expect(run(f(), input)).toBe(expected);
    }
  });
  test('[S1.R2] treats acronym runs as one lowercase word and keeps digits attached', async () => {
    const f = await load('toCamelCase');
    expect(typeof f).toBe('function');
    const cases: [string, string][] = [
      ['parseURLValue', 'parseUrlValue'],
      ['HTTPServer', 'httpServer'],
      ['item2Name', 'item2Name'],
      ['HTTP2Request', 'http2Request'],
      ['version 2 beta', 'version2Beta'],
      ['getID', 'getId'],
      ['élan vital', 'élanVital'],
      ['ÉCOLE normale', 'écoleNormale'],
      ['a1b2 c3', 'a1b2C3'],
    ];
    for (const [input, expected] of cases) {
      expect(run(f(), input)).toBe(expected);
    }
  });
  test('[S1.R3] is a transformation action named to_camel_case', async () => {
    const f = await load('toCamelCase');
    expect(typeof f).toBe('function');
    const a = f();
    expect(a.kind).toBe('transformation');
    expect(a.type).toBe('to_camel_case');
    expect(a.async).toBe(false);
    expect(a.reference).toBe(f);
  });
});
