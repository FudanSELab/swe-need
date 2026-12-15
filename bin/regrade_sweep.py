#!/usr/bin/env python3
"""regrade_sweep.py <task_dir>...: regrade every current failing run with the current grader (11-16: two-pass grading).
Each run goes to <run>_rg<next>; next_step.py then judges only failures that no earlier fair judgement covers."""
import json, os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grades as G, next_step as N
PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = os.environ.get('PG_PYTHON', sys.executable)
for W in sys.argv[1:]:
    W = os.path.abspath(W); tid = os.path.basename(W); sd = os.path.join(PG, 'solves', tid)
    st = json.load(open(os.path.join(W, 'PIPELINE_STATUS.json')))
    runs = N.runs_of(sd); cur = N.current_runs(st, sd, runs)
    for r in cur:
        d = G.latest_grade_dir(sd, r)
        g = json.load(open(os.path.join(d, 'grade.json')))
        if g.get('verdict') == 'SOLVED' or 'flaky' in g: continue   # passing, or already graded with two passes
        rid = '%s_rg%d' % (r, G.next_round(sd))
        subprocess.call(['nice', '-n', '10', PY, os.path.join(PG, 'solve', 'solve.py'), 'grade', W, '--run-id', rid,
                         '--patch', os.path.join(sd, r, 'solver.patch')], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        g2 = json.load(open(os.path.join(sd, rid, 'grade.json')))
        print(tid, r, os.path.basename(d), len(g.get('failing') or []), '->', rid, g2.get('verdict'), len(g2.get('failing') or []), 'flaky', len(g2.get('flaky') or []), flush=True)
