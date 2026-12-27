#!/usr/bin/env python3
"""Smoke test of the Python path (not a task): base vs reference of sqlite-utils#754 with one importlib test.  usage: py_smoke.py <workdir>"""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import pgcommon as C
task = C.Task(sys.argv[1])
os.makedirs(task.repo + '/tests/benchmark', exist_ok=True)
open(task.repo + '/tests/benchmark/test_s1.py', 'w').write('''import importlib

def test_S1_R1_migrations_module_exists():
    mod = importlib.import_module("sqlite_utils.migrations") if importlib.util.find_spec("sqlite_utils.migrations") else None
    assert mod is not None, "no migrations module"
    assert getattr(mod, "Migrations", None) is not None
''')
sel = set(task.units)
gold, _ = C.apply_units(task, sel)
base = C.apply_units(task, set())[0]
trees = C.Trees(task)
try:
    out = {}
    for name, f in (('base', base), ('gold', gold)):
        r = C.run_variant(task, trees, f, baseline=task.env.get('baseline_diags'), label=name)
        out[name] = {k: r[k] for k in ('built', 'tests', 'kinds', 'unit_errors', 'diagnostics', 'total_s')}
    print(json.dumps(out, indent=1)[:2500])
finally:
    trees.close()
