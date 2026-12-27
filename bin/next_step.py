#!/usr/bin/env python3
"""next_step.py <task_dir> [--json]: state-machine scheduler for the SWE-Need pipeline.

Reads <task_dir>/PIPELINE_STATUS.json and solves/<task>/ and prints the next action:
  SERVER <command>                 a host step (solve, workspace build, or pipeline stage)
  REVIEW <kind>                    an independent reviewer step (prompts/REVIEWER_BRIEF.md filled in),
                                   followed by the pipeline command that applies its output
  DONE <label>                     every current solve is graded, judged, and screened; prints the finalize command if needed
  STOP <decision>                  a rejected task (REJECT_*)
  WAIT <stage>                     a pipeline stage of this task is still running
"""
import json, os, re, shlex, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grades as G

PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = os.environ.get('PG_PYTHON', sys.executable)
N_SOLVES = int(os.environ.get("PG_N_SOLVES", "1"))
PROBE_ON = os.environ.get('PG_PROBE', '0') != '0'
PROBE_RE = re.compile(r'p\d+$')
INHERIT_ON = os.environ.get('PG_FAIR_INHERIT', '1') != '0'
REUSE_ON = os.environ.get('PG_PROBE_REUSE', '1') != '0'


def lang_of(W):
    try: return json.load(open(os.path.join(W, 'ENV.json'))).get('lang') or 'unknown'
    except Exception: return 'unknown'


def brief(kind, W, ws, out, extra=''):
    tid = os.path.basename(W)
    instr = {'audit': 'review.md', 'newtests': 'newtests_review.md', 'fairness': 'fairness.md', 'falsepass': 'falsepass.md'}[kind]
    t = open(os.path.join(PG, 'prompts', 'REVIEWER_BRIEF.md')).read()
    scratch_base = os.environ.get('PG_REVIEW_SCRATCH', os.path.join(PG, 'tmp', 'reviewers'))
    try:
        sys.path.insert(0, os.path.join(PG, 'env'))
        import env as _E
        if _E._shm_ok():
            scratch_base = _E.fast_tmp_dir('rev')
    except Exception:
        pass
    docker_cfg = os.environ.get('PG_DOCKER_CONFIG') or os.environ.get('DOCKER_CONFIG')
    if not docker_cfg and os.path.isfile(os.path.join(PG, 'tools', 'docker', 'config.json')):
        docker_cfg = os.path.join(PG, 'tools', 'docker')
    docker_prefix = ('DOCKER_CONFIG=%s ' % shlex.quote(docker_cfg)) if docker_cfg else ''
    return (t.replace('{PG_ROOT}', PG).replace('{DOCKER_PREFIX}', docker_prefix)
             .replace('{INSTRUCTIONS}', '%s/prompts/%s' % (PG, instr)).replace('{WORKSPACE}', ws).replace('{OUTPUT}', out)
             .replace('{SCRATCH}', '%s/%s_%s' % (scratch_base, tid, kind)).replace('{EXTRA}', extra))


def runs_of(sd):
    if not os.path.isdir(sd): return []
    return sorted(r for r in os.listdir(sd) if '_rg' not in r and not PROBE_RE.match(r) and os.path.exists(os.path.join(sd, r, 'solver.patch'))
                  and os.path.exists(os.path.join(sd, r, 'grade.json')))


def current_runs(st, sd, runs):
    cur = _current_runs(st, sd, runs)
    # An earlier solve that saw the current problem.md and was regraded on current tests counts in the current generation.
    pm = os.path.join(PG, 'tasks', os.path.basename(sd.rstrip('/')), 'repo', 'problem.md')
    try: now = open(pm).read()
    except Exception: return cur
    def seen(r):
        try: return open(os.path.join(sd, r, 'problem_seen.md')).read()
        except Exception: return None
    mt = lambda d: os.path.getmtime(os.path.join(d, 'grade.json'))
    floor = max([mt(os.path.join(sd, r)) for r in cur] + [st.get('resolve_after') or 0])   # tests the current generation was graded on;
    # with no solve after a test fix, the fix time is the floor
    def regraded(r):   # its latest grade ran tests at least as new as the current generation's
        d = G.latest_grade_dir(sd, r); return bool(d) and mt(d) >= floor
    return sorted(set(cur) | {r for r in runs if r not in cur and seen(r) == now and regraded(r)})


def _current_runs(st, sd, runs):
    t0 = lambda r: os.path.getmtime(os.path.join(sd, r, 'grade.json'))
    if st.get('resolve_after'):
        return [r for r in runs if t0(r) >= st['resolve_after']]
    groups = {}
    for r in runs: groups.setdefault(re.match(r'[a-z]*', r).group(0), []).append(r)
    if not groups: return []
    latest = max(groups, key=lambda p: min(t0(r) for r in groups[p]))   # the newest generation of solves
    return sorted(groups[latest])


def next_prefix(st, runs, cur):
    if cur: return re.match(r'[a-z]*', cur[0]).group(0)
    used = {re.match(r'[a-z]*', r).group(0) for r in runs}
    for p in 'vwxyzrstuqonmlkjihgfedcba':
        if p not in used: return p
    return 'r'


def verdict(sd, r):
    d = G.latest_grade_dir(sd, r)
    return (json.load(open(os.path.join(d, 'grade.json'))).get('verdict'), os.path.basename(d)) if d else (None, None)


def probe_state(sd, rid='p1'):
    """todo | running | SOLVED | UNSOLVED | NO_RESULT (the solve ended without a gradable patch, or its grade never came)"""
    d = os.path.join(sd, rid)
    if not os.path.isdir(d): return 'todo'
    if G.latest_grade_dir(sd, rid): return verdict(sd, rid)[0] or 'UNSOLVED'
    rj = os.path.join(d, 'run.json')
    if os.path.exists(rj):
        try: m = json.load(open(rj))
        except Exception: m = {}
        # solve.py grades only a run with a patch, a network probe and docker_rc != 97; a grade missing 2 h after the run is lost
        if not os.path.exists(os.path.join(d, 'solver.patch')) or not m.get('probe') or m.get('docker_rc') == 97 \
                or time.time() - os.path.getmtime(rj) > 7200:
            return 'NO_RESULT'
    return 'running'


def probe_step(W, st, sd, pipe):
    """the difficulty probe before the first audit; None when the audit comes next"""
    ps = probe_state(sd)
    if ps in ('todo', 'running'):   # the runner skips a run whose dir exists (the solve is under way)
        return {'action': 'SERVER', 'what': 'difficulty probe p1 (before the first audit)',
                'command': '%s/solve/run.sh run %s --run-id p1' % (PG, W)}
    if ps == 'SOLVED':
        return {'action': 'REVIEW', 'kind': 'falsepass', 'runs': ['p1'], 'probe': True,
                'prepare': '%s/bin/pgrun.sh falsepass_ws.py %s --runs p1' % (PG, W),
                'brief': brief('falsepass', W, W + '/fp_ws', W + '/fp_ws/falsepass.json',
                               'This is the difficulty probe: p1 solved the task before any audit.'),
                'apply': pipe + ' --from falsepass --report %s/fp_ws/falsepass.json' % W}
    return None   # p1 failed or gave no result: the audit follows and p1 does not count


def probe_reuse(W, sd):
    """-> (True, '') when p1 saw and was graded on exactly what a formal solve would see and be graded on now
 (solve_inputs.reusable; container cpus/memory come from the solve's own environment and are checked again by solve.py reuse)"""
    try:
        sys.path.insert(0, os.path.join(PG, 'solve')); import solve_inputs as SI
        return SI.reusable(W, 'p1', ignore=('cpus', 'mem'))
    except Exception as e:
        return False, 'fingerprint error: %r' % e


def step(W, status=None):
    W = os.path.abspath(W); tid = os.path.basename(W)
    if status is None:
        try:
            with open(os.path.join(W, 'PIPELINE_STATUS.json')) as f:
                status = json.load(f)
        except FileNotFoundError:
            return {'action': 'WAIT', 'stage': 'prep', 'pid': None, 'since': None}
    lang = lang_of(W)
    st = status
    dec = st.get('decision') or ''
    pipe = '%s/bin/pgrun.sh pipeline.py %s %s' % (PG, W, lang)
    rws = '%s/bin/pgrun.sh review_ws.py %s' % (PG, W)
    run = st.get('running')
    if run and os.path.exists('/proc/%s' % run.get('pid')):
        return {'action': 'WAIT', 'stage': run.get('stage'), 'pid': run.get('pid'), 'since': run.get('t')}
    if dec.startswith('REJECT'):
        return {'action': 'STOP', 'decision': dec}
    # gate pre-author / HOLD_ENV tasks on prep_ready; tasks already past host checks (READY_FOR_REVIEW/READY/etc.)
    # must continue through review/solve instead of deadlocking when legacy ENV.json lacks baseline_diags.
    if not dec or dec == 'HOLD_ENV':
        from prep_ready import ready
        if not ready(W, check_runner=True):
            return {'action': 'WAIT', 'stage': 'prep incomplete'}
    if dec == 'HOLD_ENV':
        with open(os.path.join(W, 'ENV.json')) as f:
            prepared = json.load(f).get('prep_ok') is True
        if not prepared:
            return {'action': 'WAIT', 'stage': 'awaiting refreshed environment'}
        stage = 'postauthor' if os.path.isfile(os.path.join(W, 'repo', 'CHAIN.json')) else 'author'
        return {'action': 'SERVER', 'what': 'resume after environment repair', 'command': pipe + ' --from ' + stage}
    if dec == 'REVIEW_INFRA':
        retry = st.get('review_infra') or {}
        if time.time() < retry.get('retry_after', 0):
            return {'action': 'WAIT', 'stage': 'review infrastructure'}
        report = retry.get('review')
        if report and os.path.isfile(report):
            return {'action': 'SERVER', 'what': 'retry host review verification',
                    'command': pipe + ' --from audit --review ' + shlex.quote(report)}
        dec = 'REVIEW_INCOMPLETE'
    # Never proceed to solving when no pipeline decision has been recorded.
    if not dec:
        return {'action': 'STALLED', 'stage': (run or {}).get('stage'), 'pid': (run or {}).get('pid'), 'since': (run or {}).get('t')}
    sd = os.path.join(PG, 'solves', tid)
    if dec == 'READY_FOR_REVIEW' and PROBE_ON and not (st.get('probe') or {}).get('done') \
            and not any(x.get('stage') == 'audit' for x in st.get('stages') or []):
        pr = probe_step(W, st, sd, pipe)
        if pr: return pr
    if dec in ('READY_FOR_REVIEW', 'REVIEW_INCOMPLETE'):   # incomplete review is redone
        return {'action': 'REVIEW', 'kind': 'audit', 'prepare': rws + ' review',
                'brief': brief('audit', W, W + '/review_ws', W + '/review_ws/review.json'),
                'apply': pipe + ' --from audit --review %s/review_ws/review.json' % W}
    if dec == 'TESTFIX_REVIEW':
        req = 'test_fix_unfair.txt' if os.path.exists(W + '/test_fix_unfair.txt') and (st.get('testfix') or {}).get('rounds', 0) > (st.get('testfix') or {}).get('request_start', 1) else 'test_fix.txt'
        return {'action': 'REVIEW', 'kind': 'newtests', 'prepare': rws + ' review',
                'brief': brief('newtests', W, W + '/review_ws', W + '/review_ws/newtests_review.json',
                               'The request is %s/%s; `../testfix_pre/` is %s/testfix_pre/.' % (W, req, W)),
                'apply': pipe + ' --from testreview --review %s/review_ws/newtests_review.json' % W}
    tf = st.get('testfix') or {}
    for rid in tf.get('pending_fairness') or []:   # runs a test round flipped
        return {'action': 'REVIEW', 'kind': 'fairness', 'run': rid, 'prepare': rws + ' fairness %s/solves/%s/%s' % (PG, tid, rid),
                'brief': brief('fairness', W, W + '/fair_ws', W + '/fair_ws/fairness.json', 'The run is %s; new tests flipped it.' % rid),
                'apply': pipe + ' --from fairness --run %s --review %s/fair_ws/fairness.json' % (rid, W)}
    runs = runs_of(sd); cur = current_runs(st, sd, runs)

    need = st.get('n_solves') or (1 if dec.startswith('ACCEPT') else N_SOLVES)
    if len(cur) < need:
        p = next_prefix(st, runs, cur)
        ids = [r for r in os.listdir(sd) if re.fullmatch(p + r'\d+', r)] if os.path.isdir(sd) else []
        pending = sorted(r for r in ids if r not in cur and not os.path.exists(os.path.join(sd, r, 'grade.json')))   # started and not graded yet
        if len(cur) + len(pending) < need:   # the solves of one generation start side by side
            rid = '%s%d' % (p, 1 + max([int(r[len(p):]) for r in ids + cur if r.startswith(p) and r[len(p):].isdigit()] + [0]))
        else:
            rid = pending[0]
        # the first formal solve of a task whose probe p1 ran on unchanged inputs is p1 itself (copied to v1 by
        # solve.py reuse, which checks the fingerprint again and runs a normal solve when it differs); only the first run of the
        # first generation, so pass@1 still counts N_SOLVES runs and the copy goes through the fairness / false-pass lines as a v run
        if REUSE_ON and not cur and not pending and os.path.isdir(os.path.join(sd, 'p1')) \
                and not any(not PROBE_RE.match(d) for d in os.listdir(sd) if not d.startswith('.')):
            ok, why = probe_reuse(W, sd)
            if ok:
                return {'action': 'SERVER', 'what': 'solve 1 of %d: probe p1 stands (inputs unchanged since p1)' % need, 'reuse': 'p1',
                        'command': '%s/solve/run.sh reuse %s --from p1 --run-id %s' % (PG, W, rid)}
        return {'action': 'SERVER', 'what': 'solve %d of %d' % (len(cur) + 1, need),
                'command': '%s/solve/run.sh run %s --run-id %s' % (PG, W, rid)}
    v = {r: verdict(sd, r) for r in cur}
    judged = st.get('fairness') or {}
    def failing(d):
        try: return set(json.load(open(os.path.join(sd, d, 'grade.json'))).get('failing') or [])
        except Exception: return None
    def covered(r, gd):
        now = failing(gd)
        for d in [r] + [x for x in os.listdir(sd) if x.startswith(r + '_rg')]:
            if d in judged and judged[d].get('all_fair') and now is not None and failing(d) is not None and now <= failing(d): return True
        return False
    def grade_of(d):
        try: return json.load(open(os.path.join(sd, d, 'grade.json')))
        except Exception: return None
    def plain(g):   # a grade whose result is only failing tests (no timeout, missing report, missing expected tests or split rerun)
        return bool(g) and g.get('verdict') == 'UNSOLVED' and g.get('reason') == 'tests_failed' and bool(g.get('failing')) \
            and not g.get('timed_out') and not g.get('report_error') and not g.get('missing_expected') and not g.get('split')
    pm = os.path.join(PG, 'tasks', tid, 'repo', 'problem.md')
    try: stmt_now = open(pm).read()
    except Exception: stmt_now = None
    def seen(r):
        try: return open(os.path.join(sd, r, 'problem_seen.md')).read()
        except Exception: return None
    mt = lambda d: os.path.getmtime(os.path.join(sd, d, 'grade.json'))
    def inherit(r, gd):
        # gd takes the verdict of a grade d
        # of another current run when d was judged all fair, both grades ran the same test round (same _rg suffix, d still its
        # run's latest grade, the same test ids, for original grades no test round graded in between) on the statement both runs
        # saw and the task has now, and gd fails a subset of what d failed. Any unfair item or other failures: a review as before
        if not INHERIT_ON or stmt_now is None or seen(r) != stmt_now: return None
        g = grade_of(gd)
        if not plain(g): return None
        sfx = gd[len(r):]
        for d in sorted(judged):
            rec = judged[d]; b = re.sub(r'_rg\d+x*$', '', d)
            if not rec.get('all_fair') or rec.get('unfair') or b == r or b not in cur or d[len(b):] != sfx: continue
            if G.latest_grade_dir(sd, b) != os.path.join(sd, d) or seen(b) != stmt_now: continue
            gj = grade_of(d)
            if not plain(gj) or set(gj.get('tests') or {}) != set(g.get('tests') or {}) or not set(g['failing']) <= set(gj['failing']): continue
            if not sfx:
                lo, hi = sorted((mt(d), mt(gd)))
                if any(re.search(r'_rg\d+x*$', x) and os.path.exists(os.path.join(sd, x, 'grade.json')) and lo <= mt(x) <= hi
                       for x in os.listdir(sd)): continue
            return d
        return None
    inherited = {}
    def fair_ok(r, gd):
        if gd in judged: return bool(judged[gd].get('all_fair'))
        if gd == r and r in judged: return bool(judged[r].get('all_fair'))
        return covered(r, gd)
    for r in cur:
        ver, gd = v[r]
        if ver != 'SOLVED' and not fair_ok(r, gd):
            src = inherit(r, gd)
            if src:
                inherited[gd] = src; continue
            return {'action': 'REVIEW', 'kind': 'fairness', 'run': gd, 'prepare': rws + ' fairness %s/%s' % (sd, gd),
                    'brief': brief('fairness', W, W + '/fair_ws', W + '/fair_ws/fairness.json', 'The run is %s.' % gd),
                    'apply': pipe + ' --from fairness --run %s --review %s/fair_ws/fairness.json' % (gd, W)}
    screened = set((st.get('falsepass') or {}).get('screened') or [])
    pr_info = st.get('probe') or {}
    if pr_info.get('verdict') == 'SOLVED' and pr_info.get('false_pass') == 0 and pr_info.get('done'):
        for r in cur:
            if (grade_of(r) or {}).get('reused_from') == 'p1':
                screened.add(r)
    n_fp = len({tuple(x.get('screened') or x.get('runs') or []) for x in st.get('stages') or [] if x.get('stage') == 'falsepass' and not x.get('probe')})
    todo = [r for r in cur if v[r][0] == 'SOLVED' and r not in screened] if n_fp < 3 else []
    if todo:
        return {'action': 'REVIEW', 'kind': 'falsepass', 'runs': todo,
                'prepare': '%s/bin/pgrun.sh falsepass_ws.py %s --runs %s' % (PG, W, ','.join(todo)),
                'brief': brief('falsepass', W, W + '/fp_ws', W + '/fp_ws/falsepass.json'),
                'apply': pipe + ' --from falsepass --report %s/fp_ws/falsepass.json' % W}
    n = sum(v[r][0] == 'SOLVED' for r in cur)
    label = 'ACCEPT_SOLVED' if n == len(cur) else 'ACCEPT_PARTLY_SOLVED_FAIR' if n else 'ACCEPT_UNSOLVED_FAIR'
    out = {'action': 'DONE', 'label': label, 'pass_at_1': '%d/%d' % (n, len(cur)), 'pass_rate': round(n / len(cur), 3) if cur else None,
           'runs': {r: '%s (%s)' % v[r] for r in cur}}
    if inherited: out['fairness_inherited'] = inherited   # run -> the judged grade whose all-fair verdict it takes
    if st.get('leaks'): out['leaks'] = st['leaks']   # the reviewer's leaks travel with the result (handling is a route decision)
    need_inh = any(k not in judged for k in inherited)
    if dec != label or st.get('pass_at_1', out['pass_at_1']) != out['pass_at_1'] or need_inh:   # legacy tasks record no pass_at_1
        inh_arg = (' --inherited ' + ','.join('%s=%s' % kv for kv in sorted(inherited.items()))) if inherited else ''
        out['apply'] = pipe + ' --from finalize --label %s --pass-at-1 %s%s' % (label, out['pass_at_1'], inh_arg)
    return out


def driver_record(W):
    with open(os.path.join(W, 'PIPELINE_STATUS.json')) as f:
        status = json.load(f)
    next_action = step(W, status)
    action = next_action['action']
    key = '%d %s' % (len(status['stages']), status.get('decision'))
    cmd = next_action.get('command') or next_action.get('apply') or ''
    details = ''
    if action == 'REVIEW':
        details = '%s %s' % (next_action['kind'], next_action.get('run', ''))
    elif action == 'DONE':
        details = '%s %s' % (next_action['label'], next_action['pass_at_1'])
    elif action == 'STOP':
        details = next_action['decision']
    return '\x1f'.join((action, key, cmd, details))


if __name__ == '__main__':
    if '--driver' in sys.argv:
        print(driver_record(sys.argv[1]))
        sys.exit(0)
    s = step(sys.argv[1])
    if '--json' in sys.argv: print(json.dumps(s, indent=1)); sys.exit(0)
    print(s['action'], s.get('kind') or s.get('what') or s.get('label') or s.get('decision') or s.get('stage') or '')
    for k in ('run', 'runs', 'pass_at_1', 'fairness_inherited', 'leaks', 'prepare', 'command', 'apply'):
        if s.get(k): print('  %s: %s' % (k, s[k]))
    if s.get('brief'): print('  brief:\n' + '\n'.join('    ' + l for l in s['brief'].splitlines()))
