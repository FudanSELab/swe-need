#!/usr/bin/env python3
"""Run analyze_pr.py over all candidates in parallel (server).  usage: run_all.py [workers] [--lang x] [--only repo#n,...]"""
import json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))
cands = []
for fname in ('cands_pool.json', 'cands_2023plus.json'):
    p = os.path.join(HERE, fname)
    if os.path.exists(p):
        cands.extend(json.load(open(p)))
workers = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 6
force = '--force' in sys.argv
only = None
if '--only' in sys.argv: only = set(sys.argv[sys.argv.index('--only') + 1].split(','))
lang = sys.argv[sys.argv.index('--lang') + 1] if '--lang' in sys.argv else None


def one(c):
    key = '%s__%d' % (c['repo'].replace('/', '_'), c['number'])
    out = '%s/out/%s' % (HERE, key); os.makedirs(out, exist_ok=True)
    if os.path.exists(out + '/STATIC.json') and not force: return key, 'cached', 0
    t = time.time()
    try:
        with open(out + '/run.log', 'w') as f:
            r = subprocess.run([sys.executable, HERE + '/analyze_pr.py', c['repo'], str(c['number'])], stdout=f, stderr=subprocess.STDOUT, timeout=3600)
        return key, 'ok' if r.returncode == 0 else 'rc%d' % r.returncode, time.time() - t
    except subprocess.TimeoutExpired:
        return key, 'timeout', time.time() - t


todo = [c for c in cands if (not lang or c['lang'] == lang) and (not only or '%s#%d' % (c['repo'], c['number']) in only)]
with ThreadPoolExecutor(workers) as ex:
    for key, st, sec in ex.map(one, todo):
        print('%s %s %.0fs' % (key, st, sec), flush=True)
