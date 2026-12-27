// Per-test runner for lib0-style test suites (yjs). usage: yjs_runner.mjs <out.json> [tests/x.tests.js ...]
// Test modules come from tests/index.js (`import * as X from './y.tests.js'`). Output {"<file>::<test>": status}.
import { readFileSync, writeFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
const [out, ...files] = process.argv.slice(2)
process.argv.length = 2  // keep lib0 arg parser quiet
const l0 = JSON.parse(readFileSync('/src/node_modules/lib0/package.json', 'utf8'))
let tp = (l0.exports || {})['./testing'] || './testing.js'   // resolve via the package exports map (path differs across lib0 versions)
if (typeof tp !== 'string') tp = tp.import?.default || tp.import || tp.default
if (typeof tp !== 'string') tp = tp.default
const T = await import(pathToFileURL('/src/node_modules/lib0/' + tp).href)
const idx = readFileSync('/src/tests/index.js', 'utf8')
const mods = [...idx.matchAll(/import \* as (\w+) from '\.\/([^']+)'/g)].map(m => [m[1], 'tests/' + m[2]])
  .filter(([, f]) => !files.length || files.includes(f))
const res = {}
let i = 0
for (const [name, f] of mods) {
  let mod
  try { mod = await import(pathToFileURL('/src/' + f).href) } catch (e) { console.log('IMPORT ERROR', f, e && e.message); res[f + '::<module>'] = 'error'; continue }
  for (const fn of Object.keys(mod)) {
    if (!(fn.startsWith('test') && typeof mod[fn] === 'function')) continue
    let ok = false
    try { ok = await T.run(name, fn, mod[fn], i++, 1e6) } catch (e) { console.log('RUNNER ERROR', e && e.message) }
    res[f + '::' + fn] = ok ? 'passed' : 'failed'
  }
}
writeFileSync(out, JSON.stringify(res))
process.exit(Object.values(res).every(s => s === 'passed') ? 0 : 1)
