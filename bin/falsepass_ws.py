#!/usr/bin/env python3
"""falsepass_ws.py <workdir> [--runs r1,r2] [--backtest <tests.tgz>]: build the false-pass screen's workspace (11-16) for prompts/falsepass.md.

<workdir>/fp_ws/ = the review workspace of review_ws.py (repo/ = reference + tests, base/, problem.md, CHAIN.json, tests/,
lang_notes.md, run_ref_tests.sh, run_tests_in.sh) plus
  cands/<run>/   base + the graded production patch of every solve whose latest grade is SOLVED
  runs.txt       those runs, with the statement each run saw (problem_seen.md) when it differs from problem.md
  probes/        empty; the screen writes its drivers and probe tests here
--backtest (11-16 calibration): use each run's original grade and replace tests/ with the test files of a snapshot tarball
(e.g. prestrength.tgz), so the screen sees the task as it was before a strengthening round.
Prints the workspace path, or exits 3 when the task has no passing solve (nothing to screen).
"""
import json, os, shutil, subprocess, sys

PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.dirname(os.path.abspath(__file__))


sys.path.insert(0, HERE)
import grades as G


def latest_grade(sd, run):
    d = G.latest_grade_dir(sd, run)   # 11-16: newest non-voided grade (shared with pipeline.regrade)
    return os.path.join(d or os.path.join(sd, run), 'grade.json')


def main():
    W = os.path.abspath(sys.argv[1]); tid = os.path.basename(W)
    bt = sys.argv[sys.argv.index('--backtest') + 1] if '--backtest' in sys.argv else None
    only = set(sys.argv[sys.argv.index('--runs') + 1].split(',')) if '--runs' in sys.argv else None   # next_step.py: current generation
    sd = os.path.join(PG, 'solves', tid)
    runs = []
    for r in sorted(os.listdir(sd)) if os.path.isdir(sd) else []:
        if '_rg' in r or not os.path.exists(os.path.join(sd, r, 'solver.patch')) or (only and r not in only): continue
        g = os.path.join(sd, r, 'grade.json') if bt else latest_grade(sd, r)
        if os.path.exists(g) and json.load(open(g)).get('verdict') == 'SOLVED':
            runs.append((r, os.path.dirname(g)))
    if not runs:
        print('no passing solve for %s' % tid, file=sys.stderr); sys.exit(3)
    ws = subprocess.check_output([sys.executable, os.path.join(HERE, 'review_ws.py'), W, 'review'], universal_newlines=True).strip().splitlines()[-1]
    out = os.path.join(W, 'fp_ws')
    if os.path.exists(out): subprocess.call(['rm', '-rf', out])
    os.rename(ws, out)
    # review_ws.py writes paths of review_ws into its scripts only through $0, so the move keeps them working
    os.makedirs(os.path.join(out, 'cands')); os.makedirs(os.path.join(out, 'probes'))
    if bt:
        tdir = os.path.join(out, 'tests'); shutil.rmtree(tdir); os.makedirs(tdir)
        names = subprocess.check_output(['tar', 'tzf', bt], universal_newlines=True).split()
        keep = [n for n in names if not n.endswith('/') and n not in ('problem.md', 'CHAIN.json', 'check.json') and ('test' in n.lower() or 'bench' in n.lower())]
        subprocess.check_call(['tar', 'xzf', bt, '-C', tdir] + keep)
        for f in ('problem.md', 'CHAIN.json'):
            if f in names: subprocess.check_call('tar xzf %s -O %s > %s' % (bt, f, os.path.join(out, f)), shell=True)
        rp = os.path.join(out, 'repo'); os.remove(rp)           # the live repo holds the later tests: rebuild the snapshot's reference
        shutil.copytree(os.path.join(out, 'base'), rp, symlinks=True)   # 11-26: keep links as links (just3247l: dangling www/man links)
        subprocess.check_call(['tar', 'xzf', bt, '-C', rp])
        open(os.path.join(out, 'run_ref_tests.sh'), 'w').write('#!/bin/bash\n# run the snapshot tests on the snapshot reference\nH=$(cd "$(dirname "$0")" && pwd); SRC=$(cd "$H/repo" && pwd)\nT=$(mktemp -d %s/tmp/fpref-XXXX); rsync -a --exclude=.git --link-dest="$SRC" "$SRC/" "$T/"\n"$H/run_tests_in.sh" "$T"; rc=$?; rm -rf "$T"; exit $rc\n' % PG)
        os.chmod(os.path.join(out, 'run_ref_tests.sh'), 0o755)
    cur = open(os.path.join(out, 'problem.md')).read()
    lines = []
    for r, gd in runs:
        c = os.path.join(out, 'cands', r)
        shutil.copytree(os.path.join(out, 'base'), c, symlinks=True)
        patch = os.path.join(gd, 'candidate.patch')
        if not os.path.exists(patch): patch = os.path.join(sd, r, 'solver.patch')
        subprocess.check_call(['git', 'init', '-q'], cwd=c)
        subprocess.check_call(['git', 'apply', '--whitespace=nowarn', patch], cwd=c)
        shutil.rmtree(os.path.join(c, '.git'), ignore_errors=True)
        seen = os.path.join(sd, r, 'problem_seen.md')
        note = ''
        if os.path.exists(seen) and open(seen).read() != cur:
            shutil.copy(seen, os.path.join(out, 'cands', r + '.problem_seen.md'))
            note = '  (saw a different statement: cands/%s.problem_seen.md)' % r
        lines.append('%s  graded %s%s' % (r, os.path.basename(gd), note))
    open(os.path.join(out, 'runs.txt'), 'w').write('\n'.join(lines) + '\n')
    # 12-01: behaviours a review found needed but untested, deferred to this screen (pipeline.py audit, uncovered_open)
    try: unc = json.load(open(os.path.join(W, 'PIPELINE_STATUS.json'))).get('uncovered_open') or []
    except Exception: unc = []
    if unc: open(os.path.join(out, 'UNCOVERED.json'), 'w').write(json.dumps(unc, indent=1))
    # 11-16: one way to run a probe as a hidden test (screeners improvised their own runners before)
    open(os.path.join(out, 'run_probe_in.sh'), 'w').write(
        '#!/bin/bash\n# usage: run_probe_in.sh <tree> <probe test file> <hidden test path under tests/>\n'
        '# clones <tree> via hardlinks (skipping .git), adds the hidden tests, replaces <hidden test path> with the probe file, runs the suite\n'
        'set -e\nH=$(cd "$(dirname "$0")" && pwd); SRC=$(cd "$1" && pwd); T=$(mktemp -d %s/tmp/fprobe-XXXX)\n'
        'rsync -a --exclude=.git --link-dest="$SRC" "$SRC/" "$T/"\n'
        '(cd "$H/tests" && find . -type f | while read -r f; do mkdir -p "$T/$(dirname "$f")"; cp --remove-destination "$f" "$T/$f"; done)\n'
        'mkdir -p "$T/$(dirname "$3")" && cp --remove-destination "$2" "$T/$3"\n'
        '%s/bin/pgrun.sh run_tree.py %s "$T"; rc=$?; rm -rf "$T"; exit $rc\n' % (PG, PG, W))
    os.chmod(os.path.join(out, 'run_probe_in.sh'), 0o755)
    print(out)


if __name__ == '__main__':
    main()
