#!/usr/bin/env python3
"""Full-pool static stage driver (server).  Repo by repo: blobless bare clone (prefetched one repo ahead) -> analyze_pr.py for the repo's PRs
(bounded parallelism) -> delete scratch (go/cargo caches, worktrees) and bare clones > 300 MB.  Resumable (skips PRs with STATIC.json / SKIP.json).
usage: full_pool.py [workers=6] [--lang x] [--repos a/b,c/d]      stop: touch static/FP_STOP"""
import json, os, shutil, subprocess, sys, time, threading
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
W = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 6
lang = sys.argv[sys.argv.index('--lang') + 1] if '--lang' in sys.argv else None
only = set(sys.argv[sys.argv.index('--repos') + 1].split(',')) if '--repos' in sys.argv else None
POOL = json.load(open('cands_pool.json'))
done_old = {(c['repo'], c['number']) for c in json.load(open('cands_2023plus.json'))} if os.path.exists('cands_2023plus.json') else set()
STATUS = open('full_pool_status.jsonl', 'a')
MIN_FREE_GB, BARE_KEEP_MB = 50, 300
lock = threading.Lock()


def free_gb():
    s = os.statvfs('/'); return s.f_bavail * s.f_frsize / 2**30


def wait_disk():
    while free_gb() < MIN_FREE_GB:
        print('[disk] free %.1f GB < %d, waiting 60s' % (free_gb(), MIN_FREE_GB), flush=True); time.sleep(60)


def rec(**kw):
    kw['t'] = time.strftime('%H:%M:%S')
    with lock: STATUS.write(json.dumps(kw) + '\n'); STATUS.flush()


def rmtree_w(p):
    subprocess.run(['chmod', '-R', 'u+w', p], capture_output=True); shutil.rmtree(p, ignore_errors=True)


def du_mb(p):
    r = subprocess.run(['du', '-sm', p], capture_output=True, text=True); return int(r.stdout.split()[0]) if r.stdout else 0


def clone(repo):
    gd = 'repos/%s.git' % repo.replace('/', '_')
    if os.path.isdir(gd): return True
    for a in range(2):
        wait_disk()
        shutil.rmtree(gd, ignore_errors=True)
        t = time.time()
        try:
            r = subprocess.run(['git', 'clone', '--bare', '--filter=blob:none', '-q', 'https://github.com/' + repo, gd], capture_output=True, text=True, timeout=1500)
            if r.returncode == 0: rec(ev='clone', repo=repo, sec=round(time.time() - t), mb=du_mb(gd)); return True
            err = r.stderr[-200:]
        except subprocess.TimeoutExpired: err = 'timeout'
        rec(ev='clone_fail', repo=repo, attempt=a, err=err); time.sleep(20)
    shutil.rmtree(gd, ignore_errors=True)
    return False


def one(c, scr):
    key = '%s__%d' % (c['repo'].replace('/', '_'), c['number']); out = 'out/' + key
    if os.path.exists(out + '/STATIC.json') or os.path.exists(out + '/SKIP.json'): return 'cached'
    os.makedirs(out, exist_ok=True)
    if c['prod_files'] > 60 or c['prod_add'] > 3000:
        json.dump({'reason': 'size', 'prod_files': c['prod_files'], 'prod_add': c['prod_add']}, open(out + '/SKIP.json', 'w')); return 'skipped_size'
    env = dict(os.environ, POLY_SCRATCH=scr)
    t = time.time()
    try:
        with open(out + '/run.log', 'w') as f:
            r = subprocess.run([sys.executable, 'analyze_pr.py', c['repo'], str(c['number'])], stdout=f, stderr=subprocess.STDOUT, timeout=1500, env=env)
        st = 'ok' if r.returncode == 0 else 'rc%d' % r.returncode
    except subprocess.TimeoutExpired: st = 'timeout'
    rec(ev='pr', key=key, lang=c['lang'], status=st, sec=round(time.time() - t))
    return st


def main():
    repos = {}
    for c in POOL:
        if (c['repo'], c['number']) in done_old: continue
        if lang and c['lang'] != lang: continue
        if only and c['repo'] not in only: continue
        repos.setdefault(c['repo'], []).append(c)
    order = sorted(repos, key=lambda r: (repos[r][0]['lang'], len(repos[r])))
    print('repos', len(order), 'PRs', sum(len(v) for v in repos.values()), flush=True)
    pre = ThreadPoolExecutor(1)
    fut = {order[0]: pre.submit(clone, order[0])} if order else {}
    for i, repo in enumerate(order):
        if os.path.exists('FP_STOP'): print('FP_STOP'); break
        if i + 1 < len(order): fut[order[i + 1]] = pre.submit(clone, order[i + 1])
        ok = fut.pop(repo).result()
        cs = repos[repo]; t0 = time.time()
        if not ok:
            for c in cs: rec(ev='pr', key='%s__%d' % (repo.replace('/', '_'), c['number']), lang=c['lang'], status='clone_fail', sec=0)
            continue
        scr = os.path.abspath('scratch/' + repo.replace('/', '_')); os.makedirs(scr, exist_ok=True)
        w = 3 if cs[0]['lang'] in ('rust', 'go') else W   # go: shared module cache grows ~1 GB/PR on k8s-sized deps; rust: per-PR target dirs
        res = {}
        SCR_CAP_MB = 2500   # keep the peak well below the 12 GB budget: modcache / registry are cleared between batches when over the cap
        with ThreadPoolExecutor(w) as ex:
            for b in range(0, len(cs), w):
                batch = cs[b:b + w]
                for c, st in zip(batch, ex.map(lambda c: (wait_disk(), one(c, scr))[1], batch)): res[st] = res.get(st, 0) + 1
                if du_mb(scr) > SCR_CAP_MB: rmtree_w(scr); os.makedirs(scr, exist_ok=True); rec(ev='scratch_cleared', repo=repo, after=b + len(batch))
        gd = 'repos/%s.git' % repo.replace('/', '_'); mb = du_mb(gd)
        rmtree_w(scr); shutil.rmtree('work', ignore_errors=True); os.makedirs('work', exist_ok=True)
        subprocess.run(['git', '--git-dir', gd, 'worktree', 'prune'], capture_output=True)
        if mb > BARE_KEEP_MB: shutil.rmtree(gd, ignore_errors=True)
        rec(ev='repo', repo=repo, n=len(cs), res=res, sec=round(time.time() - t0), bare_mb=mb, kept=mb <= BARE_KEEP_MB, free_gb=round(free_gb(), 1))
        print('%s %s %.0fs bare=%dMB free=%.1fG' % (repo, res, time.time() - t0, mb, free_gb()), flush=True)


main()
