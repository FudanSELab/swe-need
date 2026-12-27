// load/import check: dynamic-import every .js/.mjs under the given dirs; print `file:line: msg` per failure, exit 1 if any
import { readdirSync, statSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
const walk = (d, out = []) => {
  for (const f of readdirSync(d)) {
    if (f === 'node_modules' || f === '__tests__' || f === 'tests' || f === 'test') continue
    const p = join(d, f)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.m?js$/.test(f) && !/\.(test|spec)\.m?js$/.test(f)) out.push(p)
  }
  return out
}
let bad = 0
for (const dir of process.argv.slice(2)) {
  for (const f of walk(resolve(dir))) {
    try { await import(pathToFileURL(f).href) } catch (e) {
      bad++
      const m = /([^\s(]+):(\d+)(?::\d+)?\)?$/m.exec(String(e.stack).split('\n').find(l => l.includes(f) && /:\d+/.test(l)) || '')
      console.log(`${m ? m[1].replace('file://', '') : f}:${m ? m[2] : 1}: ${e.name}: ${String(e.message).split('\n')[0]}`)
    }
  }
}
process.exit(bad ? 1 : 0)
