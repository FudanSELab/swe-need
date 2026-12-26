#!/usr/bin/env python3
"""polyglot static stage for one PR: units -> SCIP index -> depgraph -> entries -> STATIC.json / UNITS.md
usage: analyze_pr.py <repo> <number> [--keep]
Reads cands_2023plus.json and/or cands_pool.json next to this file, in that order."""
import json, os, re, shutil, subprocess, sys, time, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tsdefs, units as U, indexers, refkind
from common import excluded, is_test, lang_of_path, LANGS

HERE = os.path.dirname(os.path.abspath(__file__))
BASEDIR = os.environ.get('POLY_STATIC', os.path.dirname(os.path.abspath(__file__)))
CALLABLE_KINDS = {'function', 'method', 'class', 'struct', 'trait'}
NODE_KINDS = {'function', 'method', 'class', 'struct', 'trait', 'const', 'field', 'enum', 'interface', 'type', 'macro', 'mod'}
ARM_HEAD = re.compile(r'(case\b|default\b|if\b|else\b|\}\s*else\b|elif\b|\}\s*elif\b|elseif\b|when\b)')
RS_ARM = re.compile(r'[\w:\.\(\)\|"\' _,&]+(\s+if\s+[^=]+)?=>')
KEYWORDS = set('self this super new return const let var def class fn pub use mod impl for while if else true false none null undefined string number boolean any void type interface enum from import export default async await function struct trait where match loop break continue try catch finally throw raise with yield lambda None True False'.split())


ARM_NODES = {'switch_case', 'switch_default', 'case_clause', 'match_arm', 'expression_case', 'default_case', 'type_case', 'communication_case',
             'if_statement', 'elif_clause', 'else_clause', 'if_expression', 'ternary_expression'}
FUNC_NODES = {'function_declaration', 'method_definition', 'function_item', 'function_definition', 'arrow_function', 'function_expression', 'method_declaration',
              'generator_function_declaration', 'func_literal', 'closure_expression'}


def _in_arm(info, row):
    """first non-blank added row (0-based) lies inside an arm node of its function"""
    root = info.get('root'); lines = info['lines']
    if root is None or row >= len(lines): return False
    col = len(lines[row]) - len(lines[row].lstrip())
    try: n = root.descendant_for_point_range((row, col), (row, col + 1))
    except Exception: return False
    while n is not None:
        if n.type in FUNC_NODES: return False
        if n.type in ARM_NODES and n.start_point[0] <= row: return True
        n = n.parent
    return False


def fam(lang):
    return {'typescript', 'javascript'} if lang in ('typescript', 'javascript') else {lang}


def sym_name(sym):
    s = sym.strip()
    if s.startswith('local '): return '<local>'
    m = re.search(r'([^/#.()\[\]:`\s]+|`[^`]+`)[#.:()\[\]!]*$', s)
    n = m.group(1).strip('`') if m else s
    return n


def sym_names2(sym):
    ps = re.findall(r'`([^`]+)`|([A-Za-z_$][\w$]*)', sym.split(' ', 4)[-1] if sym.count(' ') >= 4 else sym)
    return [a or b for a, b in ps][-2:]


def log(msg):
    print('[%s] %s' % (time.strftime('%H:%M:%S'), msg), flush=True)


def load_candidates(directory):
    pools = []
    for name in ('cands_2023plus.json', 'cands_pool.json'):
        try:
            with open(os.path.join(directory, name), encoding='utf-8') as f:
                pool = json.load(f)
        except FileNotFoundError:
            continue
        if not isinstance(pool, list):
            raise TypeError(f'Expected a list in {name}')
        pools.append(pool)
    if not pools:
        raise FileNotFoundError(f'Expected cands_pool.json or cands_2023plus.json in {directory}')
    return [row for pool in pools for row in pool]


def main():
    repo, number = sys.argv[1], int(sys.argv[2])
    cands = load_candidates(HERE)
    c = next(x for x in cands if x['repo'] == repo and x['number'] == number)
    key = '%s__%d' % (repo.replace('/', '_'), number)
    out = os.path.join(HERE, 'out', key); os.makedirs(out, exist_ok=True)
    res = analyze(c, out)
    write_md(res, out)
    m = res['metrics']
    log('%s units=%d code=%d edges=%d strong=%d lp=%d comps=%d iso=%d entries_in_base=%d' % (
        key, m['units'], m['code_units'], m['edges_all'], m['edges_strong'], m['longest_path'], m['components'], m['isolated'], m['entries_in_base']))


def analyze(c, out):
    lang = LANGS[c['lang']]
    key = '%s__%d' % (c['repo'].replace('/', '_'), c['number'])
    gd = '%s/repos/%s.git' % (BASEDIR, c['repo'].replace('/', '_'))
    # 12-04: use /dev/shm/pg_rt/static_work for temporary git worktrees & SCIP indexing when RAM headroom allows
    work_root = '%s/work' % BASEDIR
    try:
        if os.path.isdir('/dev/shm') and shutil.disk_usage('/dev/shm').free >= 22 * 2**30:
            work_root = '/dev/shm/pg_rt/static_work'
            os.makedirs(work_root, exist_ok=True)
    except OSError:
        pass
    W = '%s/%s' % (work_root, key); wt = W + '/merge'
    shutil.rmtree(W, ignore_errors=True); os.makedirs(W)
    subprocess.run(['git', '--git-dir', gd, 'worktree', 'prune'], capture_output=True)
    for attempt in range(6):   # concurrent worktree creation on one bare repo can fail transiently
        r = subprocess.run(['git', '--git-dir', gd, 'worktree', 'add', '-q', '--detach', wt, c['merge']], capture_output=True, text=True)
        if not r.returncode: break
        time.sleep(3 + attempt * 3); shutil.rmtree(wt, ignore_errors=True)
    if r.returncode: raise RuntimeError(r.stderr)
    try:
        return _analyze(c, lang, key, gd, wt, W, out)
    finally:
        subprocess.run(['git', '--git-dir', gd, 'worktree', 'remove', '--force', wt], capture_output=True)
        shutil.rmtree(W, ignore_errors=True)


def _analyze(c, lang, key, gd, wt, W, out):
    t0 = time.time()
    units, infos, renames = U.build_units(gd, c['base'], c['merge'], wt, log)
    log('%s: %d units' % (key, len(units)))
    code_paths = sorted({u['path'] for u in units if u['code'] and u['lang'] in fam(lang)})
    docs, imeta = indexers.index_repo(lang, wt, code_paths, W, log)
    # ---------------------------------------------------------------- per-file syntax info of every indexed production file
    def info_of(p):
        if p not in infos:
            try: infos[p] = tsdefs.parse_file(lang_of_path(p), p, open(wt + '/' + p, 'rb').read()) if lang_of_path(p) else None
            except Exception: infos[p] = None
        return infos[p]
    unit_of = {}   # (path, line1) -> uid
    for u in units:
        for l in u['added']: unit_of[(u['path'], l)] = u['id']
    ubyid = {u['id']: u for u in units}

    def gkey(path, sym): return path + '|' + sym if sym.startswith('local ') else sym
    def _def_kind(info, sl, sc):
        m = info.get('_pos')
        if m is None:
            m = info['_pos'] = {(d.nl, d.nc): d.kind for d in info['defs']}
        return m.get((sl, sc))
    # ---------------------------------------------------------------- definitions per unit
    def_at = {}          # (path, sl, sc) -> sym   (SCIP definition occurrences, changed files)
    symkind = {}         # gsym -> tsdefs kind of the definition (function, method, class, const, field, type, ...)
    defs_of = collections.defaultdict(set)   # gsym -> {uid}
    sym_meta = {}
    for p in code_paths:
        d = docs.get(p)
        if not d: continue
        for (sl, sc, el, ec, sym, roles, enc) in d['occ']:
            if roles & 1 and sym:
                def_at[(p, sl, sc)] = sym
                if sym.rstrip().endswith('/'): continue
                _in = info_of(p)
                if _in:
                    _k = _def_kind(_in, sl, sc)
                    if _k: symkind.setdefault(gkey(p, sym), _k)
                uid = unit_of.get((p, sl + 1))
                if uid: defs_of[gkey(p, sym)].add(uid); sym_meta[gkey(p, sym)] = sym_name(sym)
    # defs added / changed by each unit (tree-sitter), changed ones keyed to their SCIP symbol where possible
    chg_of = collections.defaultdict(dict)   # gsym -> {uid: 'sig'|'body'}
    for u in units:
        u['adds'] = []; u['changes'] = []; u['enclosing'] = []; u['arm'] = False; u['behavioural'] = False
    by_path = collections.defaultdict(list)
    for u in units: by_path[u['path']].append(u)
    for p, us in by_path.items():
        info = info_of(p)
        if not info: continue
        defs = info['defs']
        for u in us:
            A = set(u['added'])
            touched = A | set(u.get('del_at') or [])
            if not touched: continue
            for d in defs:
                if d.kind in ('impl',): continue
                nl1 = d.nl + 1
                if nl1 in A:
                    u['adds'].append({'qual': d.qual, 'kind': d.kind, 'line': nl1, 'exported': bool(d.exported)})
                else:
                    # added/modified lines inside the definition; a deletion (del_at = new-file row of the line that followed it) counts only when it sits
                    # strictly inside the definition (LESSONS row 17: a deletion hunk next to `TimeoutTypes = ...` must not define it)
                    ts_ = [l for l in A if d.start + 1 <= l <= d.end + 1] + [l for l in (u.get('del_at') or ()) if d.start + 1 < l <= d.end + 1]
                    if ts_ and not any(o.start >= d.start and o.end <= d.end and o is not d and any(l in range(o.start + 1, o.end + 2) for l in ts_) and o.kind not in ('impl',) for o in defs):
                        sig = any(d.start + 1 <= l <= d.sig_end + 1 for l in ts_)
                        u['changes'].append({'qual': d.qual, 'kind': d.kind, 'sig': sig, 'line': nl1})
                        sym = def_at.get((p, d.nl, d.nc))
                        if sym: chg_of[gkey(p, sym)][u['id']] = 'sig' if sig else 'body'
            if A:
                inn = tsdefs.innermost([d for d in defs if d.kind != 'impl'], min(A) - 1)
                chain = []
                while inn is not None: chain.append(inn.qual); inn = defs[inn.parent] if inn.parent is not None else None
                u['enclosing'] = chain[:1] if chain else []
                # branch-arm hunk: the added lines sit inside a case / if / else / match arm of ONE function body and add no function (breadth, LESSONS row 8)
                innd = tsdefs.innermost([d for d in defs if d.kind != 'impl'], min(A) - 1)
                u['arm'] = bool(innd is not None and innd.kind in ('function', 'method') and not any(x['kind'] in CALLABLE_KINDS for x in u['adds'])
                                and _in_arm(info, next((l - 1 for l in sorted(A) if l - 1 < len(info['lines']) and info['lines'][l - 1].strip()), min(A) - 1)))
                u['behavioural'] = bool(any(x['kind'] in ('function', 'method', 'class', 'struct') for x in u['adds']) or (innd is not None and innd.kind in ('function', 'method')))

    # ---------------------------------------------------------------- reference edges (SCIP) + heuristic fallback
    edges = {}
    def edge(a, b, kind, via, precise, imp, rk='value'):
        if a == b: return
        e = edges.setdefault((a, b), {'from': a, 'to': b, 'kinds': set(), 'precise': False, 'heuristic': False, 'nonimport': False, 'via': {}, 'refk': {}, 'viak': {}})
        e['kinds'].add(kind)
        e['refk'][rk] = e['refk'].get(rk, 0) + 1
        e['viak'].setdefault(via, {}); e['viak'][via][rk] = e['viak'][via].get(rk, 0) + 1
        if precise: e['precise'] = True
        else: e['heuristic'] = True
        if not imp: e['nonimport'] = True
        e['via'][via] = e['via'].get(via, 0) + 1
    filtered = 0
    for p in code_paths:
        d = docs.get(p)
        if not d: continue
        lines = (info_of(p) or {}).get('lines') or []
        for (sl, sc, el, ec, sym, roles, enc) in d['occ']:
            if roles & 1 or not sym or sym.rstrip().endswith('/'): continue   # namespace/package symbols link every importer
            B = unit_of.get((p, sl + 1))
            if not B: continue
            g = gkey(p, sym)
            if g not in defs_of and g not in chg_of: continue
            if lang == 'python' and sl == el and sl < len(lines):
                tok = lines[sl][sc:ec]
                if tok not in sym_names2(sym) and tok != sym_name(sym): filtered += 1; continue
            imp = bool(roles & 2)
            nm = sym_name(sym)
            if nm.startswith('<'): nm = lines[sl][sc:ec] if sl == el and sl < len(lines) else nm
            root_ = (info_of(p) or {}).get('root')
            rk = refkind.classify(root_, sl, sc, el, ec, symkind.get(g), imp) if root_ is not None else ('import' if imp else 'value')
            for A in defs_of.get(g, ()): edge(A, B, 'def', nm, True, imp, rk)
            for A, k in chg_of.get(g, {}).items(): edge(A, B, k, nm, True, imp, rk)
    # heuristic: defs the index lacks (no SCIP definition at their name) matched by identifier text
    hdefs = collections.defaultdict(list)
    for u in units:
        info = infos.get(u['path'])
        if not info or not u['code']: continue
        A = set(u['added'])
        for d in info['defs']:
            if d.nl + 1 in A and (u['path'], d.nl, d.nc) not in def_at and len(d.name) >= 3 and d.name.lower() not in KEYWORDS:
                hdefs[d.name].append((u['id'], d))
    heur_n = 0
    for u in units:
        info = infos.get(u['path'])
        if not info or not u['code']: continue
        A = set(u['added'])
        occ_pos = {(o[0], o[1]) for o in (docs.get(u['path']) or {'occ': []})['occ']}
        for (l, col, text) in info['tokens']:
            if l + 1 not in A or text not in hdefs or (l, col) in occ_pos: continue
            hs = hdefs[text]
            if len(hs) != 1: continue
            a, d = hs[0]
            if a == u['id'] or (d.nl == l and d.nc == col): continue
            root_ = info.get('root')
            rk = refkind.classify(root_, l, col, l, col + len(text), d.kind) if root_ is not None else 'value'
            edge(a, u['id'], 'def', text, False, False, rk); heur_n += 1
    # ---------------------------------------------------------------- graph metrics
    code_ids = [u['id'] for u in units if u['code']]
    E = []
    for e in edges.values():
        e['strong'] = bool(e['kinds'] & {'def', 'sig'}) and (e['nonimport'] or e['heuristic'])
        e['rt'] = e['strong'] and any(e['refk'].get(k) for k in refkind.RUNTIME)     # backed by a runtime reference (call / value)
        E.append(e)
    strong = [(e['from'], e['to']) for e in E if e['strong'] and ubyid[e['from']]['code'] and ubyid[e['to']]['code']]
    lp, join, comps, iso, longest = graph_metrics(code_ids, strong)
    rt_e = [(e['from'], e['to']) for e in E if e['rt'] and ubyid[e['from']]['code'] and ubyid[e['to']]['code']]
    lp_rt, join_rt, _c, _i, longest_rt = graph_metrics(code_ids, rt_e)
    # ---------------------------------------------------------------- caller graph / entries
    ent = entries(lang, c, gd, wt, units, infos, docs, info_of, def_at, renames, ubyid)
    for u in units:
        u['top_callers'] = ent['unit_top'].get(u['id'], [])
    reach_in_base = set()
    for e in ent['entries']:
        if e['in_base']: reach_in_base |= set(e['units_reached'])
    res = {
        'repo': c['repo'], 'number': c['number'], 'lang': lang, 'title': c.get('title'), 'base': c['base'], 'merge': c['merge'],
        'prod_add': c.get('prod_add'), 'index': imeta, 'seconds': round(time.time() - t0),
        'metrics': {'units': len(units), 'code_units': len(code_ids), 'added_lines': sum(len(u['added']) for u in units),
                    'edges_all': len(E), 'edges_strong': len(strong), 'edges_precise': sum(1 for e in E if e['strong'] and e['precise']),
                    'edges_heuristic_only': sum(1 for e in E if e['strong'] and not e['precise']), 'edges_import_only': sum(1 for e in E if not e['strong']),
                    'longest_path': lp, 'has_join': join, 'edges_rt': len(rt_e), 'longest_path_rt': lp_rt, 'has_join_rt': join_rt, 'longest_chain_rt': longest_rt, 'components': comps, 'isolated': iso, 'longest_chain': longest,
                    'python_filtered_refs': filtered, 'heuristic_token_hits': heur_n,
                    'entries_in_base': sum(1 for e in ent['entries'] if e['in_base']),
                    'entries_in_base_public': sum(1 for e in ent['entries'] if e['in_base'] and e['public']),
                    'best_entry_units': max([len(e['units_reached']) for e in ent['entries'] if e['in_base'] and e['public']] or [0]),
                    'best_entry_lines': max([e['lines_reached'] for e in ent['entries'] if e['in_base'] and e['public']] or [0]),
                    'lines_reachable_from_base_entry': sum(len(ubyid[i]['added']) for i in reach_in_base),
                    'indexed_docs': imeta.get('docs', 0), 'code_files_without_index': [p for p in code_paths if p not in docs][:20]},
        'units': [{k: v for k, v in u.items() if k not in ('text',)} | {'text_lines': len(u['text'].splitlines())} for u in units],
        'edges': [{'from': e['from'], 'to': e['to'], 'kinds': sorted(e['kinds']), 'strong': e['strong'], 'rt': e['rt'], 'ref_kinds': e['refk'], 'via_kinds': {k: max(v, key=v.get) for k, v in e['viak'].items() if k in sorted(e['via'], key=lambda q: -e['via'][q])[:6]}, 'precision': 'precise' if e['precise'] else 'heuristic',
                   'import_only': not e['nonimport'] and not e['heuristic'], 'via': sorted(e['via'], key=lambda k: -e['via'][k])[:6]} for e in E],
        'entries': ent['entries'][:40], 'caller_graph': ent['stats'],
    }
    res['_texts'] = {u['id']: u['text'] for u in units}
    return res


def graph_metrics(nodes, edges):
    """longest path (in units, SCCs collapsed), join present on a >=3 path, weak components, isolated nodes, longest chain of unit ids"""
    adj = collections.defaultdict(set); radj = collections.defaultdict(set)
    for a, b in edges: adj[a].add(b); radj[b].add(a)
    # Tarjan
    idx, low, st, on, comp, n = {}, {}, [], set(), {}, [0]
    sys.setrecursionlimit(20000)
    def sc(v):
        idx[v] = low[v] = n[0]; n[0] += 1; st.append(v); on.add(v)
        for w in adj[v]:
            if w not in idx: sc(w); low[v] = min(low[v], low[w])
            elif w in on: low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            k = len(set(comp.values()))
            while True:
                w = st.pop(); on.discard(w); comp[w] = ('c', k)
                if w == v: break
    for v in nodes:
        if v not in idx: sc(v)
    cadj = collections.defaultdict(set); cin = collections.defaultdict(set)
    members = collections.defaultdict(list)
    for v in nodes: members[comp[v]].append(v)
    for a, b in edges:
        if comp[a] != comp[b]: cadj[comp[a]].add(comp[b]); cin[comp[b]].add(comp[a])
    memo = {}
    def lpf(x):
        if x not in memo:
            best = (1, [x])
            for y in cadj[x]:
                l, p = lpf(y)
                if l + 1 > best[0]: best = (l + 1, [x] + p)
            memo[x] = best
        return memo[x]
    best = (0, [])
    for x in members:
        r = lpf(x)
        if r[0] > best[0]: best = r
    # join on some path of length >= 3: a collapsed node with >= 2 distinct predecessors that themselves are reachable from a root chain
    join = any(len(cin[x]) >= 2 and any(len(cin[p]) >= 1 for p in cin[x]) for x in members) if best[0] >= 3 else False
    # weak components
    und = collections.defaultdict(set)
    for a, b in edges: und[a].add(b); und[b].add(a)
    seen, comps = set(), 0
    for v in nodes:
        if v in seen: continue
        comps += 1; stk = [v]
        while stk:
            x = stk.pop()
            if x in seen: continue
            seen.add(x); stk.extend(und[x] - seen)
    iso = sum(1 for v in nodes if not und[v])
    chain = [m for x in best[1] for m in sorted(members[x])]
    return best[0], join, comps, iso, chain


# ===================================================================== entries
def public_flag(lang, path, d, api_files, info):
    if d is None: return False
    if lang in ('typescript', 'javascript'):
        return bool(d.exported) and (path in api_files if api_files else True)
    if lang == 'python':
        if d.parent is None and d.name in api_files: return d.kind in ('function', 'class') and not d.nested
        if d.parent is not None and d.qual.split('.')[0] in api_files and not any(x.startswith('_') and not (x.startswith('__') and x.endswith('__')) for x in d.qual.split('.')): return True
        parts = [x for x in d.qual.split('.')]
        mods = [m for m in path[:-3].split('/') if m not in ('__init__', '__main__')]
        priv = lambda s: s.startswith('_') and not (s.startswith('__') and s.endswith('__'))
        return not any(priv(x) for x in parts) and not any(priv(m) for m in mods) and d.kind in ('function', 'method', 'class') and not d.nested
    if lang == 'go':
        last = d.name; top = d.qual.split('.')[0]
        return last[:1].isupper() and top[:1].isupper() and '/internal/' not in '/' + path and d.kind in ('function', 'method', 'struct', 'interface', 'type') or (d.name == 'main' and d.kind == 'function' and info is not None)
    if lang == 'rust':
        return bool(d.exported) and d.vis != 'pub(crate)' or (d.name == 'main' and d.kind == 'function' and d.parent is None)
    return False


def api_closure(lang, wt, infos, info_of):
    if lang == 'python':   # names re-exported by a package __init__ or listed in __all__ are the public API
        names = set()
        for root, dirs, files in os.walk(wt):
            rel = os.path.relpath(root, wt)
            if rel.startswith(('.git', 'node_modules', 'tests', 'docs')) or rel.count('/') > 3: dirs[:] = []; continue
            if '__init__.py' in files and not is_test(rel + '/__init__.py'):
                src = open(os.path.join(root, '__init__.py'), errors='replace').read()
                for m in re.finditer(r'from\s+\.[\w.]*\s+import\s+(\([^)]*\)|[^\n]+)', src):
                    for x in re.findall(r'(\w+)(?:\s+as\s+(\w+))?', m.group(1).replace('(', ' ').replace(')', ' ')):
                        names.add(x[0])
                for m in re.finditer(r'__all__\s*[+]?=\s*\[([^\]]*)\]', src): names |= set(re.findall(r'[\'"](\w+)[\'"]', m.group(1)))
        return names
    if lang not in ('typescript', 'javascript'): return set()
    cands = []
    for root, dirs, files in os.walk(wt):
        rel = os.path.relpath(root, wt)
        if rel.startswith(('node_modules', '.git')) or rel.count('/') > 3: dirs[:] = []; continue
        for f in files:
            if f in ('index.ts', 'index.js', 'index.mts', 'mod.ts', 'y.js', 'main.ts') and not excluded(os.path.join(rel, f)) and not is_test(os.path.join(rel, f)):
                if re.search(r'(^|/)(src|lib)?$', rel) or rel == '.': cands.append(os.path.normpath(os.path.join(rel, f)))
    api = set()
    def visit(p):
        if p in api: return
        api.add(p)
        info = info_of(p)
        if not info: return
        for spec in info['reexports']:
            if not spec.startswith('.'): continue
            t = os.path.normpath(os.path.join(os.path.dirname(p), spec))
            for ext in ('', '.ts', '.js', '.tsx', '.mts', '/index.ts', '/index.js'):
                if os.path.isfile(os.path.join(wt, t + ext)): visit(t + ext); break
            for ext in ('.ts', '.js'):   # ESM style './x.js' pointing at x.ts
                if spec.endswith('.js') and os.path.isfile(os.path.join(wt, os.path.normpath(os.path.join(os.path.dirname(p), spec[:-3] + '.ts')))):
                    visit(os.path.normpath(os.path.join(os.path.dirname(p), spec[:-3] + '.ts')))
    for cpath in cands: visit(cpath)
    return api


class _Rta:
    """v3 rule for dispatch calls (11-12): a call that reaches a class only through an implementation/override relationship counts when the code
    reachable from the caller creates that class.  Reachability runs forward over every edge (references, dispatch, VTA) of the PR version, so it
    over-approximates what the caller can run; instantiation is a textual match inside the body of a reachable definition, so it over-approximates
    creation too.  Both errors keep a caller, never drop one; a walk that hits the node cap also keeps it."""
    CAP = 40000

    def __init__(self, lang, wt, prod_docs, info_of, node_info, callers):
        self.lang, self.wt, self.docs, self.info_of, self.node_info = lang, wt, prod_docs, info_of, node_info
        self.callees = collections.defaultdict(set)
        for t, cs in callers.items():
            for x in cs: self.callees[x].add(t)
        self.makers, self.reach = {}, {}

    def cls_of(self, n):
        ni = self.node_info.get(n) or {}
        q = ni.get('qual') or ''
        if ni.get('kind') in ('class', 'struct', 'trait', 'interface', 'enum', 'type'): return q.split('.')[-1]
        if ni.get('kind') in ('method', 'field') and '.' in q: return q.split('.')[-2]
        return None

    def pats(self, k, lang):
        k = re.escape(k)
        if lang in ('typescript', 'javascript'): return [r'\bnew\s+[^\s(;]*?\b%s\s*[(<]' % k, r'\bnew\s+[^\s(;]*?\b%s\b' % k]
        if lang == 'python': return [r'(?<![\w])%s\s*\(' % k]
        if lang == 'go': return [r'(?<![\w])%s\s*\{' % k, r'\bnew\(\s*[\w.]*\b%s\s*\)' % k]
        if lang == 'rust': return [r'(?<![\w])%s\s*\{' % k, r'(?<![\w])%s::\w+\s*\(' % k]
        return [r'\b%s\b' % k]

    def makers_of(self, k):
        """definitions (node ids) whose PR-version body matches an instantiation of class k"""
        if k in self.makers: return self.makers[k]
        out = set()
        for p in self.docs:
            try: text = open(os.path.join(self.wt, p), errors='replace').read()
            except OSError: continue
            if k not in text: continue
            info = self.info_of(p)
            defs = [d for d in (info or {}).get('defs', []) if d.kind != 'impl' and d.kind in NODE_KINDS]
            lines = text.split('\n')
            for pat in self.pats(k, lang_of_path(p) or self.lang):
                for i, line in enumerate(lines):
                    if self.lang == 'rust' and re.match(r'\s*(pub(\([^)]*\))?\s+)?(impl|struct|enum|trait|union)\b', line): continue
                    if not re.search(pat, line): continue
                    inn = tsdefs.innermost(defs, i)
                    out.add('%s::%s' % (p, inn.qual) if inn else '%s::<module>' % p)
        self.makers[k] = out
        return out

    def reachable(self, root):
        if root in self.reach: return self.reach[root]
        seen = {root}; q = collections.deque([root]); capped = False
        while q:
            x = q.popleft()
            for y in self.callees.get(x, ()):
                if y not in seen:
                    seen.add(y); q.append(y)
                    if len(seen) > self.CAP: capped = True; q.clear(); break
        self.reach[root] = (seen, capped)
        return self.reach[root]

    def instantiated(self, root, target):
        k = self.cls_of(target)
        if not k: return True                         # no class to look for: keep the caller
        seen, capped = self.reachable(root)
        if capped: return True
        return bool(self.makers_of(k) & seen)


def entries(lang, c, gd, wt, units, infos, docs, info_of, def_at, renames, ubyid):
    """upward caller walk over non-test code: SCIP references (+ implementation relationships) from the PR version"""
    prod_docs = [p for p in docs if not excluded(p) and lang_of_path(p) in fam(lang)]
    node_of_pos = {}     # (path, line, col) -> node id
    node_info = {}       # node id -> dict(path, qual, kind, public, line)
    api = api_closure(lang, wt, infos, info_of)
    for p in prod_docs:
        info = info_of(p)
        if not info: continue
        for d in info['defs']:
            if d.kind == 'impl' or d.kind not in NODE_KINDS: continue
            nid = '%s::%s' % (p, d.qual)
            node_of_pos[(p, d.nl, d.nc)] = nid
            if nid not in node_info:
                node_info[nid] = {'path': p, 'qual': d.qual, 'kind': d.kind, 'line': d.nl + 1, 'public': public_flag(lang, p, d, api, info), 'exported': bool(d.exported)}
            else:
                node_info[nid]['public'] = node_info[nid]['public'] or public_flag(lang, p, d, api, info)
    sym_node = {}
    impl_of = collections.defaultdict(set)
    for p in prod_docs:
        for (sl, sc, el, ec, sym, roles, enc) in docs[p]['occ']:
            if roles & 1 and sym and not sym.startswith('local '):
                n = node_of_pos.get((p, sl, sc))
                if n: sym_node.setdefault(sym, n)
        for s, m in docs[p]['syms'].items():
            for i in m['impl']: impl_of[s].add(i)
    callers = collections.defaultdict(set)
    refpairs, disppairs = set(), set()     # (callee, caller): SCIP reference edges / edges added only through an implementation relationship
    kinds = {n: v['kind'] for n, v in node_info.items()}
    nref = 0
    for p in prod_docs:
        info = info_of(p)
        if not info: continue
        defs = [d for d in info['defs'] if d.kind != 'impl' and d.kind in NODE_KINDS]
        for (sl, sc, el, ec, sym, roles, enc) in docs[p]['occ']:
            if roles & 3 or not sym or sym.startswith('local '): continue
            t = sym_node.get(sym)
            if not t or kinds.get(t) == 'mod': continue
            inn = tsdefs.innermost(defs, sl)
            src = '%s::%s' % (p, inn.qual) if inn else '%s::<module>' % p
            if inn and (src == t or (sl == inn.nl and sc == inn.nc)): continue
            if src not in node_info: node_info[src] = {'path': p, 'qual': '<module>', 'kind': 'module', 'line': 1, 'public': False, 'exported': False}
            if src != t: callers[t].add(src); nref += 1; refpairs.add((t, src))
    ndisp = 0
    for s, impls in impl_of.items():
        a = sym_node.get(s)
        if not a: continue
        for i in impls:
            b = sym_node.get(i)
            if b:
                for x in list(callers.get(b, ())):
                    if x != a and x not in callers[a]: callers[a].add(x); ndisp += 1; disppairs.add((a, x))
    if lang == 'go': ndisp += go_vta(wt, node_info, callers, infos, info_of, c)
    # base existence
    base_cache = {}
    def in_base(n):
        ni = node_info[n]; p = ni['path']
        old = renames.get(p, p)
        if old not in base_cache:
            r = subprocess.run(['git', '--git-dir', gd, 'show', '%s:%s' % (c['base'], old)], capture_output=True)
            if r.returncode: base_cache[old] = None
            else:
                try: base_cache[old] = {d.qual for d in tsdefs.parse_file(lang_of_path(old) or lang, old, r.stdout)['defs']}
                except Exception: base_cache[old] = set()
        q = base_cache[old]
        return q is not None and (ni['qual'] == '<module>' or ni['qual'] in q)
    rta = _Rta(lang, wt, prod_docs, info_of, node_info, callers)
    # changed nodes per unit
    lines = {u['id']: len(u['added']) or u['removed'] for u in units}
    unit_top, reach = {}, collections.defaultdict(set)
    chains = {}
    for u in units:
        if not u['code'] or u['lang'] not in fam(lang): continue
        ch = []
        for a in u['adds'][:30]:
            ch.append('%s::%s' % (u['path'], a['qual']))
        for a in u['changes'][:30]: ch.append('%s::%s' % (u['path'], a['qual']))
        ch = [x for x in dict.fromkeys(ch) if x in node_info and node_info[x]['kind'] in CALLABLE_KINDS | {'const', 'field', 'type', 'interface', 'enum'}][:12]
        tops = []
        for cn in ch:
            prev = {cn: None}; q = collections.deque([cn]); roots = []; cnt = 0
            while q and cnt < 3000:
                x = q.popleft(); cnt += 1
                up = sorted(callers.get(x, ()))[:80]
                if not up: roots.append(x)
                for pnode in up:
                    if pnode not in prev: prev[pnode] = x; q.append(pnode)
            cand = [x for x in prev if node_info.get(x, {}).get('public')] + [r for r in roots if r != cn or node_info[r]['public']]
            for r in dict.fromkeys(cand):
                chain = [r]
                while prev.get(chain[-1]) is not None: chain.append(prev[chain[-1]])
                ib = in_base(r)
                tops.append({'entry': r, 'in_base': ib, 'public': node_info[r]['public'], 'chain': chain, 'direct': r == cn})
                reach[r].add(u['id'])
        tops.sort(key=lambda t: (not t['in_base'], not t['public'], -len(t['chain'])))
        unit_top[u['id']] = tops[:5]
        for t in unit_top[u['id']]:
            ch = t['chain']
            t['hop_kinds'] = ['dispatch' if (ch[i + 1], ch[i]) in disppairs and (ch[i + 1], ch[i]) not in refpairs else
                              ('ref' if (ch[i + 1], ch[i]) in refpairs else 'resolved') for i in range(len(ch) - 1)]
            t['dispatch_instantiated'] = [None if k != 'dispatch' else rta.instantiated(ch[0], ch[i + 1]) for i, k in enumerate(t['hop_kinds'])]
    ents = []
    for r, us in reach.items():
        ents.append({'entry': r, 'qual': node_info[r]['qual'], 'path': node_info[r]['path'], 'kind': node_info[r]['kind'], 'in_base': in_base(r), 'public': node_info[r]['public'],
                     'units_reached': sorted(us), 'lines_reached': sum(lines[i] for i in us)})
    ents.sort(key=lambda e: (not e['in_base'], not e['public'], -len(e['units_reached']), -e['lines_reached']))
    return {'entries': ents, 'unit_top': unit_top, 'stats': {'nodes': len(node_info), 'ref_edges': nref, 'dispatch_edges': ndisp, 'api_files': len(api)}}


def go_vta(wt, node_info, callers, infos, info_of, c):
    """add dispatch edges from `callgraph -algo=vta` (call site -> callee) that SCIP references do not give"""
    mod = None
    try: mod = re.search(r'^module\s+(\S+)', open(wt + '/go.mod').read(), re.M).group(1)
    except Exception: return 0
    rc, tail, sec = 0, '', 0
    try:
        r = subprocess.run(['callgraph', '-algo=vta', '-format={{.Callee.String}}\t{{.Filename}}:{{.Line}}\t{{.Caller.String}}', './...'], cwd=wt, env=indexers.ENV,
                           capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired: return 0
    if r.returncode and not r.stdout: return 0
    byqual = collections.defaultdict(list)
    for n, ni in node_info.items(): byqual[(os.path.dirname(ni['path']), ni['qual'])].append(n)
    added = 0
    def key_cg(s):
        s = re.sub(r'\[.*?\]', '', s)
        if s.startswith('('):
            inner, name = s[1:].split(').', 1); inner = inner.lstrip('*'); pkg, typ = inner.rsplit('.', 1); return pkg, typ + '.' + name
        pkg, name = s.rsplit('.', 1); return pkg, name
    for ln in r.stdout.splitlines():
        p = ln.split('\t')
        if len(p) < 3: continue
        try:
            pkg, qual = key_cg(p[0])
            f, l = p[1].rsplit(':', 1); f = os.path.relpath(f, wt) if f.startswith('/') else f
            l = int(l) - 1
        except Exception: continue
        if not pkg.startswith(mod): continue
        d = pkg[len(mod):].lstrip('/')
        tgt = byqual.get((d, qual))
        if not tgt or excluded(f): continue
        info = info_of(f)
        if not info: continue
        inn = tsdefs.innermost([x for x in info['defs'] if x.kind in ('function', 'method')], l)
        src = '%s::%s' % (f, inn.qual) if inn else None
        if src and src in node_info and src != tgt[0] and src not in callers[tgt[0]]:
            callers[tgt[0]].add(src); added += 1
    return added


def write_md(res, out):
    texts = res.pop('_texts')
    json.dump(res, open(out + '/STATIC.json', 'w'), indent=1)
    units = res['units']; ub = {u['id']: u for u in units}
    strong = [e for e in res['edges'] if e['strong'] and ub[e['from']]['code'] and ub[e['to']]['code']]
    adj = collections.defaultdict(set)
    for e in strong: adj[e['from']].add(e['to']); adj[e['to']].add(e['from'])
    seen, groups = set(), []
    for u in units:
        if not u['code'] or u['id'] in seen: continue
        st, comp = [u['id']], set()
        while st:
            x = st.pop()
            if x in comp: continue
            comp.add(x); st.extend(adj[x] - comp)
        seen |= comp; groups.append(sorted(comp))
    reach_base = set()
    for e in res['entries']:
        if e['in_base']: reach_base |= set(e['units_reached'])
    L = []
    m = res['metrics']
    L.append('# Static catalog: %s #%d  (%s)\n\n%s\n\nPR version %s, base %s. Production diff only (tests, docs, generated, vendored excluded).\n' % (
        res['repo'], res['number'], res['lang'], res['title'], res['merge'][:10], res['base'][:10]))
    L.append('Each unit is one original hunk (a new or deleted file is one unit; a long new file or long pure addition is cut at declarations: `filepart`/`hunkpart`). '
             '`A -> B` means B\'s added lines use a symbol that A\'s added lines define (or whose signature A changes). `precise` edges come from the SCIP index of the PR version; '
             '`heuristic` edges match identifier text for symbols the index lacks. Each edge lists the kinds of its references: `call` (calls, instantiates or passes a function, method or class the other unit adds), `value` (reads a constant, variable, or a class/enum as an object), `type` (type annotation or type use), `field` (a field or option key). Only `call` and `value` are runtime edges; an edge made only of `type`/`field` references does not prove that the later code consumes what the earlier code does. Treat the map as a starting point and confirm it in the code.\n')
    L.append('## Summary\n\n- units: %d (%d code), added lines %d\n- dependency edges: %d strong (%d precise, %d heuristic-only), %d weak/import-only\n- longest dependency path: %d units, join: %s\n- weak components: %d, isolated code units: %d\n- in-base entries: %d (public: %d); best public in-base entry reaches %d units / %d lines\n- changed lines reachable from an in-base entry: %d\n' % (
        m['units'], m['code_units'], m['added_lines'], m['edges_strong'], m['edges_precise'], m['edges_heuristic_only'], m['edges_import_only'],
        m['longest_path'], m['has_join'], m['components'], m['isolated'], m['entries_in_base'], m['entries_in_base_public'], m['best_entry_units'], m['best_entry_lines'], m['lines_reachable_from_base_entry']))
    if m['longest_chain']: L.append('Longest chain: %s\n' % ' -> '.join(m['longest_chain']))
    L.append('## Dependency groups (weak components of strong edges, largest first)\n')
    gl = []
    for g in groups:
        lines = sum(len(ub[i]['added']) for i in g)
        gl.append((lines, g))
    for k, (lines, g) in enumerate(sorted(gl, key=lambda x: -x[0])[:10]):
        if len(g) < 2 and k > 3: continue
        br = sum(len(ub[i]['added']) for i in g if i in reach_base)
        L.append('- G%d: %d lines, %d units, base-reachable share %.2f, files %d, units %s' % (k + 1, lines, len(g), br / max(1, lines), len({ub[i]['path'] for i in g}), ' '.join(g)))
        for e in strong:
            if e['from'] in g: L.append('    - %s -> %s  (%s; kinds %s; via %s)' % (e['from'], e['to'], e['precision'], '+'.join(sorted(k for k in e['ref_kinds'] if k != 'import')) or 'import', ', '.join('%s:%s' % (v, e['via_kinds'].get(v, '?')) for v in e['via'][:3])))
    L.append('\n## Entry candidates (callers above the changed code; ranked in base, public, units reached)\n')
    for e in res['entries'][:15]:
        L.append('- %s  (%s, %s, %d lines; units %s)' % (e['entry'], 'in base' if e['in_base'] else 'new', 'public' if e['public'] else 'internal', e['lines_reached'], ' '.join(e['units_reached'][:14])))
    L.append('')
    for u in units:
        tc = u.get('top_callers') or []
        top = ''
        if tc: top = '\ncalled from above by: %s\n' % ' <- '.join(reversed([x.split('::', 1)[-1] for x in tc[0]['chain']]))
        adds = ', '.join('%s %s' % (a['kind'], a['qual']) for a in u['adds'][:12]); chg = ', '.join('%s%s' % (a['qual'], '(sig)' if a['sig'] else '') for a in u['changes'][:8])
        L.append('## %s  %s  (%s, %d added / %d removed lines)\n%sadds: %s\nchanges: %s\n%s\n```diff\n%s\n```\n' % (
            u['id'], u['path'], u['kind'], len(u['added']), u['removed'], '', adds or '-', chg or '-', top, texts[u['id']][:6000].rstrip()))
    open(out + '/UNITS.md', 'w').write('\n'.join(L))


if __name__ == '__main__':
    main()
