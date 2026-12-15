#!/usr/bin/env python3
"""run_tree.py <workdir> [<tree>] [--variant base|gold|inc:<id>|rm:<id>] [--explain] [--json F]: the task's production build check and
benchmark tests, run in the task's offline image exactly as the host runs them.
  <tree>         a directory holding the whole repository including the benchmark tests (e.g. `cp -r W/repo /tmp/trial`; edit production
                 code there): the reviewer's shortcut trial and the author's own experiments
  --variant V    the production state a check builds from the hunks selected in CHAIN.json, with the current tests:
                 base (no hunk: base_fails), gold (every hunk: gold_passes, gold_compiles),
                 inc:<id> (the sub-task with its prerequisites and the sub-tasks it is reached through: incremental),
                 rm:<id> (every sub-task but <id>, hollowed in Go and Rust: steps_needed, prereqs_proven, no_backward_deps, e2e_covers_all)
  --explain      print the image, working directory, build and test commands and offline settings
Prints one line per test with its failure message, the build verdict with every new diagnostic, and the log tail when the tests did not
run.  (11-30, gogit1731v: authors spent 9-43% of their tool calls rebuilding check variants by hand and reading the kit's bytecode;
every check failure now names the `run --variant` command that reproduces it.)"""
import argparse, json, os, sys, tempfile, shutil, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C

ENV_KEYS = ('GO', 'CARGO', 'RUST', 'NODE', 'NPM', 'PNPM', 'YARN', 'PIP', 'PYTHON', 'UV', 'VIRTUAL_ENV', 'PATH')


def explain(task):
    cmd, adapter = C._test_cmd(task, task.overlay_files())
    print('image:     %s, run with --network none: every module, package and crate comes from the image, nothing downloads' % task.image)
    print('workdir:   %s; the tree (repository without .git, plus the files below) is synced onto /src before each command' % task.profile['workdir'])
    print('added:     %s' % (', '.join(sorted(C.pg_extra(task))) or 'nothing'))
    steps = C._prod_profile(task)['check']
    if isinstance(steps, str):   # 11-30 (gql431w): Python profiles name a check kind ('py': import the packages), not command steps
        print('build:     import check (%s) of the packages %s' % (steps, ', '.join(task.profile.get('pkgs') or []) or '-'))
    else:
        for n, c in steps:
            print('build %-4s %s' % (n + ':', c))
    print('tests:     %s   (results parsed by %s)' % (cmd, adapter))
    try:
        C.E.ensure_image(task.image)   # 12-02: load from the image store on demand
        env = subprocess.run(['docker', 'image', 'inspect', '-f', '{{range .Config.Env}}{{println .}}{{end}}', task.image],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True).stdout.split()
        keep = [e for e in env if e.split('=')[0].startswith(ENV_KEYS)]
        if keep: print('image env: ' + '\n           '.join(keep))
    except Exception:
        pass
    print('These commands work only inside the image (its caches and test configuration); run them through `run`.')


def variant(task, spec, trees, bd):
    """the variant exactly as check.py builds it"""
    import hollow as HL
    chain = task.chain()
    if not chain: raise SystemExit('repo/CHAIN.json missing')
    steps = chain['steps']; sids = [s['id'] for s in steps]
    sel_all = {u for s in steps for u in s['units'] if u in task.units}
    gold_files = C.apply_units(task, sel_all)[0]
    run = lambda f, label, unbuilt=True: C.run_variant(task, trees, f, baseline=bd, label=label, tests_if_unbuilt=unbuilt, tmo=600)
    if spec == 'base': return run(C.apply_units(task, set())[0], 'base')
    if spec == 'gold': return run(gold_files, 'gold')
    kind, _, sid = spec.partition(':')
    if kind not in ('inc', 'rm'): raise SystemExit('--variant takes base, gold, inc:<id> or rm:<id>')
    if sid not in sids: raise SystemExit('unknown sub-task %r; CHAIN.json has %s' % (sid, sids))
    step = next(s for s in steps if s['id'] == sid)
    owners = {}; C.apply_units(task, sel_all, owners); ostep = HL.owner_step(chain, owners)
    compiled = task.lang in ('go', 'rs')
    if kind == 'rm':
        rm = C.apply_units(task, sel_all - set(step['units']))[0]
        if not compiled: return run(rm, 'rm ' + sid)
        h = HL.build(task, sid, gold_files, ostep, rm, {})
        if not h:
            print('%s adds no function body to hollow (no runtime behaviour): its removal shows in no test' % sid); return None
        # check.py's sequence: the primary hollow form, its alternative, then compiler-guided repair of each (4 and 2 tries)
        forms = [('primary', h['files'], 4)] + ([('alt', h['alt_files'], 2)] if h.get('alt_files') is not None else [])
        r = None
        for form, files, maxtry in forms:
            r = run(files, 'hollow %s %s' % (form, sid), unbuilt=False); tries, extra = 0, []
            while not r['built'] and tries < maxtry:
                new, nm, ow = HL.expand(task, files, r.get('diagnostics_all') or r['diagnostics'], gold_files, ostep)
                if not new: break
                tries += 1; files = new; extra += nm
                r = run(files, 'hollow-fix %s %s %d' % (sid, form, tries), unbuilt=False)
            if r['built']:
                r = dict(r); r['coupling_stubs'] = extra; break
        r = dict(r); r['hollowed'] = h.get('names')
        return r
    anc = C.closure(steps)
    reach = set(anc[sid])
    for j in [x for x in (step.get('reached_through') or []) if x in sids and x != sid]:
        reach |= {j} | anc.get(j, set())
    files = C.apply_units(task, C.sel_for(chain, reach | {sid}))[0]
    coupled = task.lang in HL.COUPLED_LANGS
    r, f2, names, own = HL.repair_coupled(task, files, lambda f: run(f, 'inc ' + sid, unbuilt=not coupled), gold_files, ostep)
    if names:
        if not r['built']: r = run(f2, 'inc %s (stubbed)' % sid)
        r = dict(r); r['coupling_stubs'] = names
    elif not r['built'] and coupled:
        r = run(files, 'inc ' + sid)
    r = dict(r); r['applied'] = sorted(reach | {sid})
    return r


def report(r):
    if r.get('applied'): print('sub-tasks applied: %s' % r['applied'])
    if r.get('hollowed'): print('hollowed functions (bodies stubbed, declarations kept): %s' % r['hollowed'][:20])
    if r.get('coupling_stubs'): print('coupling stubs (what the missing sub-tasks would adapt): %s' % r['coupling_stubs'])
    for k, v in sorted(r['tests'].items()):
        print('%-8s %s' % (v, k))
        if v != 'passed' and (r.get('msgs') or {}).get(k):      # v3's run_solver_tests printed the failure messages too
            print('         ' + str(r['msgs'][k]).strip().replace('\n', '\n         ')[-4000:])
    diags = [] if r['built'] else (r.get('diagnostics_all') or r.get('diagnostics') or [])
    print('build: %s' % ('ok' if r['built'] else 'FAILED (%d new diagnostics)' % len(diags)))
    for d in diags[:40]:
        print('  [%s] %s:%s %s' % (d.get('step', ''), d.get('file'), d.get('line'), str(d.get('msg', '')).strip()[:500]))
    if r.get('report_error') or r.get('timed_out') or not r['tests']:
        print('test run: %s%s\n--- test log tail ---\n%s' % (r.get('report_error') or 'no test results', ' (timed out)' if r.get('timed_out') else '',
                                                             (r.get('log_tail') or '').strip()))
    print('tests: %d passed, %d not passed' % (sum(v == 'passed' for v in r['tests'].values()), sum(v != 'passed' for v in r['tests'].values())))


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('workdir'); ap.add_argument('tree', nargs='?'); ap.add_argument('--json')
    ap.add_argument('--variant'); ap.add_argument('--explain', action='store_true')
    a = ap.parse_args()
    task = C.Task(a.workdir)
    C.MSG_LIMIT = 4000
    if a.explain: return explain(task)
    bd = task.env.get('baseline_diags') or []
    if a.variant:
        trees = C.Trees(task)
        try:
            r = variant(task, a.variant, trees, bd)
        finally:
            trees.close()
        if r is None: return
        print('variant %s' % a.variant)
    else:
        if not a.tree: raise SystemExit('usage: run <workdir> <tree> | run <workdir> --variant V | run <workdir> --explain')
        tree = os.path.abspath(a.tree)
        # 12-01 (scriggo982w, opa9376w): authors passed a test package (`run .. benchmark/s1`) as the tree and read "go.mod file not found";
        # the second argument is a whole copy of the repository, so say so instead of failing inside the build
        man = {'go': ('go.mod',), 'rs': ('Cargo.toml',), 'ts': ('package.json',), 'js': ('package.json',),
               'py': ('pyproject.toml', 'setup.py', 'setup.cfg')}.get(task.lang, ())
        if man and not any(os.path.exists(os.path.join(tree, d, m)) for d in ('', task.workdir_rel or '') for m in man):
            raise SystemExit('run: %s is not a copy of the repository (no %s at its root). The second argument is the repository tree to '
                             'build and test, e.g. `run .. .` from repo/; the run always executes every benchmark test (it takes no test '
                             'package or filter). Use `run .. --variant V` for the host variants.' % (a.tree, ' or '.join(man)))
        # the env layer mounts a clean copy: drop git metadata and add the pgprod config the production check needs
        root = tempfile.mkdtemp(prefix='pgtree-', dir=C.E.fast_tmp_dir('wt'))   # removed in finally; never derive the path to delete from wt (LESSONS 60)
        wt = os.path.join(root, 'r')
        def _link_or_copy(s, d):
            try: os.link(s, d)
            except OSError: shutil.copy2(s, d)
        try:
            shutil.copytree(tree, wt, symlinks=True, copy_function=_link_or_copy, ignore=shutil.ignore_patterns('.git'))
            for p, txt in C.pg_extra(task).items():
                dst = os.path.join(wt, p)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.lexists(dst): os.unlink(dst)
                open(dst, 'w').write(txt)
            if os.environ.get('PG_SINGLE_CTR', '1') != '0':
                prof = C._prod_profile(task)
                script, names = C.E.check_script(prof)
                cmd, adapter = C._test_cmd(task, task.overlay_files())
                C._wait_disk()
                dr = C.E.docker_run(task.image, wt, 'both',
                                    {'PG_CHECKCMD': script, 'PG_TESTCMD': cmd, 'PG_TESTS_IF_UNBUILT': '1'}, 1500)
                c = C._parse_prod_out(dr['out'], names, dr, bd)
                if os.path.exists(os.path.join(dr['out'], 'ran_tests')):
                    lg = os.path.join(dr['out'], 'test.log')
                    tail = open(lg, errors='replace').read()[-20000:] if os.path.exists(lg) else ''
                    trc_f = os.path.join(dr['out'], 'test.rc')
                    tr = dict(dr)
                    if os.path.exists(trc_f):
                        try: tr['rc'] = int(open(trc_f).read().strip())
                        except Exception: pass
                    r = C._parse_bench_out(task, adapter, tr, tail)
                else:
                    r = {'tests': {}, 'kinds': {}, 'msgs': {}, 'unit_errors': {}, 'rc': dr['rc'], 'timed_out': dr['timed_out'],
                         'report_error': 'tests did not run', 'runtime_s': dr['runtime_s'], 'log_tail': ''}
                shutil.rmtree(dr['out'], ignore_errors=True)
            else:
                c = C.prod_check(task, wt, baseline=bd)
                r = C.run_bench(task, wt)
            r.update(built=c['ok_vs_baseline'], diagnostics_all=c['new_diagnostics'])
        finally:
            shutil.rmtree(root, ignore_errors=True)
    report(r)
    if a.json: json.dump({'tests': r['tests'], 'built': r['built']}, open(a.json, 'w'), indent=1)


if __name__ == '__main__':
    main()
