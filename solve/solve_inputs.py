#!/usr/bin/env python3
"""solve_inputs.py: the fingerprint of everything a solve sees and its grade uses (12-01, probe reuse).

fingerprint(task_dir) -> {key: value}; two solves of one task with equal fingerprints ran the same solver on the same task and were
graded on the same tests, so the difficulty probe p1 can stand as formal solve 1 (next_step.py, solve.py reuse).
  prompt     sha256 of the solver prompt (fixed preamble + repo/problem.md)
  base_tree  git tree of repo HEAD (the solver container gets `git archive HEAD`; the grade applies the patch to the same base)
  worktree   sha256 over path + bytes of every modified or untracked repo file (git ls-files -mo --exclude-standard): the hidden
             tests, CHAIN.json, REFERENCE_FIX.json, the reference files, problem.md; check outputs (check.json, CHECKER_ISSUES.md,
             materialize.json) are left out (written by every host check, read by neither the solver nor the grade)
  env        sha256 of ENV.json (image name, baseline diagnostics, language) and of the test/check profile of the image
  image_id   docker image id of the task image
  expected   sha256 of solves/<task>/expected_tests.json (the grade's missing-test list), or null
  solver     model, turn and time limits, container cpus/memory, sha256 of inner.sh and proxy.py, the claude binary path
"""
import hashlib, json, os, shutil, subprocess, sys

PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SOLVES = os.environ.get('PG_SOLVES', os.path.join(PG, 'solves'))
MODEL = os.environ.get('PG_SOLVER_MODEL', '')
TURNS, TIMEOUT = 160, 3600   # solve.py run defaults (probe and formal solves use the same command)
CLAUDE_BIN = os.path.realpath(os.environ.get('PG_CLAUDE_BIN') or shutil.which('claude') or os.path.join(PG, 'tools', 'claude', 'claude'))
PREAMBLE = ('You are solving one frozen benchmark issue. Work only inside this repository. Implement the requested production-code change, inspect the project as needed, and run relevant repository-local checks when available. Do not read credentials, hidden tests, gold patches, verifier files, other benchmark cases, or user configuration. Keep the solution scoped to the public request.\n\n')
CHECK_OUTPUTS = {'check.json', 'CHECKER_ISSUES.md', 'materialize.json'}
FILE = 'inputs.json'   # solves/<task>/<run>/inputs.json {'run': fingerprint at solve start, 'grade': fingerprint at grade time}


def _sha(b): return hashlib.sha256(b).hexdigest()


def _fsha(p):
    try: return _sha(open(p, 'rb').read())
    except OSError: return None


def problem_text(W):
    p = os.path.join(W, 'repo', 'problem.md')
    return open(p, errors='replace').read() if os.path.exists(p) else ''


def fingerprint(W, turns=TURNS, timeout=TIMEOUT, prompt=None):
    """prompt: the exact prompt a solve hands the solver (solve.py run); default PREAMBLE + repo/problem.md"""
    W = os.path.abspath(W); repo = os.path.join(W, 'repo')
    git = lambda *a: subprocess.run(['git', '-C', repo] + list(a), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
    h = hashlib.sha256()
    for f in sorted(x for x in git('ls-files', '-mo', '--exclude-standard', '-z').decode('utf8', 'surrogateescape').split('\0') if x):
        if f in CHECK_OUTPUTS: continue
        p = os.path.join(repo, f)
        h.update(f.encode('utf8', 'surrogateescape') + b'\0')
        if os.path.islink(p): h.update(b'L' + os.readlink(p).encode('utf8', 'surrogateescape'))
        elif os.path.isfile(p): h.update(b'F' + open(p, 'rb').read())
        else: h.update(b'-')
        h.update(b'\0')
    envj = json.load(open(os.path.join(W, 'ENV.json')))
    sys.path.insert(0, os.path.join(PG, 'bin'))
    import pgcommon as C   # noqa: E402 (env layer: the image's test/check profile)
    try: prof = json.dumps(C.E.profile_of_image(envj['image']), sort_keys=True)
    except BaseException as e: prof = 'error: %r' % e
    image_id = C.E.image_id(envj['image'])
    return {'prompt': _sha((PREAMBLE + problem_text(W) if prompt is None else prompt).encode('utf8', 'surrogateescape')),
            'base_tree': git('rev-parse', 'HEAD^{tree}').decode().strip(),
            'worktree': h.hexdigest(),
            'env': _sha(open(os.path.join(W, 'ENV.json'), 'rb').read() + b'\0' + prof.encode()),
            'image_id': image_id,
            'expected': _fsha(os.path.join(SOLVES, os.path.basename(W), 'expected_tests.json')),
            'solver': {'model': MODEL, 'turns': turns, 'timeout': timeout, 'cpus': os.environ.get('PG_CPUS', '8'),
                       'mem': os.environ.get('PG_MEM', '16g'), 'inner': _fsha(os.path.join(PG, 'solve', 'inner.sh')),
                       'proxy': _fsha(os.path.join(PG, 'solve', 'proxy.py')), 'claude': CLAUDE_BIN}}


def record(rd, key, fp):
    """add fingerprint fp under key ('run' or 'grade') to <rd>/inputs.json (atomic replace)"""
    p = os.path.join(rd, FILE)
    try: d = json.load(open(p))
    except Exception: d = {}
    d[key] = fp
    open(p + '.tmp', 'w').write(json.dumps(d, indent=1)); os.replace(p + '.tmp', p)


def _diff(a, b, ignore=()):
    out = []
    for x in sorted(set(a) | set(b)):
        if isinstance(a.get(x), dict) and isinstance(b.get(x), dict):
            out += ['%s.%s' % (x, y) for y in _diff(a[x], b[x], ignore)]
        elif x not in ignore and a.get(x) != b.get(x):
            out.append(x)
    return out


def reusable(W, rid='p1', now=None, ignore=()):
    """-> (True, '') when run rid recorded the same fingerprint at its start and at its grade as the task has now, else (False, why).
    The grade must be the run's own (no regrade dir): a probe regraded by a test round was graded on other tests. The grade-time
    fingerprint is compared without its solver part (the grade does not know the solve's settings). ignore: solver keys left out
    (next_step.py cannot see the cpus/memory of the solve's environment; solve.py reuse checks them)."""
    sd = os.path.join(SOLVES, os.path.basename(os.path.abspath(W))); rd = os.path.join(sd, rid)
    try: rec = json.load(open(os.path.join(rd, FILE)))
    except Exception: return False, '%s has no %s (solved before fingerprints were recorded)' % (rid, FILE)
    if not (os.path.exists(os.path.join(rd, 'grade.json')) and os.path.exists(os.path.join(rd, 'solver.patch'))):
        return False, '%s has no grade or patch' % rid
    if any(d.startswith(rid + '_rg') for d in os.listdir(sd)):
        return False, '%s was regraded by a test round' % rid
    now = now or fingerprint(W)
    for k in ('run', 'grade'):
        if k not in rec: return False, '%s: no %s fingerprint' % (rid, k)
        a, b = dict(now), dict(rec[k])
        if k == 'grade': a.pop('solver', None); b.pop('solver', None)
        diff = _diff(a, b, ignore)
        if diff: return False, '%s %s fingerprint differs from now in %s' % (rid, k, ','.join(diff))
    return True, ''


if __name__ == '__main__':   # solve_inputs.py <task_dir> [rid]: print the current fingerprint and whether rid could be reused
    fp = fingerprint(sys.argv[1])
    print(json.dumps(fp, indent=1))
    if len(sys.argv) > 2: print(reusable(sys.argv[1], sys.argv[2], fp))
