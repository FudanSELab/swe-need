#!/usr/bin/env python3
"""materialize.py <workdir> [--jobs N] [--no-build]

Reads repo/CHAIN.json, resets the production files of the PR to the base, applies exactly the selected units (the reference
solution) and gates the chain as v3 materialize.py does (language-neutral equivalents in brackets):
  every unit listed exactly once; step units carry text hunks [replaces v3's unit-route gate]; every step has units; depends_on
  points to known steps; every remainder entry gives its reason; the selected hunks apply; gold >= 150 changed lines and >= 150
  effective lines (v3 token-density measure); declared depends_on graph has the flow shape (>= 4 connected sub-tasks, longest path >= 4
  or >= 3 with a join); the def-use graph (edges i->k where k's added code uses a name i's added code defines: functions, classes,
  methods, fields, variables; constants and type-only declarations do not count) has the same shape (edges without such use only drop
  out of the shape); no unit uses a name only a non-prerequisite step or the remainder defines [replaces v3's unresolved.cjs prefix
  check]; the reference builds [replaces v3's per-file loadability]; each sub-task with only its prerequisites applied builds (run, as
  in v3, only when every other gate passes; Rust stubs compile-coupled code first; Go goimports cleanup).
Prints FAILURES with fix hints; exit 1 on any failure."""
import argparse, json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C
import hollow as HL
import gates as GT

MIN_LINES = 150
STEP_MIN = 20       # 2026-11-10 (user): a sub-task adds >= 20 effective lines and makes a decision of its own (polyglot deviation from v3)
# decision points: branches, loop conditions, case arms, conditional expressions, exception handlers
DECISION_T = {'if_statement', 'if_expression', 'if_let_expression', 'elif_clause', 'else_if_clause', 'for_statement', 'for_in_statement', 'for_expression',
              'enhanced_for_statement', 'while_statement', 'while_expression', 'while_let_expression', 'do_statement', 'loop_expression', 'switch_statement',
              'switch_case', 'expression_switch_statement', 'type_switch_statement', 'expression_case', 'type_case', 'communication_case', 'select_statement',
              'match_statement', 'match_expression', 'match_arm', 'case_clause', 'ternary_expression', 'conditional_expression', 'catch_clause',
              'except_clause', 'try_expression', 'list_comprehension', 'generator_expression', 'dictionary_comprehension', 'set_comprehension'}
STRUCT_T = {'class_declaration', 'abstract_class_declaration', 'class', 'class_definition', 'struct_item', 'impl_item', 'type_spec', 'enum_item'}
# v3 materialize COMMON: names too generic to make a dependency
COMMON = {'constructor', 'return', 'this', 'value', 'name', 'type', 'string', 'number', 'boolean', 'length', 'data', 'result', 'error', 'self', 'init', 'new'}
_LIT_VALUE = {'number', 'string', 'template_string', 'true', 'false', 'null', 'array', 'integer', 'float', 'interpreted_string_literal',
              'raw_string_literal', 'int_literal', 'float_literal', 'string_literal', 'integer_literal', 'float_literal', 'boolean_literal',
              'unary_expression', 'list', 'tuple', 'none', 'char_literal', 'rune_literal', 'array_expression', 'concatenated_string'}


def _lit(n):
    """a literal-valued initializer (v3: `= '...'`, `= 12`, `= [..]`, `= -1`, `= true`)"""
    if n is None: return False
    if n.type == 'unary_expression': return all(_lit(c) for c in n.named_children)
    if n.type in ('expression_list',): return all(_lit(c) for c in n.named_children)
    return n.type in _LIT_VALUE


def step_defs(task, gold_files, ostep, sid):
    """v3 materialize defs(): names the added code of step sid DEFINES -- functions, classes, methods, fields and variables; interfaces
    and type aliases describe shapes only and constants (UPPER_CASE or literal-valued) do not make a dependency"""
    out = set()
    for p, txt in gold_files.items():
        lang = C.SHORT.get(C.lang_of_path(p))
        if txt is None or p not in ostep or lang is None: continue
        rows = {r for r, s in ostep[p].items() if s == sid}
        if not rows: continue
        try: src, tree = GT._parse(lang, p, txt)
        except Exception: continue
        for f in GT.functions(lang, p, txt):
            if f['nrow'] in rows: out.add(f['name'])
        for n, anc in GT._walk(tree.root_node):
            row = n.start_point[0] + 1
            if row not in rows: continue
            t = n.type
            name, val = None, None
            if lang in ('ts', 'js'):
                if t in ('class_declaration', 'abstract_class_declaration', 'class'): name = n.child_by_field_name('name')
                elif t == 'variable_declarator':
                    name, val = n.child_by_field_name('name'), n.child_by_field_name('value')
                    if name is not None and name.type != 'identifier': name = None
                elif t in ('public_field_definition', 'field_definition'):
                    name, val = n.child_by_field_name('name') or n.child_by_field_name('property'), n.child_by_field_name('value')
            elif lang == 'py':
                if t == 'class_definition': name = n.child_by_field_name('name')
                elif t == 'assignment':
                    l, val = n.child_by_field_name('left'), n.child_by_field_name('right')
                    if l is not None and l.type == 'identifier': name = l
                    elif l is not None and l.type == 'attribute' and GT._t(l.child_by_field_name('object'), src) in ('self', 'cls'): name = l.child_by_field_name('attribute')
            elif lang == 'go':
                if t == 'type_spec':
                    ty = n.child_by_field_name('type')
                    if ty is not None and ty.type == 'struct_type': name = n.child_by_field_name('name')
                elif t == 'field_declaration':
                    for c in n.children_by_field_name('name'): out.add(GT._t(c, src))
                elif t == 'var_spec':
                    val = n.child_by_field_name('value')
                    if not _lit(val):
                        for c in n.children_by_field_name('name'): out.add(GT._t(c, src))
                elif t == 'short_var_declaration':
                    l = n.child_by_field_name('left')
                    for c in (l.named_children if l is not None else []):
                        if c.type == 'identifier': out.add(GT._t(c, src))
            elif lang == 'rs':
                if t in ('struct_item', 'union_item'): name = n.child_by_field_name('name')
                elif t == 'field_declaration': name = n.child_by_field_name('name')
                elif t == 'let_declaration':
                    pat, val = n.child_by_field_name('pattern'), n.child_by_field_name('value')
                    if pat is not None and pat.type == 'identifier': name = pat
            if name is not None and not _lit(val):
                out.add(GT._t(name, src))
    return {n for n in out if len(n) >= 3 and not re.fullmatch(r'[A-Z0-9_]+', n)}


def step_words(task, gold_files, ostep, sid):
    """identifier words (>= 3 characters) on the added rows of step sid"""
    out = set()
    for p, txt in gold_files.items():
        if txt is None or p not in ostep: continue
        lines = txt.split('\n')
        for r, s in ostep[p].items():
            if s == sid and 0 < r <= len(lines): out |= set(re.findall(r'[A-Za-z_$][\w$]{2,}', lines[r - 1]))
    return out


def step_substance(task, chain, files, ostep):
    """per sub-task: effective lines of its own hunks on the base, decision points and new stateful structures on its added rows;
    and the parts of the sub-task (its units grouped by def-use edges inside it) that would each make a sub-task on their own"""
    lang = task.lang
    out = {}
    trees = {}
    for p, txt in files.items():
        file_lang = C.SHORT.get(C.lang_of_path(p))
        if txt is None or p not in ostep or file_lang is None: continue
        try: trees[p] = GT._parse(file_lang, p, txt)
        except Exception: continue
    def measure(units, sid):
        try:
            f1 = C.apply_units(task, units)[0]
        except C.ApplyError:
            return None
        pairs = []
        for p in sorted({task.units[u]['path'] for u in units}):
            gf = task.gold_files.get(p, {})
            old = gf.get('old_path', p)
            pairs.append((task.base_read(old) if gf.get('status') != 'A' else None, f1.get(p)))
        eff = C.effective_lines(lang, pairs)
        dec = struct = 0
        for p, (src, tree) in trees.items():
            rows = {r for r, s in ostep[p].items() if s == sid}
            if not rows: continue
            for n, anc in GT._walk(tree.root_node):
                if n.start_point[0] + 1 not in rows: continue
                if n.type in DECISION_T: dec += 1
                elif n.type in STRUCT_T: struct += 1
        return {'effective': eff, 'decisions': dec, 'structures': struct}
    owners = {}
    C.apply_units(task, {u for s in chain['steps'] for u in s['units']}, owners)
    edges = [(a, b) for a, b, e in C.unit_edges(task)]
    for s in chain['steps']:
        m = measure(s['units'], sid=s['id']) or {'effective': 0, 'decisions': 0, 'structures': 0}
        # parts: connected components of the sub-task's units under def-use edges inside it
        us = list(s['units']); par = {u: u for u in us}
        def find(x):
            while par[x] != x: par[x] = par[par[x]]; x = par[x]
            return x
        for a, b in edges:
            if a in par and b in par: par[find(a)] = find(b)
        comps = {}
        for u in us: comps.setdefault(find(u), []).append(u)
        parts = []
        if len(comps) > 1:
            for cu in comps.values():
                cs = set(cu)
                # effective lines and decisions of the part (rows owned by its units)
                f1 = None
                try: f1 = C.apply_units(task, cu)[0]
                except C.ApplyError: pass
                if f1 is None: continue
                pairs = []
                for p in sorted({task.units[u]['path'] for u in cu}):
                    gf = task.gold_files.get(p, {})
                    pairs.append((task.base_read(gf.get('old_path', p)) if gf.get('status') != 'A' else None, f1.get(p)))
                eff = C.effective_lines(lang, pairs); dec = 0
                for p, (src, tree) in trees.items():
                    rows = {r for r, u in owners.get(p, {}).items() if u in cs}
                    if not rows: continue
                    for n, anc in GT._walk(tree.root_node):
                        if n.start_point[0] + 1 in rows and n.type in DECISION_T: dec += 1
                parts.append({'units': sorted(cu), 'effective': eff, 'decisions': dec})
        m['parts'] = parts
        out[s['id']] = m
    return out


def gates(task, chain, F, rep):
    """static (no build) gates -> fills F (failure name -> hint); False when the chain cannot be read at all"""
    steps = chain.get('steps') or []
    ids = [s.get('id') for s in steps if isinstance(s, dict)]
    if not steps or not all(isinstance(s, dict) and s.get('id') and isinstance(s.get('units', []), list) for s in steps) or len(set(ids)) != len(ids) \
            or not all(re.fullmatch(r'S\d+', str(i)) for i in ids):
        F['chain_schema'] = 'steps must be a list of {"id": "S1", "units": [...], "depends_on": [...], ...} with unique ids S1, S2, ... (the requirement ids [Sk.Rn] name them)'
        return False
    seen = {}
    for s in steps:
        for u in s.get('units') or []: seen.setdefault(u, []).append(s['id'])
    for r in chain.get('remainder') or []:
        for u in r.get('units') or []: seen.setdefault(u, []).append('remainder')
        if not r.get('reason'): F.setdefault('remainder_reason', 'remainder entries without reason: '); F['remainder_reason'] += '%s; ' % (r.get('units') or [])[:6]
    allu = set(task.units)
    miss = sorted(allu - set(seen)); dup = sorted(u for u, v in seen.items() if len(v) > 1); unk = sorted(set(seen) - allu)
    if miss or dup or unk:
        F['units_once'] = 'every unit exactly once in a step or in the remainder (with a reason). missing: %s; listed twice: %s; unknown: %s' % (miss[:10], dup[:10], unk[:10])
    empty = [s['id'] for s in steps if not s.get('units')]
    if empty: F['step_units'] = 'steps without units: %s' % empty
    binu = [u for s in steps for u in s.get('units') or [] if u in task.units and (task.units[u]['kind'] == 'binary' or task.units[u]['path'] not in task.gold_files)]
    if binu: F['no_binary_selected'] = 'units %s have no text hunks in gold.patch (binary or excluded); put them in the remainder' % binu[:6]
    for s in steps:
        bad = [d for d in s.get('depends_on') or [] if d not in ids]
        if bad: F['chain_schema'] = 'step %s depends on unknown steps %s' % (s['id'], bad); return False
    for s in steps: s['units'] = [u for u in s.get('units') or [] if u in task.units]
    edges = {(d, s['id']) for s in steps for d in s.get('depends_on') or []}
    ok_decl, decl_shape, ddepth = C.flow_shape(ids, edges)
    rep['declared_depth'] = ddepth; rep['declared_shape'] = decl_shape
    if not ok_decl:
        F['flow_shape'] = 'declared depends_on graph is %s; %s' % (decl_shape, C.FLOW_REQUIREMENT)
    # unresolved names (replaces v3's unresolved.cjs prefix check): a unit using a name only a non-prerequisite step or the remainder defines
    step_of = {u: s['id'] for s in steps for u in s['units']}
    anc = C.closure(steps)
    undeclared, remuse = [], []
    for a, b, e in C.unit_edges(task):
        sa, sb = step_of.get(a), step_of.get(b)
        if sb is None: continue
        if sa is None:
            remuse.append('%s->%s (%s)' % (a, b, ','.join((e.get('via') or [])[:3])))
        elif sa != sb and sa not in anc[sb]:
            undeclared.append('%s(%s)->%s(%s) via %s' % (a, sa, b, sb, ','.join((e.get('via') or [])[:3])))
    rep['undeclared_uses'] = undeclared[:20]
    if undeclared:
        F['no_undeclared_uses'] = ('code of one sub-task uses names that another sub-task, not among its prerequisites, defines: %s. Add the prerequisite to depends_on '
                                   'or move the unit into the sub-task that needs it' % undeclared[:8])
    if remuse:
        F['remainder_used'] = 'selected units use names defined only by remainder units: %s. Move the defining unit into a step' % remuse[:8]
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('workdir'); ap.add_argument('--jobs', type=int, default=4); ap.add_argument('--no-build', action='store_true')
    a = ap.parse_args()
    t0 = time.time()
    task = C.Task(a.workdir)
    chain = task.chain()
    F, rep = {}, {'task': os.path.basename(task.W), 'lang': task.lang}
    if chain is None:
        print('FAILURES\n- chain_schema: repo/CHAIN.json missing'); return 1
    ok = gates(task, chain, F, rep)
    if ok:
        steps = chain['steps']
        sids = [s['id'] for s in steps]
        sel = {u for s in steps for u in s['units']}
        try:
            files, added = C.apply_units(task, sel)
        except C.ApplyError as ex:
            files, ok = None, False
            F['applies'] = 'selected hunks do not apply to the base: %s' % ex
    if ok:
        # reset + apply: write production files
        for p, txt in files.items():
            fp = os.path.join(task.repo, p)
            if txt is None:
                if os.path.lexists(fp): os.unlink(fp)
            else:
                os.makedirs(os.path.dirname(fp), exist_ok=True); open(fp, 'w').write(txt)
        # size (v3): raw changed lines of the selected units, then effective lines on tokens
        raw = sum(task.units[u].get('changed', 0) for u in sel)
        sel_paths = sorted({task.units[u]['path'] for u in sel})
        pairs = []
        for p in sel_paths:
            old = task.gold_files.get(p, {}).get('old_path', p) if p in task.gold_files else p
            pairs.append((task.base_read(old) if task.gold_files.get(p, {}).get('status') != 'A' else None, files.get(p)))
        eff = C.effective_lines(task.lang, pairs)
        rep['gold_lines'] = raw; rep['effective_lines'] = eff; rep['gold_files'] = len(sel_paths)
        # 11-26 (user): corrections of the PR's added lines (bin/reffix.py) keep a needed behaviour the PR gets wrong in scope; each names
        # its reason, and together they stay small next to the PR's change so the reference remains the PR's work
        fx = json.load(open(os.path.join(task.repo, C.REF_FIX))).get('fixes') if os.path.exists(os.path.join(task.repo, C.REF_FIX)) else []
        if fx:
            fl = sum(max(1, len(x.get('lines') or [])) for x in fx); cap = max(15, eff // 5)
            rep['reference_fix'] = {'entries': len(fx), 'lines': fl}
            nowhy = ['%s:%s' % (x['path'], x['line']) for x in fx if len(str(x.get('why') or '').split()) < 6]
            if nowhy:
                F['reference_fix_why'] = 'each entry of repo/%s needs a `why` naming the requirement it serves and the PR defect it corrects: %s' % (C.REF_FIX, nowhy[:6])
            if fl > cap:
                F['reference_fix_size'] = ('the corrections change %d lines, more than %d (a fifth of the %d effective reference lines): the reference stays the PR\'s '
                                           'change; keep each correction to its defect, or leave a behaviour the PR does not build out of the task' % (fl, cap, eff))
        if raw < MIN_LINES:
            F['gold_size'] = 'gold has %d changed lines, needs >= %d. Select more units (or REJECT thin)' % (raw, MIN_LINES)
        elif eff < MIN_LINES:
            F['gold_size'] = 'gold has %d changed lines but only %d effective ones (re-wrapping and re-indenting change no tokens), needs >= %d' % (raw, eff, MIN_LINES)
        # def-use shape (v3): a declared edge i -> k holds when k's added code uses a name i's added code defines; only such edges count
        owners = {}
        C.apply_units(task, sel, owners)
        ostep = HL.owner_step(chain, owners)
        defs = {s: step_defs(task, files, ostep, s) - COMMON for s in sids}
        wds = {s: step_words(task, files, ostep, s) for s in sids}
        du_edges, weak = set(), []
        for s in steps:
            for d in s.get('depends_on') or []:
                if defs[d] & wds[s['id']]: du_edges.add((d, s['id']))
                else: weak.append('%s->%s' % (d, s['id']))
        # sub-task substance (2026-11-10): a sub-task is one capability -- >= STEP_MIN effective lines of its own and a decision or a new
        # stateful structure; and it holds no two such capabilities that share no def-use edge (those are two sub-tasks)
        sub = step_substance(task, chain, files, ostep)
        rep['step_substance'] = sub
        thin = ['%s (%d effective lines, %d decisions)' % (k, v['effective'], v['decisions']) for k, v in sub.items()
                if v['effective'] < STEP_MIN or (v['decisions'] == 0 and v['structures'] == 0)]
        if thin:
            F['step_substance'] = ('each sub-task is one capability a developer writes and gets right as a piece: >= %d effective changed lines of its own and at least one '
                                   'decision (branch, loop, case, conditional, handler) or a new stateful structure. Too thin: %s. Merge such a piece (a table, wiring, a '
                                   'type, a small adapter) into the sub-task it serves, or REJECT when fewer than the required substantial sub-tasks remain' % (STEP_MIN, '; '.join(thin)))
        lump = []
        for k, v in sub.items():
            big = [p for p in v['parts'] if p['effective'] >= STEP_MIN and p['decisions'] > 0]
            if len(big) >= 2: lump.append('%s: %s' % (k, ' | '.join('%s (%d lines)' % (','.join(p['units'][:5]), p['effective']) for p in big)))
        if lump:
            F['step_one_capability'] = ('a sub-task holds two or more capabilities that share no def-use edge; make each its own sub-task (parallel sub-tasks may join '
                                        'later): %s' % '; '.join(lump))
        ok_du, du_shape, du_depth = C.flow_shape(sids, du_edges)
        rep.update(def_use_depth=du_depth, def_use_shape=du_shape, edges_without_use=weak)
        if not ok_du:
            F['def_use_shape'] = ('the def-use graph (edges where the later sub-task uses a name the earlier one defines) is %s; %s; edges without such use: %s -- '
                                  'regroup hunks so each step builds on what it needs, or REJECT if the feature has no such flow' % (du_shape, C.FLOW_REQUIREMENT, weak))
        # 12-05 (user: the pipeline is an idea; P0 is hard valid tasks): sub-task shape only warns, as in check.py SOFT_GATES
        if os.environ.get('PG_SOFT_GATES', '1') != '0':
            for k in ('step_substance', 'step_one_capability', 'def_use_shape'):
                if k in F:
                    rep.setdefault('warnings', {})[k] = F.pop(k)
                    print('WARNING (not blocking) %s: %s' % (k, rep['warnings'][k][:300]))
        if not a.no_build and not F:
            trees = C.Trees(task)
            try:
                anc = C.closure(steps)
                base_d = task.env.get('baseline_diags') or []
                def check_files(f):
                    wt = trees.make(f, overlay=False, extra=C.pg_extra(task))
                    try: c = C.prod_check(task, wt, baseline=base_d, files=f)
                    finally: trees.drop(wt)
                    nd = c['new_diagnostics']
                    c['built'] = c['ok_vs_baseline']; c['diagnostics_all'] = [d for d in nd if not re.match(r'\s*warning\b', d.get('msg') or '')] or nd
                    return c
                fmt = lambda r: '; '.join('%s:%s %s' % (x.get('file'), x.get('line'), (x.get('msg') or '')[:110]) for x in r['new_diagnostics'][:3])
                g = check_files(files)
                rep['builds'] = {'gold': {'ok': g['ok_vs_baseline'], 'seconds': g['runtime_s']}}
                if not g['ok_vs_baseline']:
                    F['gold_builds'] = 'the reference does not build: %s. Select the units that define the names the kept code uses' % fmt(g)
                # separability (v3: only when everything else passed): each sub-task with only its prerequisites applied builds
                if not F:
                    def run(s):
                        v = C.apply_units(task, C.sel_for(chain, anc[s['id']] | {s['id']}))[0]
                        c, _, names, own = HL.repair_coupled(task, v, check_files, files, ostep)     # compile-coupled languages (LESSONS row 37)
                        if names: c['coupling_stubs'] = names
                        return s['id'], c
                    res = C.parallel(a.jobs, [(lambda s=s: run(s)) for s in steps])
                    for sid, r in res:
                        rep['builds'][sid] = {'ok': r['ok_vs_baseline'], 'seconds': r['runtime_s'], 'coupling_stubs': r.get('coupling_stubs', [])}
                    bad = [(sid, r) for sid, r in res if not r['ok_vs_baseline']]
                    if bad:
                        F['prefix_builds'] = ''.join('sub-task %s with only its prerequisites does not build (%s); ' % (sid, fmt(r)) for sid, r in bad) + \
                            'move the hunks it needs into that sub-task or a prerequisite, or add the missing depends_on'
            finally:
                trees.close()
    rep['failures'] = F; rep['passed'] = not F; rep['seconds'] = round(time.time() - t0, 1)
    json.dump(rep, open(os.path.join(task.W, 'materialize.json'), 'w'), indent=1)
    if F:
        print('FAILURES')
        for k, v in F.items(): print('- %s: %s' % (k, v))
    print('materialize: %s | steps=%d declared=%s def-use=%s gold_lines=%s effective=%s files=%s | %ss' % (
        'FAIL' if F else 'PASS', len((chain or {}).get('steps') or []), rep.get('declared_shape'), rep.get('def_use_shape'), rep.get('gold_lines'),
        rep.get('effective_lines'), rep.get('gold_files'), rep['seconds']))
    return 1 if F else 0


if __name__ == '__main__':
    sys.exit(main())
