import { describe, expect, test } from 'vitest';
import { parse, pipe, string } from '../../src/index.ts';
import { load, run } from './helpers.ts';

describe('case actions', () => {
  test('[E2E.R1] all four actions agree on the words of the same input', async () => {
    const names = ['toCamelCase', 'toSnakeCase', 'toKebabCase', 'toPascalCase'];
    const fs: any[] = [];
    for (const n of names) fs.push(await load(n));
    expect(fs.every((f) => typeof f === 'function')).toBe(true);
    for (const input of ['some_long-name With parseHTTPRequest2Go', 'Another Example_text', 'xMLHttpRequest']) {
      const snake = run(fs[1](), input);
      const kebab = run(fs[2](), input);
      expect(kebab).toBe(snake.split('_').join('-'));
      const words = snake.split('_');
      expect(run(fs[0](), input)).toBe(words.map((w, i) => (i ? w[0].toUpperCase() + w.slice(1) : w)).join(''));
      expect(run(fs[3](), input)).toBe(words.map((w) => w[0].toUpperCase() + w.slice(1)).join(''));
    }
  });
  test('[E2E.R2] the actions compose inside a pipe', async () => {
    const snake = await load('toSnakeCase');
    const camel = await load('toCamelCase');
    expect(typeof snake).toBe('function');
    expect(typeof camel).toBe('function');
    const schema = pipe(string(), snake(), camel());
    expect(parse(schema, 'Hello big_World')).toBe('helloBigWorld');
  });
});
