#!/usr/bin/env python3
"""units_md.py <workdir>: rewrite <workdir>/UNITS.md in the layout and wording of v3's write_units_md (v3/prep.py), language-neutral.

Inputs: <workdir>/STATIC.json (units, def-use edges, entries with top callers) and the diff block of each unit in the
static layer's UNITS.md. Sections: intro; static dependency map (groups of changed files linked by def-use, with depth,
literal share and base-reachable share); callers above the changed code; one section per unit with its call path and diff."""
import collections, json, os, re, sys

STR = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'|`(?:[^`\\]|\\.)*`')


def literal_share(texts):
    added = '\n'.join(l[1:] for t in texts for l in t.splitlines() if l.startswith('+') and not l.startswith('+++'))
    tot = len(re.sub(r'\s', '', added))
    lit = sum(len(re.sub(r'\s', '', m.group(0))) for m in STR.finditer(added))
    return round(lit / tot, 2) if tot else 0.0


def main():
    W = os.path.abspath(sys.argv[1])
    st = json.load(open(os.path.join(W, 'STATIC.json')))
    old = open(os.path.join(W, 'UNITS.md')).read()
    diffs = {}
    for m in re.finditer(r'^## (U\d+)\s.*?\n```diff\n(.*?)\n```', old, re.S | re.M):
        diffs[m.group(1)] = m.group(2)
    units = st['units']; byid = {u['id']: u for u in units}
    code = {u['id'] for u in units if u.get('code')}
    # groups: weak components of def-use edges between code units (A -> B: A's added code uses a name B's added code defines)
    adj = collections.defaultdict(set); fedges = set()
    for e in st.get('edges', []):
        a, b = e['to'], e['from']
        if a in code and b in code and e.get('strong', True):
            adj[a].add(b); adj[b].add(a)
            fa, fb = byid[a]['path'], byid[b]['path']
            if fa != fb: fedges.add((fa, fb))
    seen, groups = set(), []
    for u in sorted(code):
        if u in seen: continue
        comp, todo = set(), [u]
        while todo:
            x = todo.pop()
            if x in comp: continue
            comp.add(x); todo += list(adj[x] - comp)
        seen |= comp
        files = sorted({byid[x]['path'] for x in comp})
        fe = sorted((a, b) for a, b in fedges if a in files and b in files)
        succ = collections.defaultdict(set)
        for a, b in fe: succ[a].add(b)
        memo = {}
        def depth(f, stack=()):
            if f in memo: return memo[f]
            if f in stack: return 1
            memo[f] = 1 + max([depth(g, stack + (f,)) for g in succ[f]] or [0]); return memo[f]
        groups.append({'units': sorted(comp), 'files': files, 'file_edges': fe, 'lines': sum(byid[x]['changed'] for x in comp),
                       'file_depth': max([depth(f) for f in files] or [1])})
    groups.sort(key=lambda g: -g['lines'])
    L = []
    L.append('# Change units of the pull request\n\nEach unit is one original hunk (a new or deleted file is one unit; a long new source file is cut into `filepart` units at its top-level declarations, and its leading imports come with every part).\n')
    L.append('## Static dependency map of the changed files\n\nGroups of changed files linked by definitions and uses in the PR version '
             '(largest first; `A -> B` means A uses a name B defines; depth = longest such path; literal share = share of added code inside string '
             'literals; a high share means catalogue data or prose, which tests can check only thinly; base-reachable share = share of the changed lines that callers existing in the base reach, so tests need no new names). Treat it as a starting map and confirm it in the code.\n')
    for k, g in enumerate([g for g in groups if g['lines'] >= 20][:8]):
        dens = literal_share([diffs.get(u, '') for u in g['units']])
        reach = sum(byid[u]['changed'] for u in g['units'] if any(t.get('in_base') for t in byid[u].get('top_callers') or []))
        L.append('- G%d: %d lines, depth %d, %d files, literal share %.2f, base-reachable share %.2f, units %s' % (
            k + 1, g['lines'], g['file_depth'], len(g['files']), dens, round(reach / max(1, g['lines']), 2), ' '.join(g['units'])))
        for a, b in g['file_edges'][:20]:
            L.append('    - %s -> %s' % (a.split('/')[-1], b.split('/')[-1]))
    L.append('')
    ents = st.get('entries') or []
    if ents:
        L.append('## Callers above the changed code (test-entry candidates)\n\nFunctions that call down into the changed code, found by static call-graph '
                 'analysis of the PR version. Testing from these keeps the solver free in how the changed code is written. '
                 '`in base` = exists before the PR (no new name needed); `lines` = changed lines reachable below it.\n')
        for e in ents[:15]:
            ur = e.get('units_reached') or []
            L.append('- %s  (%s, %s, %d lines; units %s)' % (e['entry'], 'in base' if e.get('in_base') else 'new',
                     'exported' if e.get('public') else 'internal', sum(byid[u]['changed'] for u in ur if u in byid), ' '.join(ur[:14])))
        L.append('')
    for u in units:
        top = ''
        tc = u.get('top_callers') or []
        if tc: top = '\ncalled from above by: %s\n' % ' <- '.join(reversed([x.split('::')[-1] for x in tc[0]['chain']]))
        L.append('## %s  %s  (%s, %d changed lines)\n%s\n```diff\n%s\n```\n' % (u['id'], u['path'], u['kind'], u['changed'], top, diffs.get(u['id'], '').rstrip()))
    open(os.path.join(W, 'UNITS.md'), 'w').write('\n'.join(L))
    print('UNITS.md: %d units, %d groups' % (len(units), len(groups)))


if __name__ == '__main__':
    main()
