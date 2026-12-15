#!/usr/bin/env python3
"""Broken-variant validation of the checker (scaffolding).  usage: broken.py <workdir-with-passing-fixture> <variant>
variants (ts_valibot1457): fake_edge | weak_test | late_symbol    (go_expr811): dangling_import
Copies the workspace to <workdir>_<variant>, breaks it, runs materialize/check and prints their FAILURES."""
import json, os, re, shutil, subprocess, sys
W, V = os.path.abspath(sys.argv[1]), sys.argv[2]
D = W + '_' + V
shutil.rmtree(D, ignore_errors=True)
shutil.copytree(W, D, symlinks=True)
bin_ = os.path.dirname(os.path.abspath(__file__)) + '/..'
py = sys.executable
env = dict(os.environ)
chain_p = D + '/repo/CHAIN.json'
chain = json.load(open(chain_p))
step = lambda i: [s for s in chain['steps'] if s['id'] == i][0]
extra_m, extra_c, run_check, run_mat = ['--allow-shallow'], ['--allow-shallow', '--no-mutation'], True, True
if V == 'fake_edge':
    step('S2')['depends_on'] = ['S1', 'S3']
elif V == 'weak_test':
    p = D + '/repo/library/tests/benchmark/s3.test.ts'
    t = open(p).read()
    t = re.sub(r"(\[S3\.R2\][^\n]*\n)(.*?)(\n  \}\);)", lambda m: m.group(1) + "    expect(1).toBe(1);" + m.group(3), t, flags=re.S)
    open(p, 'w').write(t)
elif V == 'late_symbol':
    step('S1')['units'].remove('U012'); step('S4')['units'].append('U012'); run_check = False
elif V == 'dangling_import':
    # U001 only removes the unicode/utf8 import of file/error.go; the code that stops using it (U002) stays in S3.
    # Without S3 the file package lacks its import, so every earlier test that loads `file` would fail.
    extra_m, extra_c = [], ['--no-mutation']
    env['PG_NO_CLEANUP'] = '1' if len(sys.argv) > 3 and sys.argv[3] == 'nocleanup' else ''
    step('S3')['units'].remove('U001'); step('S2')['units'].append('U001')
    p = D + '/repo/benchmark/s2/s2_test.go'
    t = open(p).read()
    t = t.replace('import (\n\t"testing"\n', 'import (\n\t"testing"\n\n\t"github.com/expr-lang/expr/file"\n', 1)
    t = t.replace('r := ring.New[int](chunk)\n\t\t\tif v, ok := r.Dequeue()', 'r := ring.New[int](chunk)\n\t\t\t_ = file.NewSource("x").String()\n\t\t\tif v, ok := r.Dequeue()', 1)
    open(p, 'w').write(t)
else:
    sys.exit('unknown variant')
json.dump(chain, open(chain_p, 'w'), indent=1)
def run(script, args):
    r = subprocess.run([py, bin_ + '/' + script, D] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, env=env, cwd=bin_)
    print('$ %s %s\n%s' % (script, ' '.join(args), r.stdout[-2500:]))
if run_mat: run('materialize.py', extra_m)
if run_check: run('check.py', extra_c + ['--json', D + '/check.json'])
