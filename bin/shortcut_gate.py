#!/usr/bin/env python3
"""shortcut_gate.py <workdir> [<shortcut.patch>]: rerun the reviewer's shortcut on the host and measure it (12-01).

The derivability review reports a shortcut (the cheapest change that passes the tests) and saves it as shortcut.patch; REJECT_SHALLOW
used to rest on the reviewer's own fields (shortcut_passes_all, shortcut_meets_statement, shortcut_skips). boa4836w (a 34-line JS
polyfill passing 25/25 and skipping all 5 sub-tasks) and psd579w reached the solver that way. This script builds the tree a reviewer
builds (review_ws.py: `base/` = git archive HEAD of the task repository, + shortcut.patch, + the hidden tests copied in as
run_tests_in.sh copies them), runs it through run_tree.py exactly as run_tests_in.sh does, and prints one JSON line:
  {passed, total, pass_frac, effective_lines, gold_effective_lines, ratio, built, prod_files, ...}
effective_lines: pgcommon.effective_lines over the shortcut's changed production lines (removed vs added hunk lines at their own token
density; test files and the hidden-test overlay excluded); effective_lines_file: the same over whole files, as materialize.py measures
the reference (gold_effective_lines, from <workdir>/materialize.json); ratio = effective_lines / gold_effective_lines.
total = max(tests reported, n_tests of the newest host check), so a test file that breaks into one suite entry cannot raise pass_frac.
The patch defaults to <workdir>/review_ws/shortcut.patch, else <workdir>/reviewed_last/shortcut.patch. Exit 0 measured, 2 not measured
(the JSON then carries `error`)."""
import json, os, shutil, subprocess, sys, tempfile, time
BIN = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BIN, 'pgcommon.py')): BIN = os.path.join(os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'bin')   # staged copy outside bin/
sys.path.insert(0, BIN)
import pgcommon as C
import units as U
from common import is_test

SKIP = ('CHAIN.json', 'problem.md', 'check.json')   # review_ws.py: what the tests/ directory leaves out


def default_patch(W):
    for p in ('review_ws/shortcut.patch', 'reviewed_last/shortcut.patch'):
        if os.path.isfile(os.path.join(W, p)): return os.path.join(W, p)
    return None


def n_tests_check(W):
    """test count of the newest host check"""
    cs = sorted((os.path.join(W, f) for f in os.listdir(W) if f.startswith('check_') and f.endswith('.json')), key=os.path.getmtime, reverse=True)
    for cj in cs:
        try: n = json.load(open(cj)).get('n_tests')
        except Exception: n = None
        if isinstance(n, int) and n > 0: return n, os.path.basename(cj)
    return None, None


def size(task, patch, tree, tset):
    """-> production size of the applied shortcut"""
    pairs, hunks, prod, other, added = [], [], [], [], 0
    for f in U.parse_diff(open(patch, errors='replace').read()):
        p = f['path']
        if f.get('binary') or p in tset or f['old_path'] in tset or is_test(p) or p.endswith(SKIP):
            other.append(p); continue
        old = task.base_read(f['old_path']) if f['status'] != 'A' else None
        fp = os.path.join(tree, p)
        new = open(fp, errors='replace').read() if f['status'] != 'D' and os.path.isfile(fp) else None
        pairs.append((old, new)); prod.append(p); added += sum(len(h['added']) for h in f['hunks'])
        rm = [l[1:] for h in f['hunks'] for l in h['text'].split('\n')[1:] if l.startswith('-')]
        hunks.append(('\n'.join(rm), '\n'.join(h['new_lines'][k] for h in f['hunks'] for k in sorted(h['new_lines']))))
    return {'effective_lines': C.effective_lines(task.lang, hunks) if hunks else 0,
            'effective_lines_file': C.effective_lines(task.lang, pairs) if pairs else 0,
            'added_lines': added, 'prod_files': prod, 'excluded_files': other}


def measure(W, patch, keep=False):
    W = os.path.abspath(W); t0 = time.time()
    out = {'task': os.path.basename(W), 'patch': patch}
    if not patch or not os.path.isfile(patch): return dict(out, error='no shortcut.patch')
    task = C.Task(W)
    try: gold = json.load(open(os.path.join(W, 'materialize.json'))).get('effective_lines')
    except Exception: gold = None
    out['gold_effective_lines'] = gold
    tests = [f for f in task.overlay_files() if not f.endswith(SKIP)]
    root = tempfile.mkdtemp(prefix='scgate-', dir=os.environ.get('PG_SCGATE_TMP', C.TMP))   # removed in finally
    tree = os.path.join(root, 'tree')
    try:
        os.makedirs(tree)
        # review_ws.py base/: the base repository without the reference
        subprocess.check_call('git -C %s archive HEAD | tar -x -C %s' % (task.repo, tree), shell=True)
        subprocess.check_call(['git', 'init', '-q'], cwd=tree)
        a = subprocess.run(['git', 'apply', '--whitespace=nowarn', os.path.abspath(patch)], cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if a.returncode != 0: return dict(out, error='shortcut.patch does not apply: ' + (a.stderr or a.stdout).strip()[:400])
        out.update(size(task, patch, tree, set(tests)))
        out['ratio'] = round(out['effective_lines'] / gold, 3) if gold else None
        # run_tests_in.sh: copy the hidden tests in at their repository paths, then run_tree.py on the tree
        for f in tests:
            src = os.path.join(task.repo, f)
            if not os.path.isfile(src): continue
            dst = os.path.join(tree, f); os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.lexists(dst): os.unlink(dst)
            shutil.copy(src, dst)
        rj = os.path.join(root, 'run.json')
        r = subprocess.run([os.path.join(BIN, 'pgrun.sh'), 'run_tree.py', W, tree, '--json', rj], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=int(os.environ.get('PG_SCGATE_TIMEOUT', '3600')))
        try: res = json.load(open(rj))
        except Exception: return dict(out, error='run_tree.py wrote no result (rc %s): %s' % (r.returncode, r.stdout.strip()[-600:]))
        ts = res.get('tests') or {}
        if not ts: return dict(out, error='no test results: ' + r.stdout.strip()[-600:], built=res.get('built'))
        passed = sum(v == 'passed' for v in ts.values())
        nchk, chk = n_tests_check(W)
        total = max(len(ts), nchk or 0)
        out.update(passed=passed, total=total, run_tests=len(ts), n_tests_check=nchk, check_file=chk, pass_frac=round(passed / total, 3),
                   built=res.get('built'), failing=sorted(k for k, v in ts.items() if v != 'passed')[:12])
        return out
    except subprocess.TimeoutExpired:
        return dict(out, error='test run timed out')
    except Exception as ex:
        return dict(out, error='%s: %s' % (type(ex).__name__, str(ex)[:400]))
    finally:
        out['seconds'] = round(time.time() - t0, 1)
        if not keep: shutil.rmtree(root, ignore_errors=True)


def main():
    if len(sys.argv) < 2: raise SystemExit(__doc__)
    W = os.path.abspath(sys.argv[1])
    patch = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 else default_patch(W)
    r = measure(W, patch, keep=bool(os.environ.get('PG_SCGATE_KEEP')))
    print(json.dumps(r, sort_keys=True))
    sys.exit(2 if r.get('error') else 0)


if __name__ == '__main__':
    main()
