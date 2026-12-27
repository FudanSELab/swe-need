// node:test reporter for polyglot: one JSON line per test with its file and full nesting path (node's junit drops the file).
export default async function* reporter(source) {
  const stacks = new Map();
  for await (const ev of source) {
    const d = ev.data || {};
    if (!['test:start', 'test:pass', 'test:fail'].includes(ev.type)) continue;
    const key = d.file || '';
    const st = stacks.get(key) || []; stacks.set(key, st);
    st[d.nesting] = d.name; st.length = d.nesting + 1;
    if (ev.type === 'test:start') continue;
    const suite = d.details && d.details.type === 'suite';
    const fail = ev.type === 'test:fail';
    if (suite && !fail) continue;                       // suites count only when their own hooks fail
    const err = fail && d.details && d.details.error;
    yield JSON.stringify({
      file: key, name: st.join(' > '), suite,
      status: fail ? 'failed' : (d.skip || d.todo) ? 'skipped' : 'passed',
      error: err ? String((err.cause && (err.cause.message || err.cause)) || err.message || err).slice(0, 800) : undefined,
    }) + '\n';
  }
}
