"""Removal experiments for compile-coupled languages: HOLLOWED variants of a sub-task.

v3 removes a sub-task's hunks and runs the tests (steps_needed, prereqs_proven, no_backward_deps, e2e_covers_all).  TypeScript, JavaScript
and Python do exactly that (check.py `rm` variants).  In Go and Rust a removed declaration stops the whole build, so there the hollowed
variant below is the implementation of "remove the sub-task's hunks":

A hollowed variant of step i keeps every declaration step i adds or changes (signatures, types, struct/interface/class shapes, constants,
imports, exports) and replaces the BODIES of the functions it adds by a stub that compiles.  For a function step i only changes, the body
of the variant without step i is restored (all other steps keep their lines in it); when that body does not exist the function is stubbed.
The project must build; the tests must then fail at run time.  A step without any function to hollow adds no runtime behaviour.
"""
import re
import gates as GT
import pgcommon as C


def owner_step(chain, owners):
    """{path: {row: unit}} -> {path: {row: step id}}"""
    u2s = {u: s['id'] for s in chain['steps'] for u in s['units']}
    return {p: {r: u2s.get(u) for r, u in rows.items()} for p, rows in owners.items()}


def _t(n, src):
    return src[n.start_byte:n.end_byte].decode('utf8', 'replace')


def hollow_forms(lang, f):
    """[primary, alt-or-None] replacement texts for the body node of function f"""
    if lang == 'go':
        rn = f['ret_node']
        if rn is None: return ['{}', None]
        if rn.type == 'parameter_list':
            ents, named = [], False
            for c in rn.named_children:
                ty = _t(c.child_by_field_name('type'), f['src'])
                names = c.children_by_field_name('name')
                if names: named = True
                ents += [ty] * max(1, len(names))
            return ['{ return }' if named else '{ return ' + ', '.join('*new(%s)' % t for t in ents) + ' }', None]
        return ['{ return *new(%s) }' % _t(rn, f['src']).strip(), None]
    if lang == 'rs':
        return ['{ unimplemented!() }', None]
    if lang == 'py':
        return ['raise NotImplementedError', None]
    alt = "{ return undefined as any; }" if (lang == 'ts' and not f['ret']) else None
    return ["{ throw new Error('hollow'); }", alt]


def _derived_ctor(f):
    n = f['node']
    while n is not None and n.type not in ('class_declaration', 'class', 'abstract_class_declaration'):
        n = n.parent
    return n is not None and any(c.type == 'class_heritage' for c in n.children)


def build(task, step_id, gold_files, ostep, rm_files, base_cache):
    """-> None when step has nothing to hollow, else dict(files, alt_files|None, names, new, changed)"""
    lang = task.lang
    files_out, alt_out, names, n_new, n_chg = {}, {}, [], 0, 0
    for p, txt in gold_files.items():
        if txt is None or p not in ostep or not p.endswith(C.code_ext(lang)): continue
        rows = {r for r, s in ostep[p].items() if s == step_id}
        if not rows or re.search(r'(^|/)(tests?|benchmark|__tests__)/|_test\.go$|\.(test|spec)\.', p): continue
        old = task.gold_files[p]['old_path']
        if old not in base_cache:
            bt = task.base_read(old)
            base_cache[old] = {f['qual'] for f in GT.functions(lang, old, bt)} if bt else set()
        rm_txt = rm_files.get(p)
        rm_f = {}
        if rm_txt:
            for f in GT.functions(lang, p, rm_txt): rm_f.setdefault(f['qual'], f)
        src = txt.encode('utf8', 'replace')
        reps, alts, any_alt = [], [], False
        for f in GT.functions(lang, p, txt):
            if not f['body']: continue
            if lang in ('ts', 'js') and f['is_ctor'] and _derived_ctor(f): continue
            if not any(f['r0'] <= r <= f['r1'] for r in rows): continue
            b0, b1, _ = f['body']
            is_new = f['qual'] not in base_cache[old] and (ostep[p].get(f['nrow']) == step_id or ostep[p].get(f['r0']) == step_id)
            if not is_new and f['qual'] in rm_f and rm_f[f['qual']]['body']:
                g0, g1, _ = rm_f[f['qual']]['body']
                body = rm_f[f['qual']]['src'][g0:g1].decode('utf8', 'replace')
                if body == src[b0:b1].decode('utf8', 'replace'): continue
                prim, alt = hollow_forms(lang, f)       # second try (declarations of the step may not fit the restored base body): stub it as well
                reps.append((b0, b1, body)); alts.append((b0, b1, alt or prim)); n_chg += 1; any_alt = True
            else:
                prim, alt = hollow_forms(lang, f)
                reps.append((b0, b1, prim)); alts.append((b0, b1, alt or prim)); any_alt |= alt is not None
                if is_new: n_new += 1
                else: n_chg += 1
            names.append('%s:%s' % (p.split('/')[-1], f['qual']))
        if not reps: continue
        for out, lst in ((files_out, reps), (alt_out, alts)):
            b = src
            for b0, b1, r in sorted(lst, reverse=True): b = b[:b0] + r.encode('utf8') + b[b1:]
            out[p] = b.decode('utf8', 'replace')
        if any_alt: files_out.setdefault('\0alt', True)
    if not files_out: return None
    has_alt = bool(files_out.pop('\0alt', False)); alt_out.pop('\0alt', None)
    full = dict(gold_files); full.update(files_out)
    altf = None
    if has_alt:
        altf = dict(gold_files); altf.update(alt_out)
    return dict(files=full, alt_files=altf, names=names, new=n_new, changed=n_chg)


# ---------------------------------------------------------------------------------------------------- compiler-guided repair
TEST_PATH_RE = re.compile(r'(^|/)(tests?|benchmark|__tests__)/|_test\.go$|\.(test|spec)\.')


def _match_paths(dfile, paths):
    d = re.sub(r'^(\./)+', '', (dfile or '').replace('\\', '/'))
    if not d: return []
    exact = [p for p in paths if p == d]
    if exact: return exact
    return [p for p in paths if p.endswith('/' + d) or d.endswith('/' + p)]


def expand(task, variant, diags, gold_files, ostep=None):
    """Follow the compiler errors of a hollow variant that does not build (LESSONS row 18): every error location inside a production function
    body that is not stubbed yet marks that function for a stub (`unimplemented!()`, zero value, `throw`, `raise`).
    -> (new variant files | None, [file:qual of the added stubs], [step ids owning rows of the added stubs])"""
    lang = task.lang
    new = dict(variant); names, owners = [], set()
    bylines = {}
    for d in diags or []:
        for p in _match_paths(d.get('file'), [p for p in gold_files if p in variant and variant[p] is not None and p.endswith(C.code_ext(lang)) and not TEST_PATH_RE.search(p)]):
            if d.get('line'): bylines.setdefault(p, set()).add(int(d['line']))
    for p, lines in bylines.items():
        txt = variant[p]; src = txt.encode('utf8', 'replace'); reps = []
        for f in GT.functions(lang, p, txt):
            if not f['body']: continue
            if lang in ('ts', 'js') and f['is_ctor'] and _derived_ctor(f): continue
            if not any(f['r0'] <= l <= f['r1'] for l in lines): continue
            b0, b1, _ = f['body']
            prim, alt = hollow_forms(lang, f)
            if src[b0:b1].decode('utf8', 'replace') in (prim, alt): continue          # already a stub: the error is in the stub itself
            reps.append((b0, b1, prim)); names.append('%s:%s' % (p.split('/')[-1], f['qual']))
            if ostep and gold_files.get(p):
                for g in GT.functions(lang, p, gold_files[p]):          # rows of the gold function with this name decide which steps the stub touches
                    if g['qual'] == f['qual']: owners |= {ostep.get(p, {}).get(r) for r in range(g['r0'], g['r1'] + 1)} - {None}
        if reps:
            b = src
            for b0, b1, r in sorted(reps, reverse=True): b = b[:b0] + r.encode('utf8') + b[b1:]
            new[p] = b.decode('utf8', 'replace')
    return (new if names else None), names, sorted(owners)


COUPLED_LANGS = ('rs',)      # exhaustive match / struct literals: a subset of a PR rarely compiles as is (LESSONS row 37)


def repair_coupled(task, files, build, gold_files, ostep=None, maxtry=4):
    """Prefix and removal variants of compile-coupled languages: code a missing sub-task would have adapted (match arms over a changed enum,
    struct literals) is replaced by stubs, following the compiler errors like the hollow repair.  build(files) -> result with 'built' and
    'diagnostics_all' (or 'diagnostics').  -> (result, files, [file:qual stubs], [step ids owning stubbed rows])"""
    r = build(files)
    names, own, tries = [], set(), 0
    while task.lang in COUPLED_LANGS and not r['built'] and tries < maxtry:
        new, nm, ow = expand(task, files, r.get('diagnostics_all') or r.get('diagnostics'), gold_files, ostep)
        if not new: break
        tries += 1; files = new; names += nm; own |= set(ow)
        r = build(files)
    return r, files, names, sorted(own)
