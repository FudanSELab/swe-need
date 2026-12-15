#!/usr/bin/env python3
"""Local (authenticated gh): fetch title/body/labels of every candidate PR in bulk (GraphQL, 40 per query) -> pr_meta.json {repo#n: {...}}"""
import json, subprocess, sys, os
HERE = os.path.dirname(os.path.abspath(__file__))
cands = json.load(open(sys.argv[1]))
out = HERE + '/pr_meta.json'
meta = json.load(open(out)) if os.path.exists(out) else {}
byrepo = {}
for c in cands: byrepo.setdefault(c['repo'], []).append(c['number'])
for repo, nums in byrepo.items():
    o, n = repo.split('/')
    nums = [x for x in nums if '%s#%d' % (repo, x) not in meta]
    for i in range(0, len(nums), 40):
        ch = nums[i:i + 40]
        q = 'query{repository(owner:"%s",name:"%s"){%s}}' % (o, n, ' '.join('p%d:pullRequest(number:%d){title body labels(first:10){nodes{name}} headRefName}' % (x, x) for x in ch))
        r = subprocess.run(['gh', 'api', 'graphql', '-f', 'query=' + q], capture_output=True, text=True)
        try: d = json.loads(r.stdout)['data']['repository']
        except Exception: print('fail', repo, ch[:3], r.stderr[:200], r.stdout[:200]); continue
        for x in ch:
            p = d.get('p%d' % x)
            if p: meta['%s#%d' % (repo, x)] = {'title': p['title'], 'body': (p['body'] or '')[:4000], 'labels': [l['name'] for l in p['labels']['nodes']], 'branch': p['headRefName']}
    json.dump(meta, open(out, 'w'))
    print(repo, len(meta), flush=True)
