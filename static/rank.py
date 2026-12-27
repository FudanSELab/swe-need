#!/usr/bin/env python3
"""Rank the PRs by chain suitability and print per-language statistics.  Writes ranking.json / ranking.md next to out/."""
import json, os, sys, shutil, collections, statistics
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analyze_pr import graph_metrics
HERE = os.path.dirname(os.path.abspath(__file__))
SUB = 5   # a substantive unit has at least this many added lines


BREADTH_SHARE, BREADTH_MIN_GROUP, BREADTH_PENALTY = 0.6, 3, 25


def breadth(ub):
    """share of the behavioural substantive units that are hunks inside arms (case / if / else / match) of ONE function body.
 -> (unit share, line share, group size, group name)"""
    beh = [u for u in ub.values() if u['code'] and u.get('behavioural') and len(u['added']) >= SUB]
    if not beh: return 0.0, 0.0, 0, None
    groups = {}
    for u in beh:
        if u.get('arm') and u.get('enclosing'): groups.setdefault((u['path'], u['enclosing'][0]), []).append(u)
    if not groups: return 0.0, 0.0, 0, None
    k, g = max(groups.items(), key=lambda kv: len(kv[1]))
    return len(g) / len(beh), sum(len(u['added']) for u in g) / max(1, sum(len(u['added']) for u in beh)), len(g), '%s::%s' % (k[0].split('/')[-1], k[1])


import re
TITLE_PEN, BODY_PEN = 30, 10
# (kind, regex).  Title patterns weigh TITLE_PEN (the PR is *about* this); body patterns look at the first 400 chars of the description only (BODY_PEN)
KIND_PATTERNS = [
    ('refactor', r'\brefactor|\brestructur|\breorgani[sz]|\bsimplif(y|ied|ication)|\bde-?duplicat|\bextract(ed|ing)?\b.*\b(into|helper|function|module)|\bmove[sd]? .* (to|into)\b|\bsplit\b.*\b(into|file)'),
    ('cleanup', r'\bclean[- ]?up\b|\btidy|\bremove (unused|dead|deprecated|legacy)|\bdead code|\bdrop (unused|support)|\bdeprecat'),
    ('rename', r'\brename[sd]?\b|\brenaming\b'),
    ('chore', r'^(chore|ci|build|style|release|deps?|bump)\b|\bbump\b|\bupgrade (deps|dependenc)|\bdependabot|\blint(ing|er)?\b|\bformat(ting)?\b|\bprettier|\bversion packages\b|\bchangeset'),
    ('perf', r'^perf\b|\bperf(ormance)?\b|\boptimi[sz]|\bspeed[- ]?up|\bfaster\b|\bmemoiz|\bcach(e|ing) (the|for)\b'),
    ('types-only', r'\btypes?[- ]only\b|\((types?|typings?)\)|^types?:|\b(fix|improve|update|tighten|refine|better|stricter|add)\s+(the\s+)?(type|typing)s?\b|\bgenerics?\b.*\btypes?\b|\btype (inference|safety|definitions?|annotations?)\b'),
    ('docs', r'^docs?\b|\bdocs?\b(?!\w)|\bdocumentation|\breadme|\bchangelog|\btypo'),
    ('test-only', r'^test(s|ing)?\b|\badd(ed|ing)? (more |some )?tests?\b|\btest coverage|\bflaky'),
]
KIND_RE = [(k, re.compile(p, re.I)) for k, p in KIND_PATTERNS]


def title_penalty(pm):
    """-> (penalty, [reasons])  explainable: every reason names the kind and where it matched"""
    if not pm: return 0, []
    reasons, pen = [], 0
    title = pm.get('title', '')
    for k, rx in KIND_RE:
        m = rx.search(title)
        if m: reasons.append('title:%s:%s' % (k, m.group(0)[:30])); pen = TITLE_PEN
    if not reasons:
        lead = (pm.get('body') or '')[:400]
        for k, rx in KIND_RE:
            if k in ('docs', 'chore', 'test-only'): continue   # templates mention these everywhere
            m = rx.search(lead)
            if m: reasons.append('body:%s:%s' % (k, m.group(0)[:30])); pen = BODY_PEN; break
    for l in pm.get('labels', []):
        if re.search(r'refactor|cleanup|chore|perf|documentation|docs|dependencies', l, re.I): reasons.append('label:' + l); pen = max(pen, TITLE_PEN)
    return pen, reasons


def metrics(d, pm=None):
    ub = {u['id']: u for u in d['units']}
    sub = {i for i, u in ub.items() if u['code'] and len(u['added']) >= SUB}
    es = [(e['from'], e['to']) for e in d['edges'] if e['strong'] and e['from'] in sub and e['to'] in sub]
    lp_old, join_old, _c, _i, _ch = graph_metrics(sorted(sub), es)
    # runtime chain: call + value edges only (type / field references ignored); legacy STATIC.json without kinds falls back to all strong edges
    has_k = any('rt' in e for e in d['edges'])
    es_rt = [(e['from'], e['to']) for e in d['edges'] if (e.get('rt') if has_k else e['strong']) and e['from'] in sub and e['to'] in sub]
    lp, join, comps, iso, chain = graph_metrics(sorted(sub), es_rt)
    b_unit, b_line, b_n, b_name = breadth(ub)
    breadth_flag = (b_unit >= BREADTH_SHARE or b_line >= BREADTH_SHARE) and b_n >= BREADTH_MIN_GROUP
    ent = [e for e in d['entries'] if e['in_base'] and e['kind'] != 'module']
    best = None
    for e in sorted(ent, key=lambda e: (not e['public'], -len(set(e['units_reached']) & set(chain)), -len(set(e['units_reached']) & sub))):
        best = e; break
    # best entry among public in-base ones by number of chain units reached
    pub = [e for e in ent if e['public']]
    def reach(e): return len(set(e['units_reached']) & set(chain))
    bp = max(pub, key=lambda e: (reach(e), len(set(e['units_reached']) & sub)), default=None)
    bi = max(ent, key=lambda e: (reach(e), len(set(e['units_reached']) & sub)), default=None)
    newp = [e for e in d['entries'] if not e['in_base'] and e['public'] and e['kind'] != 'module']
    bn = max(newp, key=lambda e: (reach(e), len(set(e['units_reached']) & sub)), default=None)
    sub_lines = sum(len(ub[i]['added']) for i in sub)
    tot = max(1, sum(len(u['added']) for u in ub.values() if u['code']))
    m = d['metrics']
    chain_reach_pub = reach(bp) if bp else 0
    chain_reach_any = reach(bi) if bi else 0
    ok_chain = lp >= 4 or (lp == 3 and join)
    ok_entry = chain_reach_pub >= 3
    ok_entry_any = chain_reach_any >= 3
    ok_new = (bn is not None and reach(bn) >= 3)
    ok_size = 120 <= (d.get('prod_add') or 0) <= 3000
    ok_sub = sub_lines / tot >= 0.6
    score_old = (4 if ok_entry_any else 0) + lp_old * 10 + min(chain_reach_any, 8) * 3 + (6 if ok_entry else 0) + min(sub_lines, 1500) / 300 + (8 if (lp_old >= 4 or (lp_old == 3 and join_old)) else 0)
    score = (4 if ok_entry_any else 0) + lp * 10 + min(chain_reach_any, 8) * 3 + (6 if ok_entry else 0) + min(sub_lines, 1500) / 300 + (8 if ok_chain else 0) - (BREADTH_PENALTY if breadth_flag else 0)
    suitable = ok_chain and (ok_entry_any or ok_new) and ok_size and ok_sub and not breadth_flag
    tier = 'A' if suitable and ok_entry_any else ('B' if suitable else '-')
    pen, pen_reasons = title_penalty(pm)
    score -= pen
    suitable_raw = suitable
    suitable = suitable and pen < TITLE_PEN
    tier = 'A' if suitable and ok_entry_any else ('B' if suitable else '-')
    return {'suitable_raw': suitable_raw, 'kind_penalty': pen, 'kind_reasons': pen_reasons, 'key': '%s#%d' % (d['repo'], d['number']), 'repo': d['repo'], 'lang': d['lang'], 'title': d['title'], 'prod_add': d.get('prod_add'),
            'units': m['units'], 'sub_units': len(sub), 'sub_lines_share': round(sub_lines / tot, 2), 'edges_strong': m['edges_strong'],
            'precise_share': round(m['edges_precise'] / max(1, m['edges_strong']), 2), 'lp_all': m['longest_path'], 'lp_sub': lp, 'join_sub': join, 'chain_sub': chain,
            'lp_sub_all_edges': lp_old, 'edges_rt_sub': len(es_rt), 'edges_forward_sub': len([1 for e in d['edges'] if has_k and not e.get('rt') and (e.get('ref_kinds') or {}).get('forward') and e['from'] in sub and e['to'] in sub]), 'edges_all_sub': len(es), 'breadth_unit_share': round(b_unit, 2), 'breadth_line_share': round(b_line, 2), 'breadth_group': b_name, 'breadth_group_n': b_n, 'breadth_flag': breadth_flag, 'score_old': round(score_old, 1), 'ref_kinds': has_k, 'comps_sub': comps, 'isolated_sub': iso, 'isolated_all': m['isolated'], 'entries_in_base': m['entries_in_base'], 'entries_pub': m['entries_in_base_public'],
            'best_pub_entry': bp['entry'] if bp else None, 'chain_reach_pub': chain_reach_pub, 'best_any_entry': bi['entry'] if bi else None, 'chain_reach_any': chain_reach_any,
            'reachable_lines_share': round(m['lines_reachable_from_base_entry'] / tot, 2), 'ok_chain': ok_chain, 'ok_entry_pub': ok_entry, 'ok_entry_any': ok_entry_any,
            'ok_size': ok_size, 'ok_sub': ok_sub, 'suitable': suitable, 'tier': tier, 'ok_new_entry': ok_new, 'best_new_entry': bn['entry'] if bn else None, 'chain_reach_new': reach(bn) if bn else 0, 'score': round(score, 1), 'index_seconds': d['seconds'], 'heur_only': m['edges_heuristic_only'], 'py_filtered': m['python_filtered_refs'], 'unindexed_files': len(m['code_files_without_index'])}


def main_full():
    """whole pool: ranking_full.json + ranking_full.txt (per language top 30)"""
    pool = {}
    for f in ('cands_2023plus.json', 'cands_pool.json'):
        p = HERE + '/' + f
        if os.path.exists(p):
            for c in json.load(open(p)): pool['%s#%d' % (c['repo'], c['number'])] = c
    metas = json.load(open(HERE + '/pr_meta.json')) if os.path.exists(HERE + '/pr_meta.json') else {}
    rows, failed, skipped = [], [], []
    od = HERE + '/out'
    for k, c in pool.items():
        d = '%s/%s__%d' % (od, c['repo'].replace('/', '_'), c['number'])
        if os.path.exists(d + '/STATIC.json'):
            try:
                r = metrics(json.load(open(d + '/STATIC.json')), metas.get(k))
                r['url'] = c['url']; r['merged'] = c['merged']; r['body_head'] = (metas.get(k, {}).get('body') or '')[:160].replace('\n', ' ')
                rows.append(r)
            except Exception as e: failed.append((k, 'rank:' + str(e)[:80]))
        elif os.path.exists(d + '/SKIP.json'): skipped.append(k)
        else: failed.append((k, 'no STATIC.json'))
    rows.sort(key=lambda r: (-r['suitable'], r['tier'], -r['score']))
    for i, r in enumerate(rows): r['rank'] = i + 1
    json.dump({'rows': rows, 'failed': failed, 'skipped_size': skipped, 'pool': len(pool)}, open(HERE + '/ranking_full.json', 'w'), indent=1)
    lg = collections.defaultdict(list)
    for r in rows: lg[r['lang']].append(r)
    o = ['# polyglot static ranking (full pool): %d candidates, %d analysed, %d failed, %d skipped (size)' % (len(pool), len(rows), len(failed), len(skipped)),
         '# columns: key | add=prod lines | lp_sub=longest runtime-edge chain among substantive units | join | entries_in_base | reach=chain units reachable from best in-base entry | breadth | kind penalty | tier | title', '']
    for l, rs in sorted(lg.items()):
        o.append('## %s: analysed %d, suitable %d (raw %d), tier A %d, breadth-flagged %d, kind-penalised %d' % (l, len(rs), sum(r['suitable'] for r in rs), sum(r['suitable_raw'] for r in rs), sum(r['tier'] == 'A' for r in rs), sum(r['breadth_flag'] for r in rs), sum(r['kind_penalty'] >= TITLE_PEN for r in rs)))
        for r in rs[:30]:
            o.append('%-34s add=%4s lp=%d join=%d entries=%d reach=%d/%d br=%s kp=%d tier=%s score=%.0f | %s' % (r['key'], r['prod_add'], r['lp_sub'], r['join_sub'], r['entries_in_base'], r['chain_reach_any'], r['sub_units'],
                 ('%.2f' % r['breadth_unit_share']) if r['breadth_flag'] else '-', r['kind_penalty'], r['tier'], r['score'], r['title'][:70]))
        o.append('')
    open(HERE + '/ranking_full.txt', 'w').write('\n'.join(o))
    print('\n'.join(o[:3]))


def main():
    if '--full' in sys.argv: return main_full()
    rows = []
    od = HERE + '/out'
    for k in sorted(os.listdir(od)):
        p = '%s/%s/STATIC.json' % (od, k)
        if os.path.exists(p):
            try: rows.append(metrics(json.load(open(p))))
            except Exception as e: print('rank fail', k, e)
    rows.sort(key=lambda r: (-r['suitable'], r['tier'], -r['score']))
    v1 = HERE + '/ranking_v1.json'
    if not os.path.exists(v1) and os.path.exists(HERE + '/ranking.json'): shutil.copy(HERE + '/ranking.json', v1)
    old_rank = {r['key']: i + 1 for i, r in enumerate(json.load(open(v1)))} if os.path.exists(v1) else {}
    for i, r in enumerate(rows): r['rank'] = i + 1; r['old_rank'] = old_rank.get(r['key'])
    json.dump(rows, open(HERE + '/ranking.json', 'w'), indent=1)
    lg = collections.defaultdict(list)
    for r in rows: lg[r['lang']].append(r)
    print('| lang | PRs | median edges | median index s | tierA | tierB | heuristic-only edges | python-filtered refs |')
    for l, rs in sorted(lg.items()):
        print('| %s | %d | %s | %s | %d | %d | %d | %d |' % (l, len(rs), statistics.median(r['edges_strong'] for r in rs), statistics.median(r['index_seconds'] for r in rs),
              sum(r['tier'] == 'A' for r in rs), sum(r['tier'] == 'B' for r in rs), sum(r['heur_only'] for r in rs), sum(r['py_filtered'] for r in rs)))
    print()
    print('| lang | PRs | median units | median lp_sub | lp_sub>=4 | join3 | entry-pub ok | entry-any ok | suitable | precise edge share | unindexed |')
    for l, rs in sorted(lg.items()):
        med = lambda k: statistics.median([r[k] for r in rs])
        print('| %s | %d | %s | %s | %d | %d | %d | %d | %d | %.2f | %d |' % (l, len(rs), med('units'), med('lp_sub'), sum(r['lp_sub'] >= 4 for r in rs), sum(r['lp_sub'] == 3 and r['join_sub'] for r in rs),
              sum(r['ok_entry_pub'] for r in rs), sum(r['ok_entry_any'] for r in rs), sum(r['suitable'] for r in rs), statistics.mean(r['precise_share'] for r in rs), sum(r['unindexed_files'] > 0 for r in rs)))
    print()
    print('| new | old | PR | lang | lp(all->rt) | breadth | tier | title |')
    for r in rows[:15]:
        print('| %d | %s | %s | %s | %d -> %d | %s | %s | %s |' % (r['rank'], r['old_rank'], r['key'], r['lang'], r['lp_sub_all_edges'], r['lp_sub'],
              ('%.2f %s' % (r['breadth_unit_share'], r['breadth_group'])) if r['breadth_flag'] else '-', r['tier'], r['title'][:40]))
    print()
    for r in rows[:25]:
        print('%-26s %-10s add=%4d sub=%2d lp=%d join=%d reachPub=%d reachAny=%d suit=%s score=%.0f %s' % (r['key'], r['lang'], r['prod_add'], r['sub_units'], r['lp_sub'], r['join_sub'], r['chain_reach_pub'], r['chain_reach_any'], r['tier'], r['score'], r['title'][:50]))


if __name__ == '__main__':
    main()
