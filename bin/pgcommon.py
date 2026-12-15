"""polyglot verification core: task workspace model, hunk-unit variants, env-layer runs, syntax helpers.

Runs on the server with the py312 venv (tree-sitter).  Layout: <ROOT>/{bin,env,static}.
Workspace (W): repo/ (git repo at the PR base, commit "base"; CHAIN.json, problem.md and tests live here), PR.md, UNITS.md,
STATIC.json, gold.patch, ENV.json.
"""
import os, sys, re, json, shutil, subprocess, tempfile, time, difflib, threading, collections
from concurrent.futures import ThreadPoolExecutor

BIN = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BIN)
for _d in ('static', 'env'):
    sys.path.insert(0, os.path.join(ROOT, _d))
import env as E            # noqa: E402  (env layer)
import profiles as P       # noqa: E402
import adapters as A       # noqa: E402
import units as U          # noqa: E402  (static layer: parse_diff)
import tsdefs              # noqa: E402
from common import excluded, is_test, lang_of_path, ref_targets, ref_match, is_support_lock  # noqa: E402

TMP = os.environ.get('PG_TMP', os.path.join(ROOT, 'tmp'))
GOIMPORTS = os.environ.get('PG_GOIMPORTS', os.path.join(ROOT, 'tools', 'bin', 'goimports'))
GOBIN_DIR = os.environ.get('PG_GOROOT_BIN', os.path.join(ROOT, 'tools', 'go', 'bin'))
SHORT = {'typescript': 'ts', 'javascript': 'js', 'python': 'py', 'go': 'go', 'rust': 'rs', 'ts': 'ts', 'js': 'js', 'py': 'py', 'rs': 'rs'}
LONG = {'ts': 'typescript', 'js': 'javascript', 'py': 'python', 'go': 'go', 'rs': 'rust'}
# requirement ids (v3 check.py ids_of): a test carries the ids at the start of its TITLE, in brackets (`[S1.R1] ...`, several allowed:
# `[S1.R1, E2E.R2] ...`); where a test name cannot hold brackets (Python and Rust test functions) the title starts with the id written
# with underscores (`test_S1_R1_...`, `s1_r1_...`).  Go subtest names keep the brackets.
ID_RE = re.compile(r'(?:S\d+|E2E|KEEP)\.R\d+')
COMMENT_TYPES = {'comment', 'line_comment', 'block_comment', 'doc_comment'}
LOG = lambda *a: print(*a, file=sys.stderr, flush=True)


def sh(cmd, cwd=None, env=None, check=False, inp=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, input=inp)
    if check and r.returncode:
        raise RuntimeError('%s failed (%d): %s' % (cmd[:3], r.returncode, r.stdout[-400:]))
    return r


def test_title(lang, tid):
    """the title part of a normalized test id"""
    if lang == 'go':
        m = re.search(r'\.(Test\w*)/(.*)$', tid)
        return m.group(2).split('/')[0] if m else ''
    if lang in ('py', 'rs'):
        return re.sub(r'#\d+$', '', tid.split('::')[-1])
    return re.sub(r'#\d+$', '', tid.split('::', 1)[-1])


def ids_of(lang, tid):
    """set of requirement ids ('S2.R1', 'E2E.R1', 'KEEP.R3') a test carries at the start of its title"""
    t = test_title(lang, tid)
    if lang in ('py', 'rs'):
        m = re.match(r'(?:test_)?((?:S\d+|E2E|KEEP))_R(\d+)(?![0-9])', t, re.I)
        return {'%s.R%s' % (m.group(1).upper(), m.group(2))} if m else set()
    if lang == 'go':
        m = re.match(r'\[([^\]]*)\]', t)
    else:      # jest/vitest fullName, node:test 'outer > title', mocha fullTitle: the title is the last segment, opening with its bracket
        m = re.search(r'(?:^|\s|>)\[([^\]]*)\]', t)
    return set(ID_RE.findall(m.group(1))) if m else set()


def unit_of_req(rid):
    return rid.split('.')[0] if rid else None


# ------------------------------------------------------------------------------------------------ task model
class ApplyError(Exception):
    pass


class Task:
    def __init__(self, W, fixes=True, task_env=None):
        self.W = os.path.abspath(W)
        self.repo = os.path.join(self.W, 'repo')
        self.static = json.load(open(os.path.join(self.W, 'STATIC.json')))
        self.env = json.load(open(os.path.join(self.W, 'ENV.json'))) if task_env is None else task_env
        self.units = collections.OrderedDict((u['id'], u) for u in self.static['units'])
        self.lang = SHORT[self.env['lang']]
        self.image = self.env['image']
        self.profile = E.profile_of_image(self.image)   # hand-written profile, else the image's auto profile
        self.workdir_rel = self.profile['workdir'][len('/src'):].strip('/')
        gold = open(os.path.join(self.W, 'gold.patch'), errors='replace').read()
        self.ref_fix = load_ref_fix(self.repo) if fixes else {}
        self.gold_files = {}
        for f in U.parse_diff(gold):
            for h in f['hunks']:
                h['ops'] = _fix_ops(_hunk_ops(h), self.ref_fix.get(f['path']))
            self.gold_files[f['path']] = f
        self.hunk_at = {(p, h['lo']): i for p, f in self.gold_files.items() for i, h in enumerate(f['hunks'])}
        self.by_path = collections.defaultdict(list)
        for u in self.units.values():
            self.by_path[u['path']].append(u)
        self._base_cache = {}
        # 12-01 (task2579w, oxvg233w): support files -- gold paths no unit covers (bin/prep.py puts lock files the compiler checks and non-code
        # files the production code embeds into gold.patch); apply_units carries them along, so they never sit in a step or the remainder
        self.support = {p for p, f in self.gold_files.items() if p not in self.by_path and excluded(p) and not lang_of_path(p) and not f.get('binary')}
        self._sup_units = None

    def support_units(self, p):
        """units whose added lines reference the support file p; None: every non-empty selection carries it (a lock file, or a reference
        on a line the PR leaves unchanged)"""
        if is_support_lock(p): return None
        if self._sup_units is None:
            self._sup_units, owners = {}, {}
            files = apply_units(self, set(self.units), owners, support=False)[0]
            for q, txt in files.items():
                if not txt or excluded(q) or not lang_of_path(q): continue
                for pat, line in ref_targets(q, txt):
                    for s in self.support:
                        if not ref_match(pat, s) or self._sup_units.get(s, set()) is None: continue
                        u = owners.get(q, {}).get(line)
                        if u is None: self._sup_units[s] = None
                        else: self._sup_units.setdefault(s, set()).add(u)
        return self._sup_units.get(p)

    # -- chain
    def chain(self):
        p = os.path.join(self.repo, 'CHAIN.json')
        return json.load(open(p)) if os.path.exists(p) else None

    def base_read(self, path):
        if path not in self._base_cache:
            r = subprocess.run(['git', '-C', self.repo, 'show', 'HEAD:' + path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self._base_cache[path] = r.stdout.decode('utf8', 'replace') if r.returncode == 0 else None
        return self._base_cache[path]

    def ptext(self):
        p = os.path.join(self.repo, 'problem.md')
        return open(p, errors='replace').read() if os.path.exists(p) else ''

    # -- test overlay: untracked/modified files of the repo that are not gold paths
    def overlay_files(self):
        out = sh(['git', '-C', self.repo, 'ls-files', '-mo', '--exclude-standard', '-z']).stdout.split('\0')
        skip = {'CHAIN.json', 'problem.md', 'check.json', 'CHECKER_ISSUES.md', 'materialize.json', REF_FIX}
        prod = set(self.gold_files) | {f['old_path'] for f in self.gold_files.values()}
        return sorted(f for f in out if f and f not in skip and f not in prod and not f.startswith('.pg'))


def _hunk_ops(h):
    lines = h['text'].split('\n')
    m = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', lines[0])
    new_no = int(m.group(3))
    ops = []
    for l in lines[1:]:
        if l.startswith('+'):
            ops.append(('+', l[1:], new_no)); new_no += 1
        elif l.startswith('-'):
            ops.append(('-', l[1:], None))
        elif l.startswith('\\'):
            continue
        elif l == '' and False:
            continue
        else:
            ops.append((' ', l[1:], new_no)); new_no += 1
    # git writes a trailing empty line artefact only for an empty last context line: drop a final bare ''
    return ops


REF_FIX = 'REFERENCE_FIX.json'


def load_ref_fix(repo):
    """11-26 (user): corrections of the PR's own added lines, so a needed behaviour the PR gets wrong stays in scope.
    repo/REFERENCE_FIX.json {"fixes": [{"path", "line": PR new-file line of an added line, "pr": its PR text, "lines": [...], "why"}]}
    -> {path: {line: [replacement lines]}} ([] deletes the line); written by bin/reffix.py"""
    p = os.path.join(repo, REF_FIX)
    if not os.path.exists(p): return {}
    out = {}
    for x in json.load(open(p)).get('fixes') or []:
        out.setdefault(x['path'], {})[int(x['line'])] = list(x.get('lines') or [])
    return out


def _fix_ops(ops, fx):
    # every replacement row keeps the PR line number of the added line it corrects, so units, owners and subsets stay as they are
    if not fx: return ops
    out = []
    for op, t, n in ops:
        if op == '+' and n in fx: out += [('+', x, n) for x in fx[n]]
        else: out.append((op, t, n))
    return out


def _post_text(task, f):
    """the PR's state of a gold file (every hunk applied)"""
    base = [] if f['status'] == 'A' else (task.base_read(f['old_path']) or '').split('\n')
    out, cur = [], 0
    for h in sorted(f['hunks'], key=lambda h: h['old_lo']):
        start = max(h['old_lo'] - 1, 0)
        out += base[cur:start]; pos = start
        for op, t, n in h['ops']:
            if op != '-': out.append(t)
            if op != '+': pos += 1
        cur = pos
    out += base[cur:]
    return '\n'.join(out) + ('\n' if f['status'] == 'A' else '')


RS_MOD = re.compile(r'^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;')


def _rs_mod_stubs(task, files, added):
    """12-01 (oxvg233w): a selected `mod x;` whose module file is a new gold file without a selected unit gets an empty module file, so the
    prefix builds as it will once the module's first unit lands (E0583 otherwise)"""
    for p, rows in added.items():
        txt = files.get(p)
        if not txt or not p.endswith('.rs'): continue
        lines = txt.split('\n')
        for r in rows:
            m = RS_MOD.match(lines[r - 1]) if 0 < r <= len(lines) else None
            if not m: continue
            d, stem = os.path.split(p); stem = stem[:-3]
            if stem not in ('mod', 'lib', 'main'): d = os.path.join(d, stem)
            for c in (os.path.join(d, m.group(1) + '.rs'), os.path.join(d, m.group(1), 'mod.rs')):
                if task.gold_files.get(c, {}).get('status') == 'A' and files.get(c) is None:
                    files[c] = ''


def apply_units(task, sel, owners=None, origins=None, support=True):
    """Production state when exactly the units of `sel` are applied to the base.
    -> (files, added): files {path: text|None} for every gold path (+ renamed-away old paths); added {path: set(1-based lines)}
    owners (optional dict, filled in place): {path: {1-based row: unit id}} for the added rows
    origins (optional dict, filled in place): {path: [PR new-file line of the added line each row comes from, or None]} (bin/reffix.py)
    12-01: support files (Task.support) take the PR's state when the selection is non-empty (embedded files: when it holds a unit that
    references them) and otherwise stay as in the base; they get no added rows"""
    sel = set(sel)
    files, added = {}, {}
    for p, f in task.gold_files.items():
        if p in getattr(task, 'support', ()):
            trig = task.support_units(p) if support and sel else set()
            on = bool(sel) and support and (trig is None or bool(trig & sel))
            files[p] = _post_text(task, f) if on else (None if f['status'] == 'A' else task.base_read(f['old_path']))
            if f['status'] == 'R' and on: files[f['old_path']] = None
            continue
        us = [u for u in task.by_path.get(p, []) if u['id'] in sel and u['kind'] != 'binary']
        old = f['old_path']
        st = f['status']
        if st == 'A':
            if not f['hunks']:      # empty new file (e.g. package __init__.py): present once any unit in its directory is applied
                d = os.path.dirname(p) + '/'
                files[p] = '' if any(u['id'] in sel and q.startswith(d) for q, uu in task.by_path.items() for u in uu) else None
                continue
            if not us:
                files[p] = None; continue
            nl = {}
            for h in f['hunks']:
                for op, t, n in h['ops']:
                    if op == '+': nl.setdefault(n, []).append(t)
            nl = {k: v for k, v in nl.items() if v}   # a corrected line may be deleted (no rows)
            last = max((n for n, ts in nl.items() if any(t.strip() for t in ts)), default=0)
            trailing_blank = {n for n in nl if n > last}      # blank lines at the end of the file belong to no unit
            keep = set()
            for u in us:
                if u['kind'] == 'file':
                    keep |= set(nl)
                else:       # filepart: head + part lines
                    hl = u.get('head_lines')
                    if hl: keep |= set(range(hl[0], hl[1] + 1))
                    keep |= set(u['added'])
            keep &= set(nl)
            if keep and max(keep) >= last:
                keep |= trailing_blank
            order = sorted(keep)
            rows, rowsof = [], {}
            for i in order:
                rowsof[i] = list(range(len(rows) + 1, len(rows) + 1 + len(nl[i]))); rows += nl[i]
            files[p] = '\n'.join(rows) + '\n'
            added[p] = set(range(1, len(rows) + 1))
            if origins is not None: origins[p] = [i for i in order for _ in nl[i]]
            if owners is not None:
                ow = {}
                for u in us:
                    if u['kind'] == 'file': ns = set(nl)
                    else:
                        hl = u.get('head_lines'); ns = (set(range(hl[0], hl[1] + 1)) if hl else set()) | set(u['added'])
                    for n in ns & set(rowsof):
                        for r in rowsof[n]: ow.setdefault(r, u['id'])
                owners[p] = ow
            continue
        if st == 'D':
            files[p] = task.base_read(p) if not us else None
            continue
        # M or R
        btxt = task.base_read(old)
        if btxt is None:
            raise ApplyError('base lacks %s' % old)
        if not us:
            files[p] = btxt if p == old else None
            if p != old: files[old] = btxt
            continue
        sel_h, own_h, rm_h = {}, {}, {}
        for u in us:
            if u['kind'] == 'hunk':
                hi = task.hunk_at.get((p, u['anchor'][0]))
                if hi is None: raise ApplyError('unit %s: no hunk at %s:%s' % (u['id'], p, u['anchor']))
                sel_h[hi] = None
                own_h.setdefault(hi, {})['*'] = u['id']
            elif u['kind'] == 'hunkpart':
                hi = task.hunk_at.get((p, u.get('hunk_lo')))
                if hi is None: raise ApplyError('unit %s: no hunk at %s:%s' % (u['id'], p, u.get('hunk_lo')))
                if sel_h.get(hi, set()) is None: continue
                sel_h.setdefault(hi, set()).update(u['added'])
                rm_h.setdefault(hi, set()).update(u.get('rm') or ())     # 12-01: removed lines a part of a mixed or removal hunk owns
                for n_ in u['added']: own_h.setdefault(hi, {}).setdefault(n_, u['id'])
            elif u['kind'] in ('rename',):
                pass
            else:
                raise ApplyError('unit %s kind %s cannot be applied' % (u['id'], u['kind']))
        base = btxt.split('\n')
        out, flags, cur, own_rows, org = [], [], 0, {}, []
        for hi in sorted(sel_h, key=lambda i: f['hunks'][i]['old_lo']):
            h = f['hunks'][hi]; inc = sel_h[hi]
            start = h['old_lo'] - 1
            out += base[cur:start]; flags += [False] * (start - cur); org += [None] * (start - cur)
            pos, k_rm = start, -1
            for op, t, n in h['ops']:
                if op == '+':
                    if inc is None or n in inc:
                        out.append(t); flags.append(True); org.append(n)
                        own_rows[len(out)] = own_h.get(hi, {}).get(n) or own_h.get(hi, {}).get('*')
                else:
                    if pos >= len(base) or base[pos] != t:
                        raise ApplyError('%s hunk @%d does not match the base at line %d' % (p, h['old_lo'], pos + 1))
                    if op == '-': k_rm += 1
                    if op == ' ' or (inc is not None and k_rm not in rm_h.get(hi, ())):     # a part keeps the removed lines other parts own
                        out.append(t); flags.append(False); org.append(None)
                    pos += 1
            cur = pos
        out += base[cur:]; flags += [False] * (len(base) - cur); org += [None] * (len(base) - cur)
        files[p] = '\n'.join(out)
        added[p] = {i + 1 for i, fl in enumerate(flags) if fl}
        if owners is not None: owners[p] = own_rows
        if origins is not None: origins[p] = org
        if p != old: files[old] = None
    if task.lang == 'rs': _rs_mod_stubs(task, files, added)
    return files, added


# ------------------------------------------------------------------------------------------------ syntax helpers
TOK = re.compile(r'[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|\'(?:[^\'\\]|\\.)*\'|"(?:[^"\\]|\\.)*"|`[^`]*`|\S')     # v3 materialize.TOK (JavaScript)
# the same token classes where quotes mean something else: Python triple-quoted strings; Go/Rust single quotes delimit one character
# (a Rust lifetime `'a` has no closing quote), so a quote pairing across lines never re-tokenizes the rest of a file
TOK_LANG = {
    'py': re.compile(r'[A-Za-z_][\w]*|\d+(?:\.\d+)?|"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|\'(?:[^\'\\\n]|\\.)*\'|"(?:[^"\\\n]|\\.)*"|\S'),
    'go': re.compile(r'[A-Za-z_][\w]*|\d+(?:\.\d+)?|\'(?:[^\'\\\n]|\\.[^\'\n]*)\'|"(?:[^"\\\n]|\\.)*"|`[^`]*`|\S'),
    'rs': re.compile(r'[A-Za-z_][\w]*|\d+(?:\.\d+)?|\'(?:[^\'\\\n]|\\.[^\'\n]*)\'|"(?:[^"\\]|\\.)*"|\S'),
}


def strip_comments(lang, text):
    """comments removed by pattern (v3 materialize: `//...` and `/* ... */`; Python: `#...`)"""
    if SHORT[lang] == 'py': return re.sub(r'#[^\n]*', '', text)
    return re.sub(r'//[^\n]*|/\*[\s\S]*?\*/', '', text)


def no_effect_change(lang, a, b):
    """Why the change a -> b of one file cannot alter behaviour, or None (unit_observation filter, 11-12): equal tokens once comments
    are removed (comments, `# noqa`, re-wrapping); in Python an equal syntax tree once annotations and docstrings are dropped; or a
    consistent one-to-one rename of identifiers that appear nowhere else in the file (no scope analysis, so a rename that
    reuses a name found elsewhere in the file stays in the report for the review)."""
    a, b = a or '', b or ''
    tok = TOK_LANG.get(SHORT[lang], TOK)
    ta, tb = (tok.findall(strip_comments(lang, t)) for t in (a, b))
    if ta == tb: return 'comments or layout only'
    if SHORT[lang] == 'py':
        import ast
        class _N(ast.NodeTransformer):
            def visit_arg(self, n): n.annotation = None; return n
            def visit_FunctionDef(self, n):
                n.returns = None
                if n.body and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], 'value', None), ast.Constant) and isinstance(n.body[0].value.value, str) and len(n.body) > 1: n.body = n.body[1:]
                self.generic_visit(n); return n
            visit_AsyncFunctionDef = visit_FunctionDef
            def visit_AnnAssign(self, n):
                if n.value is None: return None
                return ast.copy_location(ast.Assign(targets=[n.target], value=n.value, lineno=n.lineno), n)
        try:
            da, db = (ast.dump(_N().visit(ast.parse(t))) for t in (a, b))
            if da == db: return 'annotations or docstrings only'
        except Exception: pass
    if len(ta) == len(tb):
        fw, bw, ok = {}, {}, True
        isid = re.compile(r'[A-Za-z_]\w*$').match
        for x, y in zip(ta, tb):
            if x == y: continue
            if not (isid(x) and isid(y)) or fw.setdefault(x, y) != y or bw.setdefault(y, x) != x: ok = False; break
        if ok and fw and not (set(fw) & set(tb)) and not (set(bw) & set(ta)): return 'consistent rename %s' % ', '.join('%s->%s' % kv for kv in sorted(fw.items()))
    return None


def effective_lines(lang, pairs):
    """v3 materialize.effective_lines: changed tokens between base and reference over all files, in lines of this code's average token
    density (tokens per non-blank line), so a hunk that only re-wraps or re-indents code changes no tokens.  pairs: [(base text|None,
    new text|None)]"""
    changed = toks = lines = 0
    tok = TOK_LANG.get(SHORT[lang], TOK)
    for old, new in pairs:
        so, sn = strip_comments(lang, old or ''), strip_comments(lang, new or '')
        lo, ln = so.splitlines(), sn.splitlines()
        # 12-04: line-diff first so token SequenceMatcher only runs on changed line hunks (cuts 50s -> <0.05s on large webpack files
        # while keeping re-wrapped/re-indented blocks at 0 changed tokens)
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, lo, ln, autojunk=True).get_opcodes():
            if op == 'equal': continue
            a = tok.findall('\n'.join(lo[i1:i2])) if i2 > i1 else []
            b = tok.findall('\n'.join(ln[j1:j2])) if j2 > j1 else []
            if not a or not b:
                changed += len(a) + len(b)
            else:
                for top, ti1, ti2, tj1, tj2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
                    if top != 'equal': changed += (ti2 - ti1) + (tj2 - tj1)
        toks += len(tok.findall(so)) + len(tok.findall(sn))
        lines += sum(1 for l in lo if l.strip()) + sum(1 for l in ln if l.strip())
    return round(changed / max(toks / max(lines, 1), 1.0))


def idents_of(lang, path, text, strings=False):
    """identifier tokens of a source text (comments excluded); with strings=True also the words inside string literals"""
    src = text.encode('utf8', 'replace')
    tree = tsdefs.parser(LONG[SHORT[lang]], path).parse(src)
    ids, stack = set(), [tree.root_node]
    while stack:
        n = stack.pop()
        if n.type in COMMENT_TYPES: continue
        if n.type in tsdefs.IDENT or n.type in ('field_identifier', 'type_identifier', 'identifier', 'property_identifier'):
            ids.add(src[n.start_byte:n.end_byte].decode('utf8', 'replace'))
        elif strings and 'string' in n.type and n.child_count <= 3 and n.type not in ('string_fragment',):
            pass
        stack.extend(n.children)
    if strings:
        for m in re.finditer(r'"([^"\n]*)"|\'([^\'\n]*)\'|`([^`]*)`', text):
            s = m.group(1) or m.group(2) or m.group(3) or ''
            ids |= set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', s))
    return ids


def code_ext(lang):
    node_exts = ('.ts', '.tsx', '.mts', '.cts', '.js', '.mjs', '.jsx', '.cjs')
    return {'ts': node_exts, 'js': node_exts, 'py': ('.py',), 'go': ('.go',), 'rs': ('.rs',)}[SHORT[lang]]


def base_idents(task):
    """set of identifier-like words of all base source files of the language (cheap regex scan)"""
    key = '_base_idents'
    if hasattr(task, key): return getattr(task, key)
    exts = code_ext(task.lang)
    names = sh(['git', '-C', task.repo, 'ls-tree', '-r', '--name-only', 'HEAD']).stdout.split('\n')
    s = set()
    for n in names:
        if n.endswith(exts) or n.endswith(('.json', '.md')):
            r = subprocess.run(['git', '-C', task.repo, 'show', 'HEAD:' + n], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            s |= set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', r.stdout.decode('utf8', 'replace')))
    setattr(task, key, s)
    return s


# ------------------------------------------------------------------------------------------------ import cleanup
def cleanup_file(task, path, text):
    """variant-time cleanup so that a removed use does not leave a dangling import behind (Go: goimports; others need none)"""
    if task.lang != 'go' or text is None or not path.endswith('.go') or os.environ.get('PG_NO_CLEANUP'):
        return text
    if not os.path.exists(GOIMPORTS):      # a silent skip once made the author's check differ from the host's (11-06)
        raise RuntimeError('goimports not found at %s (set PG_GOIMPORTS)' % GOIMPORTS)
    r = subprocess.run([GOIMPORTS], input=text.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=dict(os.environ, PATH=GOBIN_DIR + ':' + os.environ.get('PATH', ''), GOFLAGS='-mod=mod', GOPROXY='off'), cwd=os.path.dirname(os.path.abspath(task.repo)))
    return r.stdout.decode('utf8', 'replace') if r.returncode == 0 and r.stdout else text


# ------------------------------------------------------------------------------------------------ variant trees
class Trees:
    """base template + hardlinked per-variant trees (production state + test overlay)"""

    def __init__(self, task):
        self.task = task
        os.makedirs(TMP, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix='pgchk-', dir=E.fast_tmp_dir('wt'))
        self.t0 = os.path.join(self.root, 'base')
        os.makedirs(self.t0)
        ar = subprocess.Popen(['git', '-C', task.repo, 'archive', 'HEAD'], stdout=subprocess.PIPE)
        subprocess.check_call(['tar', '-x', '-C', self.t0], stdin=ar.stdout); ar.wait()
        self.n = 0
        self.lock = threading.Lock()

    def make(self, files, overlay=True, extra=None, cleanup=True):
        """files: {path: text|None} production state; extra: {path: text} additional files (e.g. tsconfig)"""
        with self.lock:
            self.n += 1; d = os.path.join(self.root, 'v%d' % self.n)
        subprocess.check_call(['cp', '-al', self.t0, d])
        task = self.task
        for p, txt in files.items():
            fp = os.path.join(d, p)
            base_txt = task.base_read(p)
            if txt is not None and cleanup and txt != base_txt:
                txt = cleanup_file(task, p, txt)
            if os.path.lexists(fp): os.unlink(fp)
            if txt is not None:
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                open(fp, 'w').write(txt)
        if overlay:
            for f in task.overlay_files():
                src = os.path.join(task.repo, f)
                if not os.path.isfile(src): continue
                fp = os.path.join(d, f)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                if os.path.lexists(fp): os.unlink(fp)
                shutil.copy(src, fp)
        for p, txt in (extra or {}).items():
            fp = os.path.join(d, p)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            open(fp, 'w').write(txt)
        return d

    def drop(self, d):
        shutil.rmtree(d, ignore_errors=True)

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ env runs
def _prod_profile(task):
    prof = dict(task.profile)
    steps = prof['check']
    if task.lang == 'go':
        steps = [s for s in steps if s[0] == 'build']
    elif task.lang == 'rs':
        steps = [(n, re.sub(r' --(all-targets|tests|benches|examples)\b', '', c)) for n, c in steps]     # production only (auto profiles use --lib --bins --tests)
    elif task.lang == 'ts':
        tc = os.path.join(task.workdir_rel, 'tsconfig.pgprod.json').replace('\\', '/')
        steps = [(n, re.sub(r'(--noEmit)( -p \S+)?', r'\1 -p tsconfig.pgprod.json', c)) for n, c in steps]
    prof['check'] = steps
    return prof


def ws_aliases(task):
    """11-30 (valibot802v): workspace packages of a TS/JS monorepo whose entry is an unbuilt dist/ resolve to their source entry in
    the test run, as `pnpm install` plus a build would make them; a new package that imports a sibling by name (the PR's own
    `import * as v from 'valibot'`) otherwise fails to load offline. -> {name: (/src/<dir>/src/index.ts, built entry)}; the test config
    applies an alias only when the built entry is missing in the image"""
    if getattr(task, '_ws_alias', None) is not None: return task._ws_alias
    out = {}
    try:
        tracked = set(sh(['git', '-C', task.repo, 'ls-tree', '-r', '--name-only', 'HEAD']).stdout.split('\n'))
        for pj in sorted(f for f in tracked if f.endswith('package.json') and f.count('/') <= 2 and 'node_modules' not in f and f != 'package.json'):
            d = os.path.dirname(pj)
            try: meta = json.loads(sh(['git', '-C', task.repo, 'show', 'HEAD:' + pj]).stdout)
            except Exception: continue
            name = meta.get('name'); entry = meta.get('module') or meta.get('main') or ''
            if not name or not entry: continue
            built = os.path.normpath(os.path.join(d, entry))
            src = next((os.path.join(d, 'src', x) for x in ('index.ts', 'index.tsx', 'index.js', 'index.mjs') if os.path.join(d, 'src', x) in tracked), None)
            if src and built not in tracked and re.match(r'(dist|build|lib)/', os.path.normpath(entry)):
                out[name] = ('/src/' + src, '/src/' + built)
    except Exception:
        out = {}
    task._ws_alias = out
    return out


VITE_BASES = ('vitest.config.ts', 'vitest.config.mts', 'vitest.config.js', 'vitest.config.mjs', 'vite.config.ts', 'vite.config.mts', 'vite.config.js', 'vite.config.mjs')


def tsconfig_excludes(task, path, workdir, visited):
    path = os.path.normpath(path)
    if path in visited or path.startswith('../') or os.path.isabs(path):
        return None
    text = task.base_read(path)
    if not text:
        return None
    tokens = r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/'
    try:
        uncommented = re.sub(tokens, lambda m: m[0] if m[0].startswith('"') else '', text)
        config = json.loads(re.sub(r'"(?:\\.|[^"\\])*"|,(?=\s*[]})])',
                                   lambda m: m[0] if m[0].startswith('"') else '', uncommented))
    except ValueError:
        return None
    if not isinstance(config, dict):
        return None
    directory = os.path.dirname(path)
    if isinstance(config.get('exclude'), list):
        return [os.path.relpath(os.path.join(directory, entry), workdir or '.')
                for entry in config['exclude'] if isinstance(entry, str)]
    parents = config.get('extends', [])
    if isinstance(parents, str):
        parents = [parents]
    if not isinstance(parents, list):
        return None
    for parent in reversed(parents):
        if isinstance(parent, str) and parent.startswith(('./', '../')):
            parent = os.path.join(directory, parent)
            inherited = tsconfig_excludes(task, parent if parent.endswith('.json') else parent + '.json',
                                          workdir, visited | {path})
            if inherited is not None:
                return inherited
    return None


def pg_extra(task):
    """extra files a variant tree needs for production-only checks (and, 11-30, the workspace aliases of the test run)"""
    if task.lang == 'ts':
        p = os.path.join(task.workdir_rel, 'tsconfig.pgprod.json')
        ex = ['node_modules', 'dist', '**/benchmark/**', '**/tests/**', '**/test/**', '**/__tests__/**', '**/*.test.ts', '**/*.spec.ts', '**/*.test-d.ts', '**/*.test.tsx']
        inherited = tsconfig_excludes(task, os.path.join(task.workdir_rel, 'tsconfig.json'), task.workdir_rel, set()) or []
        out = {p: json.dumps({'extends': './tsconfig.json', 'exclude': list(dict.fromkeys(inherited + ex))})}
    else:
        out = {}
    if task.lang in ('ts', 'js') and ws_aliases(task):
        base = next((b for b in VITE_BASES if os.path.exists(os.path.join(task.repo, task.workdir_rel, b))), None)
        al = ',\n  '.join('[/^%s$/, %s, %s]' % (re.escape(n).replace('/', '\\/'), json.dumps(t[0]), json.dumps(t[1])) for n, t in sorted(ws_aliases(task).items()))
        out[os.path.join(task.workdir_rel, 'vitest.pgalias.config.ts')] = (
            "import { existsSync } from 'node:fs';\nimport { mergeConfig } from 'vite';\n" + ("import base from './%s';\n" % base if base else "const base = {};\n") +
            "const b = typeof base === 'function' ? await base({ command: 'serve', mode: 'test' }) : base;\n"
            "const ws = [\n  %s\n];\n"
            "const alias = ws.filter(([, , built]) => !existsSync(built)).map(([find, replacement]) => ({ find, replacement }));\n"
            "export default alias.length ? mergeConfig(b, { resolve: { alias } }) : b;\n" % al)
    return out


def _parse_prod_out(out_dir, names, r, baseline):
    steps, diags, logs = [], [], []
    for n in names:
        rcf = os.path.join(out_dir, 'check_%s.rc' % n); lg = os.path.join(out_dir, 'check_%s.log' % n)
        rc = int(open(rcf).read().strip()) if os.path.exists(rcf) else None
        text = open(lg, errors='replace').read() if os.path.exists(lg) else ''
        logs.append(text[-20000:])
        steps.append({'name': n, 'rc': rc})
        if rc != 0:
            if n == 'import':
                try: diags += [dict(d, step=n) for d in json.loads(text.strip().splitlines()[-1])]
                except Exception: diags.append({'step': n, 'file': '', 'line': 0, 'code': '', 'msg': text[-300:]})
            else:
                dd = [dict(d, step=n) for d in E.parse_diags(n, text)]
                diags += dd or [{'step': n, 'file': '', 'line': 0, 'code': '', 'msg': text[-300:]}]
    ok = all(s['rc'] == 0 for s in steps) and not r['timed_out']
    infra = bool(r['timed_out'] or r['rc'] in (125, 137) or any(s['rc'] is None for s in steps) or any(p in (r.get('runner_log') or '') for p in E.INFRA_PATTERNS)
                 or any(p in t for p in E.INFRA_PATTERNS for t in logs))
    nospace = _nospace(r.get('runner_log'), *logs)
    res = {'ok': ok, 'infra': infra or nospace, 'nospace': nospace, 'diagnostics': diags, 'runtime_s': r['runtime_s'], 'timed_out': r['timed_out'], 'out_dir': out_dir}
    key = lambda d: (d.get('step'), d.get('file'), (d.get('msg') or '').split('\n')[0])
    seen = {key(d) for d in (baseline or [])}
    res['new_diagnostics'] = [d for d in diags if key(d) not in seen]
    res['ok_vs_baseline'] = not res['new_diagnostics'] and not res['infra']
    return res


def _pkey(task, files, baseline, full):
    import hashlib
    img = _image_id(task.image)
    if not img or files is None: return None
    head = sh(['git', '-C', task.repo, 'rev-parse', 'HEAD']).stdout.strip()
    if not head: return None
    h = hashlib.sha256()
    def put(tag, b):
        if isinstance(b, str): b = b.encode('utf8', 'surrogateescape')
        h.update(tag.encode('utf8', 'surrogateescape') + b'\0' + str(len(b)).encode() + b'\0' + b)
    put('pv', str(VCACHE_V)); put('image', img); put('head', head)
    for p in sorted(files):
        t = files[p]
        put('f:' + p, b'\x01deleted' if t is None else b'\x02' + t.encode('utf8', 'surrogateescape'))
    ex = pg_extra(task)
    for p in sorted(ex): put('x:' + p, ex[p])
    prof = task.profile if full else _prod_profile(task)
    checkscript = E.check_script(prof)[0]
    put('checkscript', checkscript)
    if '/opt/pg/jsimport.mjs' in checkscript:
        helper = os.path.join(E.HOME, 'docker', 'jsimport.mjs')
        if os.path.isfile(helper):
            with open(helper, 'rb') as f:
                put('jsimport', f.read())
    put('baseline', json.dumps(baseline or [], sort_keys=True, default=str))
    return h.hexdigest()


def prod_check(task, wt, baseline=None, timeout=1800, full=False, files=None):
    """production-only build check (tests excluded).  -> {ok, ok_vs_baseline, diagnostics, new_diagnostics, out_dir, runtime_s}"""
    cpath = None
    if files is not None and os.environ.get('PG_VCACHE', '1') != '0':
        try:
            pk = _pkey(task, files, baseline, full)
            if pk: cpath = os.path.join(task.W, '.vcache', 'prod_' + pk + '.json')
        except Exception: cpath = None
    if cpath and os.path.isfile(cpath):
        try:
            res = json.load(open(cpath))
            LOG('prod vcache hit %s' % os.path.basename(cpath)[:17])
            return res
        except (OSError, ValueError): pass
    prof = task.profile if full else _prod_profile(task)
    script, names = E.check_script(prof)
    _wait_disk()
    r = E.docker_run(task.image, wt, 'check', {'PG_CHECKCMD': script, 'PG_WORKDIR': prof['workdir']}, timeout)
    res = _parse_prod_out(r['out'], names, r, baseline)
    shutil.rmtree(r['out'], ignore_errors=True)
    if cpath and not res.get('infra') and not res.get('timed_out'):
        try:
            os.makedirs(os.path.dirname(cpath), exist_ok=True)
            tmp = '%s.%d.%d.tmp' % (cpath, os.getpid(), threading.get_ident())
            save = dict(res, out_dir='')
            with open(tmp, 'w') as f: json.dump(save, f)
            os.replace(tmp, cpath)
        except Exception: pass
    return res


def bench_files(task, files):
    """benchmark test files among the overlay"""
    return [f for f in files if _is_bench(task, f)]


def _is_bench(task, f):
    if task.lang == 'go': return f.endswith('_test.go')
    if task.lang == 'rs': return bool(re.search(r'(^|/)tests/[^/]+\.rs$', f))
    if task.lang == 'py': return bool(re.search(r'(^|/)test_[^/]*\.py$', f))
    return bool(re.search(r'\.(test|spec)\.[cm]?[jt]sx?$', f))


def _test_cmd(task, files):
    """-> (command, adapter name) running exactly the benchmark tests"""
    prof = task.profile
    bf = bench_files(task, files)
    if not bf:
        # 12-05: never invoke jest/vitest/pytest/go test without file filters (unfiltered webpack jest wrote 8.5 GB/ctr onto /)
        return 'echo "ERROR: no benchmark test files found (JS/TS: *.test.js|*.spec.ts, Python: test_*.py, Rust: tests/*.rs, Go: *_test.go)" >&2; exit 1', prof.get('adapter', 'generic')
    if task.lang == 'go':
        pk = sorted({'./' + os.path.dirname(f) for f in bf})
        return 'go test -count=1 -timeout %ss -json %s > /out/report.jsonl' % (os.environ.get('PG_GO_TEST_TIMEOUT', '120'), ' '.join(pk)), 'go_json'
    if task.lang in ('ts', 'js'):
        rel = [f[len(task.workdir_rel) + 1:] if task.workdir_rel and f.startswith(task.workdir_rel + '/') else f for f in bf]
        sel = A.select_args('files', ['%s::x' % ((task.workdir_rel + '/' + r) if task.workdir_rel else r) for r in rel])
        # 12-01 (vitest11432w, vitest11515w): vitest >= 3 resolves a path-like filter against its cwd (the workdir), so the repository path
        # `packages/vitest/tests/..` named no file there (`No test files found`); a workdir-relative path also matches older vitest's substring filter
        if 'valibot' in task.env['repo'] or 'vitest' in prof['test']: sel = ' '.join(shell_q(r) for r in rel)
        cmd = prof['test'].replace('$PG_SEL', sel)
        if ws_aliases(task) and 'vitest' in cmd and '--config' not in cmd:   # 11-30: workspace aliases (pg_extra)
            cmd = cmd.replace('vitest run', 'vitest run --config vitest.pgalias.config.ts', 1)
        return cmd, prof['adapter']
    if task.lang == 'py':
        return prof['test'].replace('$PG_SEL', ' '.join(shell_q(f) for f in bf)), prof['adapter']
    if task.lang == 'rs':
        bins = sorted({re.sub(r'\.rs$', '', os.path.basename(f)) for f in bf})
        base = re.sub(r'--no-fail-fast', '--no-fail-fast', prof['test'].replace(' $PG_SEL', ''))
        s = ''
        rel = {re.sub(r'\.rs$', '', os.path.basename(f)): (f[len(task.workdir_rel) + 1:] if task.workdir_rel and f.startswith(task.workdir_rel + '/') else f) for f in bf}
        for b in bins:
            # a crate with `autotests = false` lists its test targets in Cargo.toml: the host declares the benchmark crates in the run copy, so
            # neither the author nor the solver edits the manifest (11-12: just3247p's author committed them into the base)
            s += ("if grep -qE '^autotests *= *false' Cargo.toml && ! grep -qE '^name *= *\"%s\"' Cargo.toml; then "
                  "printf '\\n[[test]]\\nname = \"%s\"\\npath = \"%s\"\\n' >> Cargo.toml; fi; ") % (b, b, rel.get(b, 'tests/%s.rs' % b))
            s += 'cargo nextest run --test %s --no-fail-fast --offline --config-file /opt/pg/nextest.toml; echo $? > /out/rc_%s; ' % (b, b)
            s += 'if [ -f /out/report.xml ]; then mv /out/report.xml /out/report_%s.xml; fi; ' % b
        return s, 'rust_multi'
    raise ValueError(task.lang)


def shell_q(s):
    import shlex
    return shlex.quote(s)


def _rust_multi(out):
    res, err = {}, None
    for f in os.listdir(out):
        m = re.match(r'report_(.+)\.xml$', f)
        if m:
            import xml.etree.ElementTree as ET
            root = ET.parse(os.path.join(out, f)).getroot()
            for ts in root.iter('testsuite'):
                for tc, st in A._junit_cases(ts):
                    res['%s::%s' % (ts.get('name'), tc.get('name'))] = st
        m = re.match(r'rc_(.+)$', f)
        if m and open(os.path.join(out, f)).read().strip() != '0' and not os.path.exists(os.path.join(out, 'report_%s.xml' % m.group(1))):
            res['%s::[crate]' % m.group(1)] = 'error'
    return res, err


A.PARSERS.setdefault('rust_multi', _rust_multi)


GO_MARK = re.compile(r'\s*(=== (RUN|PAUSE|CONT|NAME)|--- (FAIL|PASS|SKIP))')
MSG_LIMIT = 300      # failure message length kept per test; `run` raises it so authors read whole messages (11-30)


def failure_details(task, out_dir):
    """{test_id: (kind, message)} for failing tests; kind in assertion|error"""
    det = {}
    L = MSG_LIMIT
    try:
        if task.lang == 'go':
            outs, pkgs, bout, failed_build = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list), {}
            for line in open(os.path.join(out_dir, 'report.jsonl'), errors='replace'):
                if not line.startswith('{'): continue
                try: e = json.loads(line)
                except ValueError: continue
                if e.get('Action') == 'build-output':
                    bout[re.sub(r' \[.*$', '', e.get('ImportPath', ''))].append(e.get('Output', ''))
                elif e.get('Action') == 'output':
                    (outs[(e['Package'], e['Test'])] if e.get('Test') else pkgs[e['Package']]).append(e.get('Output', ''))
                if e.get('FailedBuild'): failed_build[e['Package']] = re.sub(r' \[.*$', '', e['FailedBuild'])
            for (pkg, t), o in outs.items():
                txt = ''.join(o)
                kind = 'error' if 'panic:' in txt or 'runtime error' in txt else 'assertion'
                msg = txt[-L:]
                if not [x for x in o if not GO_MARK.match(x)]:
                    # 11-30 (gogit1731v): a panic inside a subtest is printed under its parent test, which the leaf filter drops; the
                    # message carries the nearest parent's own output (the kind stays the leaf's, so the gates read the same)
                    par = t
                    while '/' in par:
                        par = par.rsplit('/', 1)[0]
                        po = [x for x in outs.get((pkg, par), []) if not GO_MARK.match(x)]
                        if po:
                            msg = (txt + '(output of the parent test %s)\n' % par + ''.join(po))[:max(L, 800)]; break
                det['%s.%s' % (pkg, t)] = (kind, msg)
            for pkg, o in pkgs.items():
                txt = ''.join(o)
                if 'build failed' in txt or '[setup failed]' in txt:
                    fb = failed_build.get(pkg) or pkg
                    det['%s.[package]' % pkg] = ('error', (''.join(bout.get(fb, [])) if fb else '') + txt[-L:])
        elif task.lang in ('ts', 'js'):
            d = json.load(open(os.path.join(out_dir, 'report.json')))
            for tr in d.get('testResults', []):
                name = tr.get('name', '').replace('/src/', '')
                for a in tr.get('assertionResults', []):
                    if a.get('status') == 'failed':
                        msg = '\n'.join(a.get('failureMessages') or [])[:max(500, L)]
                        bad = re.search(r'(TypeError|ReferenceError|SyntaxError|Cannot find module|is not a function|is not defined|Cannot read prop)', msg)
                        det['%s::%s' % (name, a.get('fullName') or a.get('title'))] = ('error' if bad else 'assertion', msg)
        else:
            import xml.etree.ElementTree as ET
            for f in os.listdir(out_dir):
                if f.startswith('report') and f.endswith('.xml'):
                    root = ET.parse(os.path.join(out_dir, f)).getroot()
                    for tc in root.iter('testcase'):
                        fl = tc.find('failure')
                        if fl is None: fl = tc.find('error')
                        if fl is not None:
                            msg = (fl.get('message') or '') + (fl.text or '')[:L]
                            det[tc.get('classname', '') + '::' + tc.get('name', '')] = ('assertion' if re.search(r'assert', msg, re.I) else 'error', msg[:max(400, L)])
    except Exception as ex:
        det['<details>'] = ('error', 'could not read failure details: %s' % ex)
    return det


def _parse_bench_out(task, adapter, r, tail):
    tests, err = A.PARSERS[adapter](r['out'])
    tests = dict(tests or {})
    det = failure_details(task, r['out'])
    # leaf filter: a go parent whose subtests exist is not a test of its own
    if task.lang == 'go':
        for k in list(tests):
            if any(o.startswith(k + '/') for o in tests): del tests[k]
    kinds = {k: det.get(k, ('error' if v == 'error' else 'assertion', ''))[0] for k, v in tests.items() if v in ('failed', 'error')}
    msgs = {k: det.get(k, ('', ''))[1] for k in kinds}
    unit_err = {}
    for k, v in tests.items():
        if v == 'error' and ('[package]' in k or '<suite>' in k or '[crate]' in k):
            m = re.search(r'(?:benchmark|tests)[/.:]*(?:bench_)?(s\d+|e2e|keep)', k, re.I)
            if m: unit_err[m.group(1).upper()] = (det.get(k, ('', ''))[1] or 'package/suite error')[-300:]
    res = {'tests': tests, 'kinds': kinds, 'msgs': msgs, 'unit_errors': unit_err, 'rc': r['rc'], 'timed_out': r['timed_out'],
           'report_error': err, 'runtime_s': r['runtime_s'], 'log_tail': tail[-1500:]}
    res['_infra'] = bool(r['timed_out'] or r['rc'] in (125, 137) or any(p in tail for p in E.INFRA_PATTERNS) or any(p in (r.get('runner_log') or '') for p in E.INFRA_PATTERNS))
    res['_nospace'] = _nospace(tail, r.get('runner_log'))
    res['_infra'] = bool(res['_infra'] or res['_nospace'] or (err and not tests))   # no report at all: the runner died, not a verdict
    return res


def run_bench(task, wt, timeout=900):
    """run exactly the benchmark tests in tree `wt`.  -> {tests:{id:status}, kinds:{id:kind}, msgs, unit_errors:{unit:msg}, ...}"""
    ov = task.overlay_files()
    if not bench_files(task, ov):
        return {'tests': {}, 'kinds': {}, 'msgs': {}, 'unit_errors': {}, 'rc': 1, 'timed_out': False,
                'report_error': 'no benchmark test files found', 'runtime_s': 0.0,
                'log_tail': 'no benchmark test files found (JS/TS: *.test.js|*.spec.ts, Python: test_*.py, Rust: tests/*.rs, Go: *_test.go)', '_infra': False, '_nospace': False}
    cmd, adapter = _test_cmd(task, ov)
    for attempt in range(3):
        _wait_disk()
        r = E.docker_run(task.image, wt, 'test', {'PG_TESTCMD': cmd, 'PG_WORKDIR': task.profile['workdir']}, timeout)
        lg = os.path.join(r['out'], 'test.log')
        tail = open(lg, errors='replace').read()[-20000:] if os.path.exists(lg) else ''
        if not any(p in tail for p in E.INFRA_PATTERNS): break
        time.sleep(20)
    res = _parse_bench_out(task, adapter, r, tail)
    if os.environ.get('PG_KEEP_OUT'): LOG('kept test out dir', r['out'])
    else: shutil.rmtree(r['out'], ignore_errors=True)
    return res


def _wait_disk():
    """Wait for scratch and root disk headroom before requesting a container.

    The container launcher checks the root reserve again immediately before launch.
    """
    try:
        root_min = max(E.ROOT_MINFREE_GB, float(os.environ.get('PG_VAR_MINFREE_ROOT_GB', '3')))
        need = [('/', root_min * 2 ** 30), (TMP if os.path.isdir(TMP) else ROOT, float(os.environ.get('PG_VAR_MINFREE_GB', '40')) * 2 ** 30)]
        lim = float(os.environ.get('PG_VAR_MAXWAIT_S', '1800'))
        short = lambda: [(p, shutil.disk_usage(p).free) for p, n in need if shutil.disk_usage(p).free < n]
        t0 = time.time(); said = False
        while short() and time.time() - t0 < lim:
            if not said: LOG('disk: waiting before starting a variant container: %s' % ', '.join('%s %.1f GB free (need %.0f)' % (p, f / 2 ** 30, dict(need)[p] / 2 ** 30) for p, f in short())); said = True
            time.sleep(20)
        if said: LOG('disk: waited %.0f s; %s' % (time.time() - t0, ', '.join('%s %.1f GB free' % (p, shutil.disk_usage(p).free / 2 ** 30) for p, n in need)))
    except Exception as ex:
        LOG('disk wait skipped: %r' % (ex,))


def _nospace(*texts):
    return any(t and re.search(r'no space left on device|ENOSPC', t, re.I) for t in texts)


# ---------------------------------------------------------------------------------------------- variant result cache (12-01)
# A variant run (build check + benchmark tests in one docker image) is a function of the image, the tree content and the run parameters.
# Results of completed runs are stored under <workdir>/.vcache/<sha256>.json and reused by check.py, `run --variant` and the host check.
# Timed-out runs and infrastructure errors are never stored.  PG_VCACHE=0 disables the cache.  Bump VCACHE_V when run/parse code changes.
VCACHE_V = 1
_IMG_ID = {}


def _image_id(image):
    c = _IMG_ID.get(image)
    if c and time.time() - c[1] < 60: return c[0]
    v = E.image_id(image)   # store id when loaded from an archive store, else docker image id
    _IMG_ID[image] = (v, time.time())
    return v


def _vkey(task, files, tests, baseline, full_check, tests_if_unbuilt, tmo, rep):
    import hashlib
    img = _image_id(task.image)
    if not img: return None
    h = hashlib.sha256()
    def put(tag, b):
        if isinstance(b, str): b = b.encode('utf8', 'surrogateescape')
        h.update(tag.encode('utf8', 'surrogateescape') + b'\0' + str(len(b)).encode() + b'\0' + b)
    put('v', str(VCACHE_V)); put('image', img)
    head = sh(['git', '-C', task.repo, 'rev-parse', 'HEAD']).stdout.strip()
    if not head: return None
    put('head', head)
    for p in sorted(files):                                     # production state: path + full content (None = deleted)
        t = files[p]
        put('f:' + p, b'\x01deleted' if t is None else b'\x02' + t.encode('utf8', 'surrogateescape'))
    ov = task.overlay_files()
    put('overlay', json.dumps(ov))
    for f in ov:                                                # test / benchmark overlay: full bytes
        fp = os.path.join(task.repo, f)
        put('o:' + f, open(fp, 'rb').read() if os.path.isfile(fp) else b'\x01missing')
    ex = pg_extra(task)
    for p in sorted(ex): put('x:' + p, ex[p])
    cmd, adapter = _test_cmd(task, ov)
    put('testcmd', cmd + '\0' + adapter)
    checkscript = E.check_script(task.profile if full_check else _prod_profile(task))[0]
    put('checkscript', checkscript)
    if '/opt/pg/jsimport.mjs' in checkscript:
        helper = os.path.join(E.HOME, 'docker', 'jsimport.mjs')
        if os.path.isfile(helper):
            with open(helper, 'rb') as f:
                put('jsimport', f.read())
    put('profile', json.dumps(task.profile, sort_keys=True, default=str))
    put('taskenv', json.dumps(task.env, sort_keys=True, default=str))
    put('task', json.dumps([task.lang, task.workdir_rel, task.image], default=str))
    put('baseline', json.dumps(baseline or [], sort_keys=True, default=str))
    put('params', json.dumps({'tests': bool(tests), 'full': bool(full_check), 'unbuilt': bool(tests_if_unbuilt), 'tmo': tmo, 'rep': rep,
                              'go_tmo': os.environ.get('PG_GO_TEST_TIMEOUT', '120'), 'mem': os.environ.get('PG_MEM', '16g')}, sort_keys=True))
    return h.hexdigest()


def run_variant(task, trees, files, tests=True, baseline=None, label='', full_check=False, tests_if_unbuilt=True, tmo=900, rep=0):
    """cached front of _run_variant; `rep` numbers deliberate repetitions of the same tree (check.py --rounds), each repetition has its own entry"""
    path = None
    if os.environ.get('PG_VCACHE', '1') != '0':
        try:
            key = _vkey(task, files, tests, baseline, full_check, tests_if_unbuilt, tmo, rep)
            if key: path = os.path.join(task.W, '.vcache', key + '.json')
        except Exception as ex:
            LOG('vcache key failed, running uncached: %r' % (ex,))
    if path and os.path.isfile(path):
        try:
            res = json.load(open(path)); res['label'] = label
            LOG('vcache hit %s (%s)' % (os.path.basename(path)[:12], label)); return res
        except (OSError, ValueError): pass
    res = _run_variant(task, trees, files, tests, baseline, label, full_check, tests_if_unbuilt, tmo)
    if res.get('_retry'):                   # ENOSPC or an empty base/gold result is an infrastructure failure: wait for disk space, rerun once, never cache a failed one
        LOG('variant %s: infrastructure failure (ENOSPC or no test results); waiting for disk and rerunning once' % label)
        _wait_disk()
        res = _run_variant(task, trees, files, tests, baseline, label, full_check, tests_if_unbuilt, tmo)
    res.pop('_nospace', None); res.pop('_retry', None)
    bad = bool(res.pop('_infra', False))
    if path and not bad and not res.get('timed_out'):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = '%s.%d.%d.tmp' % (path, os.getpid(), threading.get_ident())
            with open(tmp, 'w') as f: json.dump(res, f)
            os.replace(tmp, path)
        except Exception as ex:
            LOG('vcache write failed: %r' % (ex,))
    return res


def _run_variant(task, trees, files, tests=True, baseline=None, label='', full_check=False, tests_if_unbuilt=True, tmo=900):
    """build a variant (production state `files`), run the production check and the benchmark tests.  Tests run even when the
    check fails (go/vitest/pytest isolate packages and files); `built` tells whether the production code compiled.
    12-02: when tests=True and prod_check is uncached (with no baseline-only build gate), run check + test in a single container
    so compiled artifacts (Rust /src/target, Go/TS/Python warm state) are reused directly without doubling container runs."""
    wt = trees.make(files, extra=pg_extra(task))
    t0 = time.time()
    try:
        cpath = None
        if files is not None and os.environ.get('PG_VCACHE', '1') != '0':
            try:
                pk = _pkey(task, files, baseline, full_check)
                if pk: cpath = os.path.join(task.W, '.vcache', 'prod_' + pk + '.json')
            except Exception: cpath = None
        prod_hit = bool(cpath and os.path.isfile(cpath))
        if tests and not prod_hit and (not baseline or tests_if_unbuilt) and os.environ.get('PG_SINGLE_CTR', '1') != '0':
            prof = task.profile if full_check else _prod_profile(task)
            script, names = E.check_script(prof)
            cmd, adapter = _test_cmd(task, task.overlay_files())
            _wait_disk()
            r = E.docker_run(task.image, wt, 'both',
                             {'PG_CHECKCMD': script, 'PG_TESTCMD': cmd, 'PG_WORKDIR': prof['workdir'],
                              'PG_TESTS_IF_UNBUILT': '1' if tests_if_unbuilt else '0'},
                             tmo + 600)
            c = _parse_prod_out(r['out'], names, r, baseline)
            if cpath and not c.get('infra') and not c.get('timed_out'):
                try:
                    os.makedirs(os.path.dirname(cpath), exist_ok=True)
                    tmp = '%s.%d.%d.tmp' % (cpath, os.getpid(), threading.get_ident())
                    with open(tmp, 'w') as f: json.dump(dict(c, out_dir=''), f)
                    os.replace(tmp, cpath)
                except Exception: pass
            nd = c['new_diagnostics']
            errs = [d for d in nd if not re.match(r'\s*warning\b', d.get('msg') or '')] or nd
            res = {'label': label, 'built': c['ok_vs_baseline'], 'diagnostics': errs[:12], 'diagnostics_all': errs[:80], 'check_s': c['runtime_s']}
            infra = bool(c.get('infra') or c.get('timed_out'))
            if os.path.exists(os.path.join(r['out'], 'ran_tests')):
                lg = os.path.join(r['out'], 'test.log')
                tail = open(lg, errors='replace').read()[-20000:] if os.path.exists(lg) else ''
                trc_f = os.path.join(r['out'], 'test.rc')
                tr = dict(r)
                if os.path.exists(trc_f):
                    try: tr['rc'] = int(open(trc_f).read().strip())
                    except Exception: pass
                res.update(_parse_bench_out(task, adapter, tr, tail))
            else:
                res.update({'tests': {}, 'kinds': {}, 'msgs': {}, 'unit_errors': {}})
            if os.environ.get('PG_KEEP_OUT'): LOG('kept combined out dir', r['out'])
            else: shutil.rmtree(r['out'], ignore_errors=True)
        else:
            c = prod_check(task, wt, baseline=baseline, full=full_check, files=files)
            nd = c['new_diagnostics']
            errs = [d for d in nd if not re.match(r'\s*warning\b', d.get('msg') or '')] or nd          # warnings never explain a failed build; errors come first
            res = {'label': label, 'built': c['ok_vs_baseline'], 'diagnostics': errs[:12], 'diagnostics_all': errs[:80], 'check_s': c['runtime_s']}
            infra = bool(c.get('infra') or c.get('timed_out'))
            if tests and (c['ok_vs_baseline'] or tests_if_unbuilt):
                res.update(run_bench(task, wt, tmo))
            else:
                res.update({'tests': {}, 'kinds': {}, 'msgs': {}, 'unit_errors': {}})
        res['total_s'] = round(time.time() - t0, 1)
        res['_nospace'] = bool(c.get('nospace') or res.get('_nospace'))
        # 12-01 (happydom1705w): a base/gold run that builds and ran tests but returned no result at all is a dead runner, not a verdict
        zero = label in ('base', 'gold') and bool(res.get('built')) and 'rc' in res and not res.get('tests')
        res['_retry'] = bool(res['_nospace'] or zero)
        res['_infra'] = bool(infra or res.get('_infra') or res['_nospace'] or zero)
        return res
    finally:
        trees.drop(wt)


def parallel(jobs, fns):
    with ThreadPoolExecutor(jobs) as ex:
        return list(ex.map(lambda f: f(), fns))


# ------------------------------------------------------------------------------------------------ chain graph helpers
def closure(steps):
    """transitive prerequisites per step id"""
    dep = {s['id']: set(s.get('depends_on') or []) for s in steps}
    anc = {k: set(v) for k, v in dep.items()}
    ch = True
    while ch:
        ch = False
        for k in anc:
            new = set(anc[k])
            for d in list(anc[k]): new |= anc.get(d, set())
            if new != anc[k]: anc[k] = new; ch = True
    return anc


def longest_path(ids, edges):
    """longest path (in nodes) of a DAG given edges (i, k) meaning i is a prerequisite of k; also joins"""
    succ = collections.defaultdict(set); pred = collections.defaultdict(set)
    for i, k in edges: succ[i].add(k); pred[k].add(i)
    memo = {}
    def lp(n, seen=()):
        if n in seen: return 1
        if n in memo: return memo[n]
        memo[n] = 1 + max([lp(s, seen + (n,)) for s in succ[n]] or [0])
        return memo[n]
    depth = max([lp(n) for n in ids] or [0])
    joins = [n for n in ids if len(pred[n]) >= 2]
    return depth, joins


def connected(ids, edges):
    adj = collections.defaultdict(set)
    for i, k in edges: adj[i].add(k); adj[k].add(i)
    if not ids: return False
    seen, st = set(), [ids[0]]
    while st:
        n = st.pop()
        if n in seen: continue
        seen.add(n); st.extend(adj[n])
    return seen >= set(ids)


def has_cycle(ids, edges):
    succ = collections.defaultdict(set)
    for i, k in edges: succ[i].add(k)
    color = {}
    def dfs(n):
        color[n] = 1
        for s in succ[n]:
            if color.get(s) == 1: return True
            if s not in color and dfs(s): return True
        color[n] = 2
        return False
    return any(n not in color and dfs(n) for n in ids)


def step_units(chain):
    return {s['id']: list(s['units']) for s in chain['steps']}


def sel_for(chain, step_ids):
    return {u for s in chain['steps'] if s['id'] in step_ids for u in s['units']}


FLOW_REQUIREMENT = ('requires >= 4 connected sub-tasks in total, with either a longest path of >= 4 '
                    'or a longest path of >= 3 and a sub-task joining >= 2 prerequisites')


def flow_shape(nodes, edges):
    """v3 materialize.flow_shape: >= 4 connected sub-tasks and (longest path >= 4, or longest path >= 3 with a join of >= 2 prerequisites)"""
    nodes = list(nodes); edges = set(edges)
    memo = {}
    def lp(n, stack=()):
        if n in stack: return 0
        if n not in memo: memo[n] = 1 + max([lp(a, stack + (n,)) for (a, b) in edges if b == n] or [0])
        return memo[n]
    depth = max([lp(n) for n in nodes] or [0])
    joins = sorted(n for n in nodes if len({a for (a, b) in edges if b == n}) >= 2)
    adj = {n: set() for n in nodes}
    for a, b in edges:
        if a in adj and b in adj: adj[a].add(b); adj[b].add(a)
    seen, stack = set(), nodes[:1]
    while stack:
        x = stack.pop()
        if x in seen: continue
        seen.add(x); stack += list(adj[x] - seen)
    connected = len(seen) == len(nodes)
    ok = len(nodes) >= 4 and connected and (depth >= 4 or (depth >= 3 and bool(joins)))
    return ok, 'depth %d, joins %s, connected %s, %d sub-tasks' % (depth, joins or 'none', connected, len(nodes)), depth


def unit_edges(task):
    """strong precise-or-heuristic def-use edges between units: list of (from, to, edge)"""
    return [(e['from'], e['to'], e) for e in task.static['edges'] if e.get('strong') and not e.get('import_only')]
