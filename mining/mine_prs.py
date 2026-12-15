#!/usr/bin/env python3
"""mine_prs.py: candidate feature PRs from a few repositories (GitHub GraphQL via the gh CLI).

usage: mine_prs.py <out.json> owner/repo:lang [owner/repo:lang ...]
Keeps merged PRs whose production diff (non-test, non-doc, source files of the language) adds >= 150 lines over >= 3
files and that also change test files; drops bot, dependency, docs and release PRs. Ranked by production lines added.
"""
import json, re, subprocess, sys

OUT, *SPECS = sys.argv[1:]
EXT = {'go': ('.go',), 'python': ('.py',), 'typescript': ('.ts', '.tsx', '.mts', '.cts'), 'javascript': ('.js', '.mjs', '.cjs'),
       'rust': ('.rs',)}
TEST = re.compile(r'(^|/)(tests?|__tests__|spec|testdata|fixtures?|benches|examples?)(/|$)|(_test\.go|_test\.py|test_[^/]*\.py|\.test\.[jt]sx?|\.spec\.[jt]sx?|\.test-d\.ts)$')
SKIP_TITLE = re.compile(r'\b(bump|deps?|dependabot|renovate|release|changelog|docs?|typo|readme|ci|lint|format|chore|revert)\b', re.I)
Q = '''query($owner:String!,$name:String!,$cursor:String){repository(owner:$owner,name:$name){pullRequests(states:MERGED,first:50,after:$cursor,orderBy:{field:CREATED_AT,direction:DESC}){
 pageInfo{hasNextPage endCursor} nodes{number title mergedAt author{login} additions deletions changedFiles baseRefOid mergeCommit{oid}
 files(first:100){nodes{path additions deletions}}}}}}'''


def gql(owner, name, cursor):
    args = ['gh', 'api', 'graphql', '-f', 'query=' + Q, '-F', f'owner={owner}', '-F', f'name={name}']
    if cursor: args += ['-F', f'cursor={cursor}']
    r = subprocess.run(args, capture_output=True, text=True, timeout=120)
    if r.returncode: raise RuntimeError(r.stderr[:300])
    return json.loads(r.stdout)['data']['repository']['pullRequests']


out = []
for spec in SPECS:
    repo, lang = spec.split(':'); owner, name = repo.split('/')
    cursor, seen, kept = None, 0, 0
    for _ in range(8):                        # up to 400 most recent merged PRs
        page = gql(owner, name, cursor)
        for pr in page['nodes']:
            seen += 1
            files = pr['files']['nodes']
            if (pr['author'] or {}).get('login', '').endswith('[bot]') or SKIP_TITLE.search(pr['title']) or pr['changedFiles'] > 100:
                continue
            prod = [f for f in files if f['path'].endswith(EXT[lang]) and not TEST.search(f['path'])]
            tests = [f for f in files if TEST.search(f['path'])]
            add = sum(f['additions'] for f in prod)
            if add >= 150 and len(prod) >= 3 and tests:
                kept += 1
                out.append(dict(repo=repo, lang=lang, number=pr['number'], title=pr['title'], merged=pr['mergedAt'],
                                base=pr['baseRefOid'], merge=(pr['mergeCommit'] or {}).get('oid'), prod_add=add,
                                prod_del=sum(f['deletions'] for f in prod), prod_files=len(prod), test_files=len(tests),
                                url=f'https://github.com/{repo}/pull/{pr["number"]}'))
        if not page['pageInfo']['hasNextPage']: break
        cursor = page['pageInfo']['endCursor']
    print(f'{repo:28s} seen {seen:4d} kept {kept:3d}', flush=True)
out.sort(key=lambda x: (x['lang'], x['repo'], -x['prod_add']))
json.dump(out, open(OUT, 'w'), indent=1)
print('wrote', OUT, len(out))
