#!/usr/bin/env python3
"""prep.py <owner/repo> <pr> <workdir> [--pr-md FILE] [--static-out DIR] [--image IMG] [--no-baseline]
prep.py --regold <workdir>      rewrite gold.patch of an existing workspace (12-01: adds its support files; units unchanged)

Task workspace: <workdir>/repo (git repo at the PR base, commit "base"), UNITS.md, STATIC.json (static layer), PR.md, gold.patch
(production diff of the PR), ENV.json (image, lang, baseline diagnostics).  Runs on the server (needs the bare cache of env/ and
docker).  PR.md comes from --pr-md (fetch it locally with `fetch_pr_md.sh`) or from `gh` when that works there."""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C
from pgcommon import E, P, sh, LOG
import common as CM

DEPS = re.compile(r'(^|/)(package\.json|package-lock\.json|pnpm-lock\.yaml|go\.mod|go\.sum|Cargo\.toml|Cargo\.lock|pyproject\.toml|requirements[^/]*\.txt)$')


def find_image(repo, base, want=None):
    if want:
        return want
    exact = E.tag(repo, base)
    if sh(['docker', 'image', 'inspect', exact]).returncode == 0 or E.image_available(exact):   # 12-02: or in the image store
        return exact
    g = E.gitdir(repo)
    imgs = sh(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}', 'polyglot/' + E.slug(repo)]).stdout.split()
    imgs += [i for i in E.store_images('polyglot/' + E.slug(repo)) if i not in imgs]
    for im in imgs:
        sha = im.split(':')[1]
        full = sh(['git', '--git-dir', g, 'rev-parse', '--verify', '-q', sha + '^{commit}']).stdout.strip()
        if not full: continue
        names = sh(['git', '--git-dir', g, 'diff', '--name-only', full, base]).stdout.split()
        if not any(DEPS.search(n) for n in names):
            return im
    raise SystemExit('no image for %s@%s and no image with identical dependency manifests; build one: env.py build %s %s' % (repo, base[:7], repo, base))


def gold_patch(g, base, merge):
    """gold.patch = production part of the PR diff (same filter as the static layer) plus, 12-01 (task2579w, oxvg233w), its support files:
    lock files the compiler checks (static/common.py SUPPORT_LOCKS) and non-code files the production code embeds (include_str!,
    //go:embed, json/md imports).  -> (text, support paths); pgcommon.Task.support applies them with the units"""
    raw = sh(['git', '--git-dir', g, 'diff', '-M', '--no-color', base, merge]).stdout
    blocks, refs = [], []
    for b in re.split(r'(?m)^(?=diff --git )', raw):
        m = re.match(r'diff --git a/(\S+) b/(\S+)', b)
        if not m or 'Binary files' in b or 'GIT binary patch' in b: continue
        p = m.group(2)
        blocks.append((p, b))
        if not C.excluded(p) and CM.lang_of_path(p) and not re.search(r'^deleted file mode', b, re.M):
            refs += [t for t, _ in CM.ref_targets(p, sh(['git', '--git-dir', g, 'show', '%s:%s' % (merge, p)]).stdout)]
    sup = [p for p, b in blocks if C.excluded(p) and not CM.lang_of_path(p) and (CM.is_support_lock(p) or any(CM.ref_match(t, p) for t in refs))]
    return ''.join(b for p, b in blocks if not C.excluded(p) or p in sup), sup


def write_env(path, env):
    tmp = path + '.%d.tmp' % os.getpid()
    with open(tmp, 'w') as f:
        json.dump(env, f, indent=1)
    os.replace(tmp, path)


def selection_notes(repo, number, base):
    bakes_dir = os.environ.get('PG_BAKES_DIR', '')
    if not bakes_dir:
        return ''
    root = Path(bakes_dir)
    if not root.is_dir():
        return ''
    for directory in sorted(root.glob('20*'), reverse=True):
        for name in ('refill-reviews.json', 'review-results.json', 'screen-results.json'):
            try:
                rows = json.loads((directory / name).read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or not row.get('qualified') or row.get('repo') != repo:
                    continue
                if str(row.get('number')) != str(number) or row.get('base') != base:
                    continue
                decision = row.get('decision') or {}
                notes = []
                for key in ('observable_capability', 'feasible_shape', 'evidence'):
                    value = decision.get(key)
                    if value and isinstance(value, (str, list, dict)):
                        notes.append('- %s: %s' % (key.replace('_', ' '), json.dumps(value, ensure_ascii=False)[:1200]))
                if notes:
                    return '\n\n## Initial PR screening notes\n\nVerify these observations against the code.\n\n' + '\n'.join(notes) + '\n'
    return ''


def verify_env(W, env, no_baseline=False):
    staged = os.path.join(W, 'ENV.prep.json')
    write_env(staged, {**env, 'prep_ok': False})
    task = C.Task(W, fixes=False, task_env=env)
    if not E.supports_test_runner(task.profile):
        raise SystemExit('image has no supported test runner: ' + task.image)
    env['workdir'] = task.profile['workdir']
    files, _ = C.apply_units(task, set(task.units))
    with tempfile.TemporaryDirectory(prefix='pgprep-', dir=E.fast_tmp_dir('wt')) as tmp:
        with subprocess.Popen(['git', '-C', task.repo, 'archive', 'HEAD'], stdout=subprocess.PIPE) as ar:
            subprocess.run(['tar', '-xf', '-', '-C', tmp], stdin=ar.stdout, check=True)
            ar.stdout.close()
            if ar.wait() != 0:
                raise SystemExit('could not archive the task baseline')
        patch = sh(['git', 'apply', '--whitespace=nowarn', os.path.join(W, 'gold.patch')], cwd=tmp)
        if patch.returncode:
            raise SystemExit('selftest: gold.patch did not apply to the baseline: ' + patch.stdout[-200:])
        bad = []
        for p, txt in files.items():
            fp = os.path.join(tmp, p)
            cur = open(fp).read() if os.path.exists(fp) else None
            if cur != txt:
                bad.append(p)
        if bad:
            raise SystemExit('selftest: selected units differ from gold.patch: %s' % bad[:5])
    env['selftest'] = 'ok'
    env['prep_ok'] = not no_baseline
    if not no_baseline:
        trees = C.Trees(task)
        try:
            wt = trees.make({}, overlay=False, extra=C.pg_extra(task))
            for key, full in (('baseline_diags', False), ('baseline_full_diags', True)):
                result = C.prod_check(task, wt, full=full)
                if result.get('infra') or result.get('timed_out'):
                    raise RuntimeError('baseline infrastructure failure for ' + key)
                env[key] = result['diagnostics']
        finally:
            trees.close()
    if no_baseline:
        write_env(staged, env)
    else:
        write_env(os.path.join(W, 'ENV.json'), env)
        os.unlink(staged)
    print(json.dumps({'workdir': W, 'image': env['image'], 'lang': env['lang'], 'selftest': env['selftest'],
                      'prep_ok': env['prep_ok'], 'baseline_diags': len(env.get('baseline_diags', []))}))
    return 0


def main():
    if sys.argv[1:2] == ['--refresh-env']:
        W = os.path.abspath(sys.argv[2])
        p = os.path.join(W, 'ENV.json')
        if not os.path.exists(p):
            p = os.path.join(W, 'ENV.prep.json')
        with open(p) as f:
            env = json.load(f)
        return verify_env(W, env)
    if sys.argv[1:2] == ['--regold']:
        W = os.path.abspath(sys.argv[2]); env = json.load(open(os.path.join(W, 'ENV.json')))
        txt, sup = gold_patch(E.gitdir(env['repo']), env['base'], env['merge'])
        open(os.path.join(W, 'gold.patch'), 'w').write(txt)
        print(json.dumps({'workdir': W, 'support': sup}))
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument('repo'); ap.add_argument('pr'); ap.add_argument('workdir')
    ap.add_argument('--pr-md'); ap.add_argument('--static-out'); ap.add_argument('--image'); ap.add_argument('--no-baseline', action='store_true')
    a = ap.parse_args()
    W = os.path.abspath(a.workdir)
    so = a.static_out or os.path.join(C.ROOT, 'static', 'out', '%s__%s' % (a.repo.replace('/', '_'), a.pr))
    st = json.load(open(os.path.join(so, 'STATIC.json')))
    base, merge = st['base'], st['merge']
    if os.path.exists(W): raise SystemExit('%s exists' % W)
    os.makedirs(W)
    shutil.copy(os.path.join(so, 'STATIC.json'), W); shutil.copy(os.path.join(so, 'UNITS.md'), W)
    subprocess.check_call([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'units_md.py'), W])   # v3 UNITS.md layout
    g = E.gitdir(a.repo)
    # gold.patch = production part of the PR diff (same filter as the static layer) + support files
    open(os.path.join(W, 'gold.patch'), 'w').write(gold_patch(g, base, merge)[0])
    # repo at base
    rd = os.path.join(W, 'repo')
    E.cmd_worktree(a.repo, base, rd)
    for cmd in (['git', 'init', '-q'], ['git', 'config', 'user.email', 'pg@local'], ['git', 'config', 'user.name', 'polyglot'], ['git', 'add', '-A'],
                ['git', 'commit', '-q', '-m', 'base']):
        sh(cmd, cwd=rd, check=True)
    # PR.md
    body = None
    if a.pr_md and os.path.exists(a.pr_md):
        body = open(a.pr_md).read()
    else:
        r = sh(['gh', 'pr', 'view', str(a.pr), '--repo', a.repo, '--json', 'title,body'])
        try:
            j = json.loads(r.stdout); body = '# %s\n\n%s\n' % (j['title'], j.get('body') or '')
        except Exception:
            body = '# %s\n\n(PR body not available on this host; title from the static layer)\n' % st['title']
    open(os.path.join(W, 'PR.md'), 'w').write('%s\n\nPR %s#%s, base %s, merge %s\n%s' %
                                            (body.rstrip(), a.repo, a.pr, base[:10], merge[:10], selection_notes(a.repo, a.pr, base)))
    # ENV.json
    image = find_image(a.repo, base, a.image)
    env = {'repo': a.repo, 'number': st['number'], 'lang': st['lang'], 'base': base, 'merge': merge,
           'image': image, 'workdir': E.profile_of_image(image)['workdir']}   # hand-written profile, else the image's auto profile
    return verify_env(W, env, a.no_baseline)


if __name__ == '__main__':
    sys.exit(main())
