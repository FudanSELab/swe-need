import { describe, expect, test } from 'vitest';
import { parse, pipe, string, toLowerCase, toUpperCase } from '../../src/index.ts';

describe('existing actions', () => {
  test('[KEEP.R1] existing transformation actions keep working in a pipe', () => {
    expect(parse(pipe(string(), toLowerCase()), 'AbC')).toBe('abc');
    expect(parse(pipe(string(), toUpperCase()), 'AbC')).toBe('ABC');
  });
});
