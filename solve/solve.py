#!/usr/bin/env python3
"""SWE-Need SOLVE + GRADE harness (stdlib + bin/pgcommon read-only).

  solve.py run   <task_dir> --run-id r1 [--turns 160] [--timeout 3600] [--no-grade]
  solve.py grade <task_dir> --run-id r1 [--patch FILE] [--no-check]      (default patch: solves/<task>/<run>/solver.patch)
  solve.py reuse <task_dir> --from p1 --run-id v1   (copy probe p1 as formal solve v1 when solve_inputs.reusable holds)
Each run and grade records the fingerprint of its inputs in <run dir>/inputs.json (solve_inputs.py).

Isolation (run): the solver container is built from the task env image, holds ONLY a base checkout (git archive of the task repo HEAD,
synced by the env layer onto /src), the prompt (problem.md + neutral instruction), the claude binary (ro) and a fresh config dir.
It sits on an `--internal` docker network whose only other member is an allow-list CONNECT proxy (configured model endpoint only).
Every run first probes (inside the container) that github / registries / direct internet are unreachable and the model endpoint is.
Grade: solver diff (production files only) -> fresh base worktree + hidden tests overlay -> pgcommon.run_bench (env layer, --network none).
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, threading, time, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
PG = os.environ.get('PG_ROOT', os.path.dirname(HERE))
sys.path.insert(0, os.path.join(PG, 'bin'))
import pgcommon as C   # noqa: E402  (read-only library use)
import env as E        # noqa: E402
sys.path.insert(0, HERE)
import solve_inputs as SI   # noqa: E402  (fingerprint of what a solve sees and its grade uses)

SOLVES = os.environ.get('PG_SOLVES', os.path.join(PG, 'solves'))
MODEL = os.environ.get('PG_SOLVER_MODEL', SI.MODEL)
API_BASE_URL = os.environ.get('PG_SOLVER_API_BASE_URL', os.environ.get('PG_API_BASE_URL', 'https://api.anthropic.com'))
API_HOST = urllib.parse.urlparse(API_BASE_URL).hostname or 'api.anthropic.com'
ALLOW_SPEC = os.environ.get('PG_ALLOW', '%s:443' % API_HOST)
KEYFILE = os.environ.get('PG_API_KEY_FILE', os.path.join(PG, '.credentials', 'api_key'))
CLAUDE_BIN = os.path.realpath(os.environ.get('PG_CLAUDE_BIN') or shutil.which('claude') or os.path.join(PG, 'tools', 'claude', 'claude'))
PROXY_IMAGE = 'polyglot/base-py:latest'
REQ = re.compile(r'(?i)(?<![A-Za-z0-9])(S\d+|E2E|KEEP)[._]R\d+')
REQ2 = re.compile(r'(?i)(S\d+|E2E|KEEP)[._]?R\d+')
LOG = lambda *a: print(time.strftime('%H:%M:%S'), *a, file=sys.stderr, flush=True)


def sh(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, **kw)


def rundir(task, run_id):
    d = os.path.join(SOLVES, os.path.basename(task.W), run_id)
    os.makedirs(d, exist_ok=True)
    return d


# ----------------------------------------------------------------------------- patch filtering
def split_patch(text):
    parts = re.split(r'(?m)^(?=diff --git )', text)
    return [p for p in parts if p.startswith('diff --git ')]


def patch_paths(sec):
    m = re.match(r'diff --git a/(.*?) b/(.*)\n', sec)
    return (m.group(1), m.group(2)) if m else (None, None)


_TESTLIKE = re.compile(r'(^|/)(tests?|__tests__|spec|benchmark)/|\.(test|spec)\.[cm]?[jt]sx?$|_test\.(go|py|rs)$|(^|/)test_[^/]*\.py$|(^|/)conftest\.py$|(^|/)(vitest|jest)\.config')


def filter_patch(task, text):
    """drop sections touching hidden-test files or any file in a directory that holds hidden test files"""
    hidden = set(task.overlay_files())
    hdirs = {os.path.dirname(f) for f in hidden if C._is_bench(task, f)}
    keep, dropped = [], []
    for sec in split_patch(text):
        a, b = patch_paths(sec)
        paths = {a, b} - {None}
        # 12-05: in a directory that holds hidden tests drop only test-like files; opencli2618w/2394w keep tests beside the
        # production modules (clis/<site>/x.test.js), and dropping the whole directory threw away the solver's implementation
        if paths & hidden or any(os.path.dirname(p) in hdirs and _TESTLIKE.search(p) for p in paths) or any(p.startswith('.git/') for p in paths):
            dropped.append(b or a)
        else:
            keep.append(sec)
    return ''.join(keep), dropped


# ----------------------------------------------------------------------------- grade
def grade(task_dir, run_id, patch_file=None, check=True, label=None):
    task = C.Task(task_dir)
    rd = rundir(task, run_id)
    try: SI.record(rd, 'grade', SI.fingerprint(task_dir))   # 12-01: the tests, reference and env this grade ran on
    except Exception as e: LOG('fingerprint (grade) failed:', repr(e))
    pf = patch_file or os.path.join(rd, 'solver.patch')
    raw = open(pf, errors='replace').read() if os.path.exists(pf) else ''
    patch, dropped = filter_patch(task, raw)
    open(os.path.join(rd, 'candidate.patch'), 'w').write(patch)
    t0 = time.time()
    res = {'task': os.path.basename(task.W), 'run_id': run_id, 'patch_source': os.path.basename(pf), 'patch_bytes': len(patch),
           'patch_files': [patch_paths(s)[1] for s in split_patch(patch)], 'dropped_files': dropped}
    trees = C.Trees(task)
    wt = None
    try:
        wt = trees.make({}, overlay=False, extra=C.pg_extra(task))
        if patch.strip():
            pp = os.path.join(rd, 'candidate.patch')
            r = sh(['git', 'apply', '--recount', '--whitespace=nowarn', pp], cwd=wt)
            if r.returncode != 0:
                res.update(verdict='UNSOLVED', reason='patch_apply_failed', apply_log=r.stdout[-500:], tests={}, failing=[], req_ids=[])
                return finish(task, rd, res, t0)
        for f in task.overlay_files():     # hidden tests last, replacing anything the candidate wrote at the same path
            src = os.path.join(task.repo, f)
            if os.path.isfile(src):
                fp = os.path.join(wt, f); os.makedirs(os.path.dirname(fp), exist_ok=True)
                if os.path.lexists(fp): os.unlink(fp)
                shutil.copy(src, fp)
        if check:
            c = C.prod_check(task, wt, baseline=task.env.get('baseline_diags') or [])
            res['build'] = {'ok_vs_baseline': c['ok_vs_baseline'], 'new_diagnostics': c['new_diagnostics'][:8], 'runtime_s': c['runtime_s']}
        b = C.run_bench(task, wt)
        split = None
        if b['timed_out']:   # 12-01 (sm571w w1): one hanging test left the whole suite without a report; run each test file alone
            b, split = split_bench(task, wt, b)
            res['split'] = split
        tests = b['tests']
        failing = sorted(k for k, v in tests.items() if v != 'passed')
        flaky = []
        if failing and not b['timed_out'] and not b['report_error'] and not split:
            # 11-16 (happydom2335p under load avg ~170): timing tests failed with bare runtime errors and passed on rerun.
            # Run the suite once more; a test that passes in either run counts as passed and is listed under `flaky`.
            b2 = C.run_bench(task, wt)
            flaky = sorted(k for k in failing if b2['tests'].get(k) == 'passed')
            tests = dict(tests, **{k: 'passed' for k in flaky})
            failing = sorted(k for k, v in tests.items() if v != 'passed')
        res['flaky'] = flaky
        res.update(tests=tests, counts=count(tests), failing=failing, rc=b['rc'], timed_out=b['timed_out'], report_error=b['report_error'],
                   msgs={k: b['msgs'].get(k, '')[:300] for k in failing}, unit_errors=b['unit_errors'], bench_runtime_s=b['runtime_s'])
        res['req_ids'] = sorted({m.group(0).upper().replace('.', '_') for k in failing for m in REQ2.finditer(k.rsplit('::', 1)[-1] if '::' in k else k)})
        res['failing_units'] = sorted({r.split('_')[0] for r in res['req_ids']} | set(res['unit_errors']))
        expf = os.path.join(SOLVES, os.path.basename(task.W), 'expected_tests.json')
        expected = json.load(open(expf)) if os.path.exists(expf) else None
        missing = sorted(set(expected) - set(tests)) if expected else []
        res['missing_expected'] = missing
        ok = bool(tests) and not failing and not b['report_error'] and not b['timed_out'] and not missing
        res['verdict'] = 'SOLVED' if ok else 'UNSOLVED'
        res['reason'] = 'all_hidden_tests_pass' if ok else ('no_tests_ran' if not tests else 'tests_failed' if failing else 'missing_or_timeout')
        if label == 'gold' and ok and not expected:
            json.dump(sorted(tests), open(expf, 'w'), indent=1)
        return finish(task, rd, res, t0)
    finally:
        if wt: trees.drop(wt)
        trees.close()


# ----------------------------------------------------------------------------- per-file rerun after a suite timeout (12-01)
SPLIT_TMO = int(os.environ.get('PG_SPLIT_TIMEOUT', '300'))     # one test file (Go: one package) at most this long
SPLIT_MIN = int(os.environ.get('PG_SPLIT_MIN', '60'))
SPLIT_JOBS = int(os.environ.get('PG_SPLIT_JOBS', '3'))
SPLIT_BUDGET = int(os.environ.get('PG_SPLIT_BUDGET', '900'))   # the per-file timeout shrinks so ceil(n/jobs) waves fit in about this


def unit_of(f):
    m = re.search(r'(?i)(?:^|[/_])(s\d+|e2e|keep)(?=[._/]|$)', os.path.basename(f)) or re.search(r'(?i)(s\d+|e2e|keep)', f)
    return m.group(1).upper() if m else os.path.basename(f)


def bench_subset(task, wt, files, timeout):
    """pgcommon.run_bench restricted to `files` (the hidden test files of one group)"""
    cmd, adapter = C._test_cmd(task, files)
    r = None
    for attempt in range(3):
        r = E.docker_run(task.image, wt, 'test', {'PG_TESTCMD': cmd}, timeout)
        lg = os.path.join(r['out'], 'test.log')
        tail = open(lg, errors='replace').read()[-20000:] if os.path.exists(lg) else ''
        if not any(p in tail for p in E.INFRA_PATTERNS): break
        time.sleep(20)
    try: tests, err = C.A.PARSERS[adapter](r['out'])
    except Exception as e: tests, err = {}, 'parse: %r' % e
    tests = dict(tests or {})
    det = C.failure_details(task, r['out'])
    if task.lang == 'go':
        for k in list(tests):
            if any(o.startswith(k + '/') for o in tests): del tests[k]
    msgs = {k: det.get(k, ('', ''))[1] for k, v in tests.items() if v in ('failed', 'error')}
    shutil.rmtree(r['out'], ignore_errors=True)
    return {'tests': tests, 'msgs': msgs, 'timed_out': r['timed_out'], 'report_error': err, 'runtime_s': r['runtime_s'], 'rc': r['rc']}


def split_bench(task, wt, b0):
    """the whole suite timed out: run each hidden test file (Go: package) alone with its own timeout, in SPLIT_JOBS parallel
    containers. Files that finish report their tests; a file that times out again is one failing entry `<file>::[timeout]`.
    -> (bench result shaped like pgcommon.run_bench, split summary)"""
    bf = C.bench_files(task, task.overlay_files())
    groups = {}
    for f in bf: groups.setdefault(os.path.dirname(f) if task.lang == 'go' else f, []).append(f)
    if len(groups) < 2:
        return b0, {'skipped': 'one test %s' % ('package' if task.lang == 'go' else 'file')}
    tmo = max(SPLIT_MIN, min(SPLIT_TMO, SPLIT_BUDGET * SPLIT_JOBS // len(groups)))
    LOG('suite timed out; rerunning %d test %s alone (timeout %ds, %d parallel)' % (len(groups), 'packages' if task.lang == 'go' else 'files', tmo, SPLIT_JOBS))
    keys = sorted(groups)
    outs = C.parallel(SPLIT_JOBS, [lambda g=g: bench_subset(task, wt, groups[g], tmo) for g in keys])
    tests, msgs, unit_err, summ, t0 = {}, {}, {}, {}, 0.0
    for g, o in zip(keys, outs):
        tests.update(o['tests']); msgs.update(o['msgs'])
        if o['timed_out'] or (not o['tests'] and o['report_error']):
            sid = '%s::[timeout]' % g if o['timed_out'] else '%s::[no report]' % g
            tests[sid] = 'error'
            msgs[sid] = ('timed out after %ds when this test %s ran alone' % (tmo, 'package' if task.lang == 'go' else 'file')) if o['timed_out'] else str(o['report_error'])[:200]
            unit_err[unit_of(g)] = msgs[sid]
        summ[g] = {'tests': len(o['tests']), 'failing': sum(v != 'passed' for v in o['tests'].values()), 'timed_out': o['timed_out'],
                   'report_error': o['report_error'], 'runtime_s': o['runtime_s']}
        t0 += o['runtime_s']
    b = dict(b0, tests=tests, msgs=msgs, unit_errors=unit_err, timed_out=any(x['timed_out'] for x in summ.values()),
             report_error=None if tests else b0['report_error'], runtime_s=round(b0['runtime_s'] + t0, 1))
    return b, {'suite_timeout_s': b0['runtime_s'], 'file_timeout_s': tmo, 'jobs': SPLIT_JOBS, 'groups': summ,
               'timed_out_files': sorted(g for g in keys if summ[g]['timed_out'])}


def count(tests):
    c = {}
    for v in tests.values(): c[v] = c.get(v, 0) + 1
    return c


def finish(task, rd, res, t0):
    res['grade_s'] = round(time.time() - t0, 1)
    gf = os.path.join(rd, 'grade.json')
    open(gf + '.tmp', 'w').write(json.dumps(res, indent=1)); os.replace(gf + '.tmp', gf)
    LOG('grade', res['task'], res['run_id'], res['verdict'], res.get('counts'), 'failing:', len(res.get('failing', [])))
    return res


# ----------------------------------------------------------------------------- run (solver container)
def free_subnet(net):
    used = sh(['bash', '-c', "docker network ls -q | xargs -r docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'"]).stdout
    seed = os.getpid()
    for i in range(80):
        s = '10.246.%d.%d/28' % ((seed + i * 7) % 250, (((seed // 250) + i) % 16) * 16)
        if s in used.split(): continue
        if sh(['docker', 'network', 'create', '--internal', '--label', 'polyglot=1', '--subnet', s, net]).returncode == 0:
            return s
    raise RuntimeError('no free subnet for ' + net)


def run(task_dir, run_id, turns=SI.TURNS, timeout=SI.TIMEOUT, do_grade=True):
    if not E.root_disk_ready():
        raise RuntimeError('solver deferred: root disk below %.1f GiB free' % E.ROOT_MINFREE_GB)
    task = C.Task(task_dir)
    tname = os.path.basename(task.W)
    rd = rundir(task, run_id)
    tag = re.sub(r'[^a-zA-Z0-9_.-]', '_', 'pgs_%s_%s' % (tname, run_id))
    net, proxy, solver = tag + '_net', tag + '_proxy', tag + '_solver'
    work = tempfile.mkdtemp(prefix='pgsolve-', dir=E.fast_tmp_dir('wt'))
    base, out, tdir = (os.path.join(work, x) for x in ('base', 'out', 'task'))
    for d in (base, out, tdir): os.makedirs(d)
    key_text = os.environ.get('ANTHROPIC_AUTH_TOKEN', '').strip()
    if not key_text:
        if not os.path.isfile(KEYFILE):
            raise RuntimeError('missing API credential: set ANTHROPIC_AUTH_TOKEN or PG_API_KEY_FILE (%s)' % KEYFILE)
        key_text = open(KEYFILE).read().strip()
    if not MODEL:
        raise RuntimeError('missing solver model: set PG_SOLVER_MODEL')
    if not os.path.isfile(CLAUDE_BIN):
        raise RuntimeError('missing claude CLI: set PG_CLAUDE_BIN or install claude on PATH (%s)' % CLAUDE_BIN)
    key = os.path.join(work, 'key'); open(key, 'w').write(key_text + '\n'); os.chmod(key, 0o600)
    cleaned = []; scratch = []

    def cleanup():
        if cleaned: return
        cleaned.append(1)
        sh(['docker', 'rm', '-f', solver]); sh(['docker', 'rm', '-f', proxy]); sh(['docker', 'network', 'rm', net])
        for s in scratch: E.rm_tree(s)
        shutil.rmtree(work, ignore_errors=True)
    meta = {'task': tname, 'run_id': run_id, 'image': task.image, 'model': MODEL, 'max_turns': turns}
    t0 = time.time()
    try:
        ar = subprocess.Popen(['git', '-C', task.repo, 'archive', 'HEAD'], stdout=subprocess.PIPE)
        subprocess.check_call(['tar', '-x', '-C', base], stdin=ar.stdout); ar.wait()
        # Evaluation prompt: neutral preamble (solve_inputs.py) + problem.md
        ptext = task.ptext(); prompt = SI.PREAMBLE + ptext
        open(os.path.join(tdir, 'prompt.md'), 'w').write(prompt)
        open(os.path.join(rd, 'problem_seen.md'), 'w').write(ptext)   # the statement this run saw (fairness judges against it)
        try: SI.record(rd, 'run', SI.fingerprint(task_dir, turns, timeout, prompt=prompt))   # 12-01: what this solve sees
        except Exception as e: LOG('fingerprint (run) failed:', repr(e))
        if not E.ensure_image(PROXY_IMAGE) or not E.ensure_image(task.image):
            raise RuntimeError('solver image unavailable')
        # 12-02: the solver's /tmp and its own copy of the image's Go build cache on sda (not in the container layer on the root disk)
        smounts, scratch = E.scratch_mounts(task.image, tag, cache='private')
        if not E.root_disk_ready():
            raise RuntimeError('solver deferred: root disk below %.1f GiB free' % E.ROOT_MINFREE_GB)
        meta['subnet'] = free_subnet(net)
        r = sh(['docker', 'run', '-d', '--name', proxy, '--label', 'polyglot=1', '--network', 'bridge', '--memory', '256m', '--cpus', '1',
                '-e', 'PG_ALLOW=' + ALLOW_SPEC, '-v', '%s:/proxy.py:ro' % os.path.join(HERE, 'proxy.py'), '--entrypoint', 'python', PROXY_IMAGE, '/proxy.py'])
        if r.returncode: raise RuntimeError('proxy start: ' + r.stdout)
        r = sh(['docker', 'network', 'connect', net, proxy])
        if r.returncode: raise RuntimeError('proxy connect: ' + r.stdout)
        for _ in range(20):
            if 'listening' in sh(['docker', 'logs', proxy]).stdout: break
            time.sleep(0.5)
        if not E.root_disk_ready() or not E.ensure_image(task.image):
            raise RuntimeError('solver launch deferred: root disk reserve or image unavailable')
        cmd = ['docker', 'run', '--name', solver, '--label', 'polyglot=1', '--label', 'polyglot-solve=' + tag, '--network', net,
               '--cpus', os.environ.get('PG_CPUS', '8'), '--memory', os.environ.get('PG_MEM', '16g'), '--pids-limit', '4096',
               '-v', '%s:/mnt/wt:ro' % base, '-v', '%s:/out' % out, '-v', '%s:/mnt/task:ro' % tdir,
               '-v', '%s:/run/secrets/key:ro' % key, '-v', '%s:/opt/claude/claude:ro' % CLAUDE_BIN, '-v', '%s:/opt/solve/inner.sh:ro' % os.path.join(HERE, 'inner.sh')] + smounts + [
               '-e', 'PG_UID=%d' % os.getuid(), '-e', 'PG_GID=%d' % os.getgid(), '-e', 'PROXY_HOST=' + proxy,
               '-e', 'API_BASE_URL=' + API_BASE_URL, '-e', 'API_HOST=' + API_HOST, '-e', 'SOLVER_MODEL=' + MODEL,
               '-e', 'SOLVE_TURNS=%d' % turns, '-e', 'SOLVE_TIMEOUT=%d' % timeout,
               '-e', 'PG_TESTCMD=bash /opt/solve/inner.sh', task.image, '/opt/pg/run.sh', 'test']
        LOG('solver start', tag)
        try:
            r = sh(cmd, timeout=timeout + 900); meta['docker_rc'] = r.returncode
        except subprocess.TimeoutExpired:
            sh(['docker', 'rm', '-f', solver]); meta['docker_rc'] = 124
        meta['proxy_log'] = sh(['docker', 'logs', proxy]).stdout[-4000:]
    except BaseException:   # 12-01: gogit2100w p1 died in docker setup with no trace; keep the traceback next to the run (no run.json: the driver restarts it)
        import traceback
        open(os.path.join(rd, 'error.txt'), 'a').write(time.strftime('%H:%M:%S ') + traceback.format_exc())
        raise
    finally:
        meta['wall_s'] = round(time.time() - t0, 1)
        for f in ('probe.json', 'solver.patch', 'claude.json', 'claude.err', 'test.log', 'base_sha'):
            if os.path.exists(os.path.join(out, f)): shutil.copy(os.path.join(out, f), os.path.join(rd, f))
        if os.path.isdir(os.path.join(out, 'session')):          # 11-12: the solver's session transcript (inner.sh copies it to /out/session)
            shutil.copytree(os.path.join(out, 'session'), os.path.join(rd, 'session'), dirs_exist_ok=True)
        cleanup()
    try: meta['probe'] = json.load(open(os.path.join(rd, 'probe.json')))
    except Exception: meta['probe'] = None
    try:
        d = json.load(open(os.path.join(rd, 'claude.json')))
        u = d.get('usage') or {}
        meta.update(turns=d.get('num_turns'), duration_ms=d.get('duration_ms'), is_error=d.get('is_error'), subtype=d.get('subtype'),
                    tokens={'input': u.get('input_tokens'), 'cache_read': u.get('cache_read_input_tokens'), 'cache_creation': u.get('cache_creation_input_tokens'), 'output': u.get('output_tokens')},
                    total_cost_usd=d.get('total_cost_usd'), final_message=str(d.get('result', ''))[-600:])
    except Exception as e:
        meta['claude_json_error'] = repr(e)
    rf = os.path.join(rd, 'run.json')
    open(rf + '.tmp', 'w').write(json.dumps(meta, indent=1)); os.replace(rf + '.tmp', rf)
    LOG('solver done', tag, 'rc', meta.get('docker_rc'), 'turns', meta.get('turns'), 'wall', meta['wall_s'])
    if do_grade and os.path.exists(os.path.join(rd, 'solver.patch')) and meta.get('probe') and meta.get('docker_rc') != 97:
        grade(task_dir, run_id)
    return meta


def reuse(task_dir, run_id, src='p1'):
    """12-01 owner: formal solve run_id is the probe src when nothing the solver sees or the grade uses changed since src
    (solve_inputs.reusable, container cpus/memory included): the run dir is copied, run.json / grade.json / inputs.json name the new
    run and carry reused_from, grade.json is written last (fresh mtime). Otherwise, or when the copy fails, a normal solve of run_id
    (exec, so the driver sees `solve.py run <task> --run-id <id>`)."""
    W = os.path.abspath(task_dir); sd = os.path.join(SOLVES, os.path.basename(W)); srcd, dst = os.path.join(sd, src), os.path.join(sd, run_id)
    if os.path.exists(dst):
        LOG('reuse: %s exists; nothing to do' % dst); return
    try: ok, why = SI.reusable(W, src)
    except Exception as e: ok, why = False, 'fingerprint error: %r' % e
    if ok:
        try:
            os.mkdir(dst)   # claims the run id (the driver skips a run whose dir exists)
        except FileExistsError:
            LOG('reuse: %s exists; nothing to do' % dst); return
        try:
            for f in os.listdir(srcd):
                if f in ('grade.json', 'run.json', SI.FILE): continue
                a, b = os.path.join(srcd, f), os.path.join(dst, f)
                if os.path.isdir(a) and not os.path.islink(a): shutil.copytree(a, b, symlinks=True)
                else: shutil.copy2(a, b, follow_symlinks=False)
            for f, upd in ((SI.FILE, {'reused_from': src}), ('run.json', {'run_id': run_id, 'reused_from': src, 'reused_at': time.strftime('%m-%d %H:%M')}),
                           ('grade.json', {'run_id': run_id, 'reused_from': src})):
                d = json.load(open(os.path.join(srcd, f))); d.update(upd)
                open(os.path.join(dst, f + '.tmp'), 'w').write(json.dumps(d, indent=1)); os.replace(os.path.join(dst, f + '.tmp'), os.path.join(dst, f))
            LOG('reuse: %s stands as %s (inputs unchanged)' % (src, run_id), json.load(open(os.path.join(dst, 'grade.json'))).get('verdict'))
            return
        except Exception as e:
            why = 'copy failed: %r' % e
            shutil.rmtree(dst, ignore_errors=True)
    LOG('reuse of %s refused (%s); a normal solve of %s' % (src, why, run_id))
    sys.stdout.flush(); sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), 'run', task_dir, '--run-id', run_id])


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest='cmd', required=True)
    a = sp.add_parser('run'); a.add_argument('task_dir'); a.add_argument('--run-id', required=True)
    a.add_argument('--turns', type=int, default=SI.TURNS); a.add_argument('--timeout', type=int, default=SI.TIMEOUT); a.add_argument('--no-grade', action='store_true')
    u = sp.add_parser('reuse'); u.add_argument('task_dir'); u.add_argument('--run-id', required=True); u.add_argument('--from', dest='src', default='p1')
    g = sp.add_parser('grade'); g.add_argument('task_dir'); g.add_argument('--run-id', required=True)
    g.add_argument('--patch'); g.add_argument('--no-check', action='store_true'); g.add_argument('--label')
    x = ap.parse_args()
    os.makedirs(os.path.join(PG, 'tmp'), exist_ok=True)
    if x.cmd == 'run': run(x.task_dir, x.run_id, x.turns, x.timeout, not x.no_grade)
    elif x.cmd == 'reuse': reuse(x.task_dir, x.run_id, x.src)
    else: grade(x.task_dir, x.run_id, x.patch, not x.no_check, x.label)


if __name__ == '__main__':
    main()
