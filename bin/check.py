#!/usr/bin/env python3
"""check.py <workdir> [--quick] [--json out] [--jobs N] [--rounds N]

Host verification of a polyglot task: the checks of v3 check.py (rules in prompts/checks.md), made language-neutral.  --quick runs one base
and one reference round plus the static checks; the full mode adds the flow-graph, mutation, pin and stub experiments.  Output starts with
FAILURES (each line: check name, what failed, how to fix).

Where a language mechanically needs something else than v3's TypeScript loader:
  * removing a sub-task: TypeScript, JavaScript and Python take its hunks out (v3); Go and Rust, where a missing name stops the build, keep its
    declarations and stub the bodies of the functions it adds (hollow.py, with compile-guided repair); a hollowed variant that does not build
    yields no evidence.  Rust prefix/removal variants stub code that a missing sub-task would have adapted (repair_coupled).
  * a variant whose production build fails in Go or Rust is a load error (excluded where v3 excludes load errors).
  * Go/Rust test units that call a new API do not compile on the base; that counts as failing only when every missing name is in backticks."""
import argparse, json, os, re, sys, time, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C
SOFT_GATES = {'statement_mood', 'statement_names_few', 'statement_numbers_tested', 'statement_names_tested', 'new_entries_needed',
              'new_module_paths_stated', 'order_stated', 'nullish_stated', 'call_order_stated', 'def_use_shape', 'flow_shape', 'step_substance',
              'prereqs_proven', 'statement_value_in_base', 'statement_evidence', 'expected_values_stated', 'public_what_plain', 'standards_names',
              'e2e_covers_all', 'statement_transcription', 'shared_clause_tested', 'changed_signatures_stated', 'input_keys_stated'}


def default_jobs():
    if os.environ.get('PG_CHECK_JOBS'):
        return max(1, int(os.environ['PG_CHECK_JOBS']))
    # Each job may use a 16 GB container, so stay within half of available RAM when the check starts
    cpu = max(1, min(16, (os.cpu_count() or 2) // 4))
    try:
        avail = int(re.search(r'MemAvailable:\s+(\d+)', open('/proc/meminfo').read()).group(1)) / 2**20
        return max(1, min(cpu, int(avail / 2 // 16)))
    except Exception:
        return min(cpu, 8)
import gates as GT
import hollow as HL

COMPILED = ('go', 'rs')
STMT = {
    'go': {'expression_statement', 'assignment_statement', 'short_var_declaration', 'return_statement', 'if_statement', 'for_statement',
           'inc_dec_statement', 'defer_statement', 'go_statement', 'var_declaration', 'break_statement', 'continue_statement', 'send_statement',
           'expression_switch_statement', 'type_switch_statement'},
    'ts': {'expression_statement', 'lexical_declaration', 'variable_declaration', 'return_statement', 'if_statement', 'for_statement',
           'for_in_statement', 'while_statement', 'throw_statement', 'switch_statement', 'break_statement', 'continue_statement'},
    'py': {'expression_statement', 'return_statement', 'if_statement', 'for_statement', 'while_statement', 'raise_statement', 'assert_statement',
           'delete_statement', 'with_statement', 'continue_statement', 'break_statement'},
    'rs': {'expression_statement', 'let_declaration'},
}
STMT['js'] = STMT['ts']
FUNC = {
    'go': {'function_declaration', 'method_declaration', 'func_literal'},
    'ts': {'function_declaration', 'method_definition', 'arrow_function', 'function_expression', 'function', 'generator_function_declaration'},
    'py': {'function_definition'},
    'rs': {'function_item', 'closure_expression'},
}
FUNC['js'] = FUNC['ts']
LITERAL_T = {'number', 'string', 'template_string', 'true', 'false', 'null', 'integer', 'float', 'interpreted_string_literal', 'raw_string_literal',
             'int_literal', 'float_literal', 'string_literal', 'integer_literal', 'boolean_literal', 'none', 'char_literal', 'rune_literal'}


def parse(task, path, text):
    src = text.encode('utf8', 'replace')
    lang = (C.lang_of_path(path) or C.LONG[task.lang]) if task.lang in ('ts', 'js') else C.LONG[task.lang]
    return src, C.tsdefs.parser(lang, path).parse(src)


def walk(node, anc=()):
    yield node, anc
    for c in node.children:
        yield from walk(c, anc + (node,))


def free_spans(task, chain, files):
    """{path: [(row_lo, row_hi)]} functions listed under free_choices"""
    out = {}
    for fc in chain.get('free_choices') or []:
        fpath, _, fname = (fc if isinstance(fc, str) else str((fc or {}).get('function', ''))).partition('::')
        txt = files.get(fpath)
        if not txt or not fname: continue
        for f in GT.functions(task.lang, fpath, txt):
            if f['qual'] == fname or f['name'] == fname.split('.')[-1]:
                out.setdefault(fpath, []).append((f['r0'], f['r1']))
    return out


def _single_literal_decl(lang, n, src):
    """name of a declaration statement that binds one name to a literal, else None"""
    t = n.type
    nm = val = None
    if lang in ('ts', 'js') and t in ('lexical_declaration', 'variable_declaration'):
        ds = [c for c in n.named_children if c.type == 'variable_declarator']
        if len(ds) == 1: nm, val = ds[0].child_by_field_name('name'), ds[0].child_by_field_name('value')
    elif lang == 'rs' and t == 'let_declaration':
        nm, val = n.child_by_field_name('pattern'), n.child_by_field_name('value')
    elif lang == 'go' and t in ('short_var_declaration', 'var_declaration'):
        l, r = n.child_by_field_name('left'), n.child_by_field_name('right')
        if l is not None and r is not None and len(l.named_children) == 1 and len(r.named_children) == 1: nm, val = l.named_children[0], r.named_children[0]
    elif lang == 'py' and t == 'expression_statement' and n.named_children and n.named_children[0].type == 'assignment':
        a = n.named_children[0]; nm, val = a.child_by_field_name('left'), a.child_by_field_name('right')
    if nm is None or val is None or nm.type != 'identifier': return None
    if val.type == 'unary_expression' and all(c.type in LITERAL_T for c in val.named_children): return GT._t(nm, src)
    return GT._t(nm, src) if val.type in LITERAL_T else None


REP_UNSPEC = []   # mutation candidates left out as `unspecified` (filled by mutant_candidates)
REP_UNSPEC_AMBIG = []   # `unspecified` entries that name several lines and so exempt none
REP_LOGGING = []   # mutation candidates left out as diagnostic logging (11-26)
# 11-26: a statement that only writes a diagnostic log record is an equivalent mutant for grading: deleting it changes no result a
# caller sees. statemachine575s: the PR's sync.py changes were mostly logger.debug lines, mutation_kill marked the file weak, and the
# author kept an unfair test on a DEBUG record through four repairs. Console output and exiting calls (log.Fatal, panics) stay in.
LOG_STMT = {
    'py': r'(?:(?:self|cls)\.)?_?(?:log|logger|logging|LOG|LOGGER|_logger)\.(?:debug|info|warning|warn|error|exception|critical|log)\s*\(',
    'ts': r'(?:this\.)?_?(?:log|logger|LOG|LOGGER)\.(?:debug|trace|info|warn|warning|error|verbose|log)\s*\(',
    'go': r'(?:log|slog|logger|l|s\.log|s\.logger)\.(?:Debug|Info|Warn|Error|Trace|Print|Printf|Println|Debugf|Infof|Warnf|Errorf|Tracef)\s*\(',
    'rs': r'(?:log::|tracing::)?(?:debug|trace|info|warn|error)!\s*[\(\{\[]',
}
LOG_STMT['js'] = LOG_STMT['ts']


def mutant_candidates(task, chain, files, added):
    """single statement deletions inside the reference's added lines (the language-neutral form of v3's single-line deletions).
    v3 exclusions that apply: free-choice functions, a literal constant nothing else in the reference reads (an equivalent mutant).
    -> {path: [(row, desc, new_text)]} in file order"""
    fs = free_spans(task, chain, files)
    REP_LOGGING.clear()
    added_text = '\n'.join('\n'.join(t.split('\n')[r - 1] for r in sorted(added.get(p, ())) if 0 < r <= t.count('\n') + 1)
                           for p, t in files.items() if t is not None and p in added)
    cands = collections.OrderedDict()
    for p, txt in sorted(files.items()):
        if txt is None or p not in added or not p.endswith(C.code_ext(task.lang)) or GT.TEST_PATH_RE.search(p): continue
        try: src, tree = parse(task, p, txt)
        except Exception: continue
        for n, anc in walk(tree.root_node):
            if n.type not in STMT[task.lang]: continue
            if not any(a.type in FUNC[task.lang] for a in anc): continue
            r0, r1 = n.start_point[0] + 1, n.end_point[0] + 1
            if r1 - r0 > 7 or not all(r in added[p] for r in range(r0, r1 + 1)): continue
            if any(a <= r0 and r1 <= b for a, b in fs.get(p, [])): continue
            par = n.parent
            if task.lang == 'go' and par is not None and par.type in ('for_clause', 'for_statement') and n.type != 'for_statement' and not GT._same(par.child_by_field_name('body'), n):
                continue
            body = src[n.start_byte:n.end_byte].decode('utf8', 'replace').strip()
            if LOG_STMT.get(task.lang) and re.match(LOG_STMT[task.lang], body):
                REP_LOGGING.append('%s:%d' % (p, r0)); continue
            nm = _single_literal_decl(task.lang, n, src)
            if nm and len(re.findall(r'(?<![\w$])%s(?![\w$])' % re.escape(nm), added_text)) <= 1: continue
            rep = b'pass' if task.lang == 'py' else b''
            new = (src[:n.start_byte] + rep + src[n.end_byte:]).decode('utf8', 'replace')
            cands.setdefault(p, []).append((r0, '%s:%d %s' % (p, r0, src[n.start_byte:n.end_byte].decode('utf8', 'replace').split('\n')[0][:80]), new))
    for p in cands: cands[p].sort(key=lambda x: x[0])
    # 11-25: lines CHAIN.json lists under `unspecified` (an effect problem.md, the base and the domain leave open) leave the sample,
    # at most a quarter of each file's candidates; the review audits every entry. Without it the 60% floor pushes authors to test
    # behaviour no statement supports (gogit1731l re-added nil-channel and panic tests the review had found unfair).
    us = []
    for x in chain.get('unspecified') or []:
        path, _, frag = str((x or {}).get('line', '') if isinstance(x, dict) else x).partition(':')
        if path and frag.strip(): us.append((path.strip(), frag.strip()))
    REP_UNSPEC.clear(); REP_UNSPEC_AMBIG.clear()
    for p in list(cands):
        lst, cap = cands[p], len(cands[p]) // 4
        # 11-26: an entry names one line, by its line number (`path:123`) or by text that matches one candidate line of that file;
        # an entry matching several lines exempts none (gogit1731l: `if err != nil {` also hid truncation checks problem.md fixes)
        hit = []
        for up, fr in us:
            if up != p: continue
            num = re.match(r'(\d+)\b', fr)
            m = [c for c in lst if c[0] == int(num.group(1))] if num else [c for c in lst if fr in c[1].split(' ', 1)[-1]]
            if len(m) == 1 and m[0] not in hit: hit.append(m[0])
            elif len(m) > 1: REP_UNSPEC_AMBIG.append('%s:%s matches %d lines' % (up, fr[:60], len(m)))
        hit = hit[:cap]
        if hit:
            REP_UNSPEC.extend(c[1] for c in hit)
            cands[p] = [c for c in lst if c not in hit]
    return cands


# ------------------------------------------------------------------------------------------------ literal pins (v3 check.py)
NUM_RE = re.compile(r'(?<![\w.$])(\d+)(?![\w.])')
DECL_RE = {
    'ts': r'\s*(?:(?:export|public|private|protected|static|readonly|const|declare)\s+)+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*([^;]*)',
    'go': r'\s*const\s+([A-Za-z_]\w*)\s*(?:[\w.\[\]*]+\s*)?=\s*([^;]*)',
    'rs': r'\s*(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+(?:mut\s+)?([A-Za-z_]\w*)\s*:[^=]+=\s*([^;]*)',
    'py': r'\s*([A-Z_][A-Z0-9_]*)\s*(?::[^=]+)?=\s*(.*)',
}
DECL_RE['js'] = DECL_RE['ts']
CONST_GREP = {'ts': r'\b(static|const|readonly)\b[^=;]*=[^=]', 'go': r'\bconst\b[^=]*=[^=]', 'rs': r'\b(const|static)\b[^=;]*=[^=]',
              'py': r'^\s*[A-Z_][A-Z0-9_]*\s*(:[^=]*)?=[^=]'}
CONST_GREP['js'] = CONST_GREP['ts']
# a line that computes in floating point (v3: Math.*, a float literal or an exponent)
FLOAT_RE = {'ts': r'\bMath\.', 'js': r'\bMath\.', 'py': r'\bmath\.', 'go': r'\bmath\.', 'rs': r'\bf(?:32|64)::|\.(?:powi|powf|sqrt|exp|ln|log10|sin|cos|tan|atan2|hypot)\('}


def _code_line(lang, l):
    """v3 pin_vals: the line without comments and string literals; None for a comment line"""
    if lang == 'py':
        if re.match(r'\s*#', l): return None
        l = re.sub(r'\s#.*$', '', l)
        return re.sub(r'([\'"]).*?\1', '', l)
    if re.match(r'\s*(//|\*|/\*)', l): return None
    l = re.sub(r'\s//.*$', '', re.sub(r'/\*.*?\*/', ' ', l))
    if lang in COMPILED: return re.sub(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)\'', '', l)
    return re.sub(r'([\'"`]).*?\1', '', l)


class LiteralPins:
    def __init__(self, task, ptext, ttext):
        self.task, self.lang, self.ptext, self.ttext = task, task.lang, ptext, ttext
        self.decl_re = re.compile(DECL_RE[self.lang])
        self.base_consts = {}
        for bl in GT.repo_grep(task, ['-h', '-E', CONST_GREP[self.lang], 'HEAD', '--'] + GT._code_globs(self.lang)).stdout.decode('utf8', 'replace').splitlines():
            m = self.decl_re.match(re.sub(r'/\*.*?\*/', ' ', bl))
            if m: self.base_consts.setdefault(m.group(1), set()).update(NUM_RE.findall(m.group(2)))
        self.dir_vals, self.dir_exprs, self.formula_exempt = {}, {}, set()

    def defined_near(self, f):
        """values the base holds near file f: literal constant definitions in its directory, numeric table rows in its feature directory"""
        parts = (f or '').split('/')[:-1]
        d1, d2 = '/'.join(parts), '/'.join(parts[:-1]) if len(parts) >= 2 else '/'.join(parts)
        if (d1, d2) not in self.dir_vals:
            vs = set()
            for bl in GT.repo_grep(self.task, ['-h', '-E', CONST_GREP[self.lang], 'HEAD', '--', d1 or '.']).stdout.decode('utf8', 'replace').splitlines():
                m = self.decl_re.match(re.sub(r'/\*.*?\*/', ' ', bl))
                if m and not re.search(r'["\'`]|\bnew\b|=>', m.group(2)): vs.update(NUM_RE.findall(m.group(2)))
            for bl in GT.repo_grep(self.task, ['-h', '-E', r'[0-9]+\s*,\s*[0-9]+\s*,\s*[0-9]+\s*,\s*[0-9]+', 'HEAD', '--', d2 or '.']).stdout.decode('utf8', 'replace').splitlines():
                tail = re.split(r'[=(\[{]', bl)[-1]
                if not re.fullmatch(r'[\d\s,\-\])};]*', tail) or len(NUM_RE.findall(tail)) < 4: continue
                vs.update(NUM_RE.findall(tail))
            self.dir_vals[(d1, d2)] = vs
        return self.dir_vals[(d1, d2)]

    def norm_expr(self, x):
        cm = r'#.*$' if self.lang == 'py' else r'/\*.*?\*/|//.*$'
        return re.sub(r'\s+', '', re.sub(cm, '', x)).rstrip(';,')

    def copied_from_base(self, f, body):
        parts = (f or '').split('/')[:-1]
        d2 = '/'.join(parts[:-1]) if len(parts) >= 2 else '/'.join(parts)
        if d2 not in self.dir_exprs:
            ex = set()
            for bl in GT.repo_grep(self.task, ['-h', '-E', '[0-9]', 'HEAD', '--', d2 or '.']).stdout.decode('utf8', 'replace').splitlines():
                e = self.norm_expr(bl.split('=', 1)[1] if re.search(r'[^=!<>]=[^=>]', bl) else bl)
                if len(e) >= 8 and re.search(r'\d', e): ex.add(e)
            self.dir_exprs[d2] = ex
        e = self.norm_expr(body.split('=', 1)[1] if re.search(r'[^=!<>]=[^=>]', body) else body)
        return len(e) >= 8 and e in self.dir_exprs[d2]

    def pin_vals(self, path, l):
        """integer literals of an added line that the experiment may change (v3 check.py pin_vals, all exemptions)"""
        body = _code_line(self.lang, l)
        if body is None: return set()
        vs = {v for v in NUM_RE.findall(body) if int(v) >= 2}
        bitwise = re.search(r'[&|^~]|<<|>>', body) is not None

        def bit_structure(v):
            n = int(v)
            if n >= 65536 and n & (n - 1) == 0: return True
            if bitwise and n >= 255 and (n & (n + 1) == 0 or any(n == 0xFF << s for s in range(8, 57, 8))): return True
            return False
        vs = {v for v in vs if not bit_structure(v)}
        if re.search(r'(?i)iter|maxloop|max_?rounds', body): return set()
        if re.search(FLOAT_RE[self.lang] + r'|(?<![\w.])\d+\.\d+|\d[eE][-+]?\d', body): self.formula_exempt.update(vs); return set()
        if re.search(r'[*/]', body):
            units = vs & {'24', '60', '100', '180', '360', '1000', '1440', '3600', '86400'}
            self.formula_exempt.update(units); vs = vs - units
        cm = r'\s#.*$' if self.lang == 'py' else r'\s//.*$'
        if vs and self.copied_from_base(path, re.sub(cm, '', l)): return set()
        m = self.decl_re.match(body)
        if m: return vs - (self.base_consts.get(m.group(1), set()) & set(NUM_RE.findall(m.group(2))))
        return vs - self.defined_near(path)

    def variants(self, files, added):
        """-> (values, [(name, files)]) the three global variants all->2, all->half, all->2v+3"""
        pin_at = {}
        for p, txt in sorted(files.items()):
            if txt is None or p not in added or GT.TEST_PATH_RE.search(p): continue
            lines = txt.split('\n')
            for r in sorted(added[p]):
                if 0 < r <= len(lines): pin_at[(p, r)] = self.pin_vals(p, lines[r - 1])
        vals = sorted({v for vs in pin_at.values() for v in vs if not re.search(r'\b%s\b' % v, self.ptext + self.ttext)}, key=int)
        self.places = sorted((p, r, v) for (p, r), vs in pin_at.items() for v in vs if v in vals)      # message detail only
        out = []
        if vals:
            alt = re.compile(r'(?<![\w.$])(%s)(?![\w.])' % '|'.join(vals))
            for name, f0 in (('all->2', lambda v: '2'), ('all->half', lambda v: str(max(2, int(v) // 2))), ('all->2v+3', lambda v: str(2 * int(v) + 3))):
                nf = dict(files)
                for p in {p for (p, r), vs in pin_at.items() if vs}:
                    lines = files[p].split('\n')
                    for r in range(1, len(lines) + 1):
                        vs = pin_at.get((p, r))
                        if vs: lines[r - 1] = alt.sub(lambda m, vs=vs: f0(m.group(1)) if m.group(1) in vs else m.group(0), lines[r - 1])
                    nf[p] = '\n'.join(lines)
                out.append((name, nf))
        return vals, out


# ------------------------------------------------------------------------------------------------ text pins (v3 check.py)
PROSE_RE = re.compile(r"(['\"])((?=[^'\"\n]*[A-Za-z]{3})[^'\"\n]{6,120}?)([:.]?)\1")
# language adaptation (JS typed-function dispatch signatures, LESSONS row 48): comma/pipe lists of identifiers are not prose
SIG_LIST_RE = re.compile(r"\s*[A-Za-z_$][\w$.<>\[\]]*(?:\s*[,|]\s*[A-Za-z_$][\w$.<>\[\]]*)+\s*")


PY_STMT_KW = re.compile(r'(return|raise|if|elif|else|for|while|try|except|finally|with|def|class|from|import|yield|await|lambda|del|pass|break|continue|assert|async)\b')


def py_code_fragment(body):
    """language adaptation (code-generating Python libraries, LESSONS row 54): a literal that is a piece of Python source
    ('if value is not None:', 'return cls(**kwargs)', 'raise InvalidFieldValue(', 'cls.{name} = {{}}') is code the product
    assembles and executes, not prose. Test: with f-string fields replaced by a name and {{ }} unescaped, the text or a
    minimally completed form of it compiles inside a function, and it shows code (a bracket, operator or punctuation
    character, or a leading statement keyword) -- word phrases such as 'not found' or 'field is required' stay prose."""
    s = re.sub(r'(?<!\{)\{(?!\{)[^{}]+\}(?!\})', 'x', body).replace('{{', '{').replace('}}', '}').strip()
    if not re.search(r'[A-Za-z]{3}', s): return True     # only f-string fields and punctuation: no prose to reword
    if not (re.search(r'[()\[\]{}=.:,*+\-<>%@!]', s) or PY_STMT_KW.match(s) or re.search(r'\bif\b.*\belse\b', s)): return False
    forms = [s, s + ' pass', s + '\n  pass', s + ')', s + '))', s + ']', s + '])', s + '}', s + '})', s + '): pass', 'x ' + s, 'x' + s, 'f(x' + s + ')',
             'raise x ' + s, 'raise f(x, ' + s, '[x ' + s, '[x ' + s + ']', '([x ' + s, '({x: ' + s, '([{x: x ' + s, '{x: x ' + s, '({x: x ' + s, '[{x: x ' + s + ']', '{x: x ' + s + '}',
             'try: pass\n' + s, 'try: pass\n' + s + ' pass']
    for f in forms:
        try:
            compile('async def _f():\n' + '\n'.join(' ' + l for l in f.split('\n')), '<lit>', 'exec')
            return True
        except (SyntaxError, ValueError):
            continue
    return False


JS_STMT_KW = re.compile(r'^\s*(?:try|catch|finally|return|const|let|var|function|if|else|for|while|switch|case|export|import|throw|await|async|class|new|yield|module\.exports|exports\.)\b')


def js_code_fragment(body):
    """12-05 (happydom1705w): the JS/TS counterpart of py_code_fragment -- a literal that is a piece of JavaScript the product assembles
    ('try {\\n', '$happy_dom.exports.default = ', '});\\n') is code, not prose: it starts with a statement keyword or a member assignment, or it
    is mostly punctuation, and it holds no run of three plain words."""
    s = re.sub(r'\$\{[^}]*\}', 'x', body).strip()
    if not re.search(r'[A-Za-z]{3}', s): return True
    if re.search(r'\b[A-Za-z]{2,}\s+[A-Za-z]{2,}\s+[A-Za-z]{2,}\b', re.sub(r'^\s*\w+', '', s)) and not JS_STMT_KW.match(s): return False
    if JS_STMT_KW.match(s) and re.search(r'[{}();=]', s): return True
    if re.match(r'^[\w$.\[\]\'"]+\s*=\s*$', s) or re.search(r'[{};]\s*$', s) and re.search(r'[(){};=]', s) and len(re.findall(r'[A-Za-z]+', s)) <= 4: return True
    return False


FMT_FIELD_RE = re.compile(r'%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdifrxXeEgGcvqTt%]|\$\{[^}]*\}|\{[^{}]*\}')


def format_stated(body, ptext_lower):
    """a format string ('%s macrostep %d: event=%s', f'{name} moved', `${a} of ${b}`) counts as stated when problem.md gives
    its shape with placeholders ('[<machine class>] macrostep <n>: event=<event name>'): every piece between the fields
    that carries a word appears in problem.md (LESSONS row 59; v3 compares the literal verbatim)"""
    if not FMT_FIELD_RE.search(body): return False
    pieces = [x.strip().lower() for x in FMT_FIELD_RE.split(body)]
    words = [x for x in pieces if re.search(r'[A-Za-z]{3}', x)]
    return bool(words) and all(x in ptext_lower for x in words)


def reword_text(src, sub, quotes):
    """Reword the prose-looking string literals of src, one whole literal at a time (code between two literals is never rewritten)"""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c not in quotes:
            out.append(c); i += 1; continue
        j = i + 1
        while j < n:
            if src[j] == '\\': j += 2; continue
            if src[j] == '\n': j = -1; break
            if src[j] == c: break
            j += 1
        if j < 0 or j >= n:
            out.append(c); i += 1; continue
        lit = src[i:j + 1]
        m = PROSE_RE.fullmatch(lit)
        if m and SIG_LIST_RE.fullmatch(m.group(2)):   # a list of type or identifier names ('Matrix, Index', 'A | B') is code, not prose
            m = None
        out.append(sub(m) if m else lit)
        i = j + 1
    return ''.join(out)


def text_variant(task, files, paths, ptext, ttext, added=None):
    """one variant: the prose strings on the reference's added lines that problem.md does not quote and the tests do not supply get ' (see above)'"""
    quotes = '"' if task.lang in COMPILED else '\'"'
    pl = ptext.lower()
    n_changed = [0]

    def sub(m):
        body = m.group(2)
        if ' ' not in body and not m.group(3): return m.group(0)
        if body.lower() in pl or body in ttext: return m.group(0)
        if format_stated(body + m.group(3), pl): return m.group(0)
        if re.match(r'\[object\b', body) or body in ('Invalid Date',): return m.group(0)
        if task.lang == 'py' and py_code_fragment(body + m.group(3)): return m.group(0)
        if task.lang in ('js', 'ts') and js_code_fragment(body.encode().decode('unicode_escape') if '\\' in body else body): return m.group(0)
        n_changed[0] += 1
        return m.group(1) + body + ' (see above)' + m.group(3) + m.group(1)
    nf = dict(files)
    for p in paths:
        if files.get(p) is None or GT.TEST_PATH_RE.search(p): continue
        if added is not None:
            rows = added.get(p) or set()
            if not rows: continue
            lines = files[p].split('\n')
            for r in sorted(rows):
                if 0 < r <= len(lines):
                    lines[r - 1] = reword_text(lines[r - 1], sub, quotes)
            nf[p] = '\n'.join(lines)
        else:
            nf[p] = reword_text(files[p], sub, quotes)
    return nf, n_changed[0]


def missing_symbols(msg):
    names = set()
    for rx in [r'undefined: (?:\w+\.)?(\w+)', r'has no field or method (\w+)', r'unknown field (\w+) in struct literal',
               r'no required module provides package ([^\s;:]+)', r'package (\S+) is not in std',
               r'cannot find package "([^"]+)"', r'could not import ([^\s(]+)', r'not exported by[^\n]*?[\'"](\w+)', r'Module [\'"]([^\'"]+)[\'"] has no exported member [\'"](\w+)',
               r'unresolved import [`\']?([\w:]+)', r'cannot find (?:function|value|type|struct|macro) `?(\w+)',
               r'no method named [`\'](\w+)[`\'] found', r'no function or associated item named [`\'](\w+)[`\'] found',
               r'has no field named [`\'](\w+)[`\']', r'no field [`\'](\w+)[`\'] on type']:
        for m in re.finditer(rx, msg):
            names |= {g.split('/')[-1].split('::')[-1] for g in m.groups() if g}
            if '/' in (m.group(1) or ''): names.add(m.group(1).split('/')[-1])
    return names


# 11-26 two-session authoring (user): the author decides requirements, bases, the interface list `public` and the tests; a separate session
# that sees only the goal, `public` and the `statement` requirements writes problem.md.  The author checks against the statement that session
# will write: problem.md as it stands, plus each `public` entry and each `statement` requirement that problem.md does not hold yet.
DRAFT_SKIP = {'statement', 'statement_mood'}


def _norm(x):
    return re.sub(r'\s+', ' ', x or '').strip().lower()


def draft_statement(chain, ptext):
    """-> (draft text, ids of statement requirements problem.md does not hold yet); fills those bases in memory"""
    pn, lines, pend = _norm(ptext), [], []
    for p in chain.get('public') or []:
        if not isinstance(p, dict) or not str(p.get('name') or '').strip(): continue
        if '`%s`' % p['name'].strip() in ptext: continue
        lines.append('- `%s`%s: %s' % (p['name'].strip(), (' in `%s`' % p['module'].strip()) if str(p.get('module') or '').strip() else '', str(p.get('what') or '').strip()))
    for r in [r for s in chain.get('steps') or [] for r in s.get('requirements') or []] + list(chain.get('e2e') or []):
        if not isinstance(r, dict): continue
        kind, _, val = str(r.get('basis') or '').strip().partition(':')
        if kind.strip() != 'statement' or (val.strip() and _norm(val) in pn): continue
        t = str(r.get('text') or '').strip()
        if t:
            lines.append(t); r['basis'] = 'statement: ' + t; pend.append(r.get('id'))
    return (ptext.rstrip() + '\n\n' + '\n'.join(lines) + '\n') if lines else ptext, pend


def chain_shape_errors(chain):
    """CHAIN.json shape as author.md step 5 and 7 give it; each error says what to write instead"""
    err = []
    req = 'an object {"id": ..., "text": ..., "basis": ...}'
    if not isinstance(chain, dict): return ['CHAIN.json must be one JSON object']
    steps = chain.get('steps')
    if not isinstance(steps, list) or not steps: return ['"steps" must be a non-empty list of sub-task objects']
    for i, s in enumerate(steps):
        if not isinstance(s, dict) or not isinstance(s.get('id'), str):
            err.append('steps[%d] must be an object with "id", "title", "units", "depends_on", "entry", "requirements"' % i); continue
        if not isinstance(s.get('units', []), list) or not all(isinstance(u, str) for u in s.get('units', [])):
            err.append('%s: "units" must be a list of unit ids ("U003")' % s['id'])
        if not isinstance(s.get('depends_on', []), list):
            err.append('%s: "depends_on" must be a list of sub-task ids' % s['id'])
        if not isinstance(s.get('reached_through', []), list) or not all(isinstance(x, str) for x in s.get('reached_through') or []):
            err.append('%s: "reached_through" must be a list of sub-task ids' % s['id'])
        for j, r in enumerate(s.get('requirements') or []):
            if not (isinstance(r, dict) and isinstance(r.get('id'), str)):
                err.append('%s.requirements[%d] must be %s' % (s['id'], j, req))
    for key, need in (('public', ('name', 'what')), ('standards', ('document', 'names'))):
        v = chain.get(key) or []
        if not isinstance(v, list) or not all(isinstance(x, dict) and all(x.get(k) for k in need) for x in v):
            err.append('"%s" must be a list of objects with %s' % (key, ', '.join('"%s"' % k for k in need)))
        elif key == 'standards' and not all(isinstance(x['names'], list) and all(isinstance(n, str) for n in x['names']) for x in v):
            err.append('"standards"[].names must be a list of strings')
    for key in ('e2e', 'keep'):
        v = chain.get(key) or []
        if not isinstance(v, list):
            err.append('"%s" must be a list of requirement objects' % key); continue
        for j, r in enumerate(v):
            if not (isinstance(r, dict) and isinstance(r.get('id'), str)):
                err.append('%s[%d] must be %s, found %s' % (key, j, req, type(r).__name__))
    for key in ('free_choices', 'remainder', 'unspecified'):
        v = chain.get(key) or []
        if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
            err.append('"%s" must be a list of objects' % key)
    return err


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('workdir'); ap.add_argument('--quick', action='store_true'); ap.add_argument('--json')
    ap.add_argument('--jobs', type=int, default=int(os.environ.get('PG_JOBS') or default_jobs())); ap.add_argument('--rounds', type=int, default=2)   # 12-04: 2 rounds checks determinism while cutting base/gold container cost by 33%
    ap.add_argument('--observe', action='store_true', help='run the non-gate per-unit observation experiment (skipped by default since 12-04)')
    ap.add_argument('--no-observe', action='store_true', help='legacy no-op (observation is skipped by default unless --observe is passed)')
    ap.add_argument('--no-mut', action='store_true', help='skip mutation_kill and stub_kill (used on post-lock repair rounds before independent review)')
    ap.add_argument('--draft', action='store_true', help='11-26 two-session authoring: check against the statement built from CHAIN.json')
    a = ap.parse_args()
    t_start = time.time()
    task = C.Task(a.workdir)
    lang = task.lang
    chain = task.chain()
    CK, WHY, REP = collections.OrderedDict(), {}, {'task': os.path.basename(task.W), 'mode': ('draft ' if a.draft else '') + ('quick' if a.quick else 'full'), 'lang': lang}

    def REPRO(vs):
        """11-30: the command that reruns the variant behind a failure, with full test messages and build diagnostics (gogit1731v's author spent
        up to 43% of its tool calls rebuilding these variants by hand and reading the kit's bytecode)"""
        vs = [v for v in vs if v][:3]
        # the author's command: the host's own check runs from bin/, but the author reaches the kit only as authorkit/run
        kit = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        run = next((os.path.join(k, 'run') for k in (os.path.join(kit, 'authorkit'), kit) if os.path.exists(os.path.join(k, 'run'))),
                   os.path.join(kit, 'bin', 'run_tree.py'))
        return (' -- reproduce: %s' % '; '.join('`%s %s --variant %s`' % (run, task.W, v) for v in vs)) if vs else ''

    def ck(name, ok, why=''):
        CK[name] = bool(ok)
        if not ok: WHY[name] = why
        elif name in WHY: del WHY[name]
        return ok

    if chain is None:
        print('FAILURES\n- chain: repo/CHAIN.json missing'); return 1
    # the base is the single commit prep made; work stays uncommitted, or a commit would silently become part of what the solver starts from
    nc = C.sh(['git', '-C', task.repo, 'rev-list', '--count', 'HEAD']).stdout.strip()
    if nc != '1':
        print('FAILURES\n- base_unchanged: the task repository has %s commits; the base is the single commit "base" and all work stays uncommitted. '
              'Run `git reset --soft $(git rev-list --max-parents=0 HEAD)` to keep your changes in the working tree, then rerun' % nc); return 1
    bad = chain_shape_errors(chain)
    if bad:     # a malformed CHAIN.json is a failure line the author can act on, not a crash (just3247p, 11-12: `e2e` as strings)
        print('FAILURES\n' + '\n'.join('- chain_shape: ' + b for b in bad[:12])); return 1
    steps = chain['steps']; sids = [s['id'] for s in steps]
    anc = C.closure(steps)
    # 11-25: tests drive a sub-task from the existing caller above it even when a later sub-task adds the call into its code (the wiring); such a
    # sub-task lists that later sub-task under reached_through, and its prefix variant includes it (and the wiring sub-task's prerequisites)
    rt = {s['id']: [x for x in (s.get('reached_through') or []) if x in sids and x != s['id']] for s in steps}
    reach = {}
    for s in steps:
        r = set(anc[s['id']])
        for j in rt[s['id']]: r |= {j} | anc.get(j, set())
        r.discard(s['id']); reach[s['id']] = r
    REP['reached_through'] = {k: v for k, v in rt.items() if v}
    sel_all = {u for s in steps for u in s['units'] if u in task.units}
    ptext = task.ptext()
    if a.draft:
        ptext, pend = draft_statement(chain, ptext)
        REP['draft_pending'] = pend
    GT.add_standards(task, chain)
    ofiles = task.overlay_files()
    bfiles = C.bench_files(task, ofiles)
    ttexts = {f: open(os.path.join(task.repo, f), errors='replace').read() for f in bfiles}
    ttext = '\n'.join(ttexts.values())
    gold_files, gold_added = C.apply_units(task, sel_all)
    # -- materialized
    diff = []
    for p, txt in gold_files.items():
        fp = os.path.join(task.repo, p)
        cur = open(fp).read() if os.path.exists(fp) else None
        if cur != txt: diff.append(p)
    ck('materialized', not diff, 'production files differ from the selected hunks: %s; rerun materialize and edit only tests, problem.md and CHAIN.json' % diff[:5])
    g = GT.G(task, chain, steps, ptext, ttexts, gold_files, gold_added, sel_all)
    fspans = free_spans(task, chain, gold_files)
    REP['free_choices'] = [{'function': (fc if isinstance(fc, str) else fc.get('function')), 'why': (None if isinstance(fc, str) else fc.get('why')),
                            'found': str(fc if isinstance(fc, str) else fc.get('function', '')).partition('::')[0] in fspans} for fc in chain.get('free_choices') or []]
    trees = C.Trees(task)
    R = {}
    stub = None
    mut_cands, mut_sample, pin_vals_, pin_names = {}, [], [], []
    try:
        rounds = 1 if a.quick else a.rounds
        base_files = C.apply_units(task, set())[0]
        bd = task.env.get('baseline_diags') or []
        jobs = []
        VT = [600]      # variant test timeout, set from the reference's test time once gold has run
        for i in range(rounds):
            jobs.append((('base', i), lambda i=i: C.run_variant(task, trees, base_files, baseline=bd, label='base', tmo=600, rep=i)))
            jobs.append((('gold', i), lambda i=i: C.run_variant(task, trees, gold_files, baseline=bd, label='gold', tmo=600, rep=i)))
        hol, hol_base, ostep = {}, {}, {}
        first = [j for j in jobs if j[0][0] in ('base', 'gold')]
        for (k, _), r in zip(first, C.parallel(a.jobs, [j[1] for j in first])): R[k] = r
        gts = [R[k].get('runtime_s') or 0 for k in R if k[0] == 'gold']
        raw_vt = 10 * max(gts or [100])
        VT[0] = 180 if raw_vt <= 180 else (300 if raw_vt <= 300 else 600)   # 12-02: coarse buckets prevent sub-second gold jitter from invalidating .vcache
        REP['variant_timeout_s'] = VT[0]
        # 12-04 (fast-fail): stop before launching 50-150 variant containers when base/gold/mapping already fail
        _b0, _g0 = R[('base', 0)], R[('gold', 0)]
        _gt = _g0['tests']
        _gp = bool(_gt) and all(all(R[('gold', i)]['tests'].get(k) == 'passed' for k in _gt) for i in range(rounds))
        _notp = any(_b0['tests'].get(k) != 'passed' for k in _gt)
        _ids = {k: C.ids_of(lang, k) for k in _gt}
        _reqs = [r['id'] for s in steps for r in s.get('requirements') or []] + [r['id'] for r in chain.get('e2e') or []] + [r['id'] for r in chain.get('keep') or []]
        _cov = set().union(*_ids.values()) if _ids else set()
        _req_ok = bool(_reqs) and all((s.get('requirements') or []) for s in steps) and len(chain.get('e2e') or []) >= 2 and bool(chain.get('keep')) and not (set(_reqs) - _cov) and not [k for k in _gt if not (_ids[k] & set(_reqs))]
        skip_heavy = a.quick or not (_gp and _notp and _req_ok and not diff)
        if skip_heavy and not a.quick:
            REP['fast_failed'] = True
        obs_units, obs_noeffect = [], []
        if not skip_heavy:
            owners = {}
            C.apply_units(task, sel_all, owners)
            ostep = HL.owner_step(chain, owners)
            for s in steps:
                rm = C.apply_units(task, sel_all - set(s['units']))[0]
                if lang in COMPILED:        # removal = hollowed sub-task (declarations kept, bodies stubbed)
                    h = HL.build(task, s['id'], gold_files, ostep, rm, hol_base)
                    if h:
                        hol[s['id']] = h
                        jobs.append((('hol', s['id']), lambda h=h, s=s: C.run_variant(task, trees, h['files'], baseline=bd, label='hollow ' + s['id'], tests_if_unbuilt=False, tmo=VT[0])))
                else:                       # removal = the sub-task's hunks taken out (v3)
                    jobs.append((('rm', s['id']), lambda rm=rm, s=s: C.run_variant(task, trees, rm, baseline=bd, label='rm ' + s['id'], tmo=VT[0])))
                inc = C.apply_units(task, C.sel_for(chain, reach[s['id']] | {s['id']}))[0]

                def coupled(files, label):
                    """prefix variant; compile-coupled languages stub what the missing sub-tasks would have adapted (LESSONS row 37)"""
                    def b(f): return C.run_variant(task, trees, f, baseline=bd, label=label, tests_if_unbuilt=lang not in HL.COUPLED_LANGS, tmo=VT[0])
                    r, f2, names, own = HL.repair_coupled(task, files, b, gold_files, ostep)
                    if names:
                        if not r['built']: r = C.run_variant(task, trees, f2, baseline=bd, label=label + ' (stubbed, unbuilt)', tmo=VT[0])
                        r = dict(r); r['coupling_stubs'] = names; r['coupling_stub_steps'] = own
                    elif not r['built'] and lang in HL.COUPLED_LANGS:
                        r = C.run_variant(task, trees, files, baseline=bd, label=label, tmo=VT[0])
                    return r
                jobs.append((('inc', s['id']), lambda inc=inc, s=s: coupled(inc, 'inc ' + s['id'])))
            # unit observation: non-gate report, only run when --observe is explicitly passed (12-04)
            obs_units = ([u for u in sorted(sel_all) if task.units[u].get('status') == 'M' and task.units[u].get('code')
                          and task.units[u].get('kind') != 'binary' and task.units[u].get('behavioural')]
                         if (a.observe and not a.no_observe) else [])
            for u in list(obs_units):
                f2 = C.apply_units(task, sel_all - {u})[0]
                up = task.units[u]['path']
                why = C.no_effect_change(lang, f2.get(up), gold_files.get(up))
                if why: obs_noeffect.append({'unit': u, 'path': up, 'why': why}); obs_units.remove(u); continue
                jobs.append((('obs', u), lambda f2=f2, u=u: C.run_variant(task, trees, f2, baseline=bd, label='without ' + u, tests_if_unbuilt=lang not in COMPILED, tmo=VT[0])))
            # mutation (12-04): cap total sampled mutants at 20 (evenly across files) and skip when --no-mut is set
            if not a.no_mut:
                mut_cands = mutant_candidates(task, chain, gold_files, gold_added)
                REP['unspecified_excluded'] = list(REP_UNSPEC)
                REP['logging_excluded'] = list(REP_LOGGING)
                REP['unspecified_ambiguous'] = list(REP_UNSPEC_AMBIG)
                MUT_CAP = 20
                per = max(2, MUT_CAP // max(1, len(mut_cands)))
                for p, lst in mut_cands.items():
                    mut_sample += [(p, d, t) for _, d, t in lst[::max(1, len(lst) // per)][:per]]
                if len(mut_sample) > MUT_CAP:
                    mut_sample = mut_sample[::max(1, len(mut_sample) // MUT_CAP)][:MUT_CAP]
                for k, (p, d, t) in enumerate(mut_sample):
                    f2 = dict(gold_files); f2[p] = t
                    jobs.append((('mut', k), lambda f2=f2, d=d: C.run_variant(task, trees, f2, baseline=bd, label=d, tests_if_unbuilt=lang not in COMPILED, tmo=VT[0])))
            # literal pins: three global variants
            LP = LiteralPins(task, ptext, ttext)
            pin_vals_, pvars = LP.variants(gold_files, gold_added)
            REP['literal_formula_exempt'] = sorted(LP.formula_exempt, key=int)[:40]
            REP['literal_pin_values'] = pin_vals_[:40]
            for name, f2 in pvars:
                pin_names.append(name)
                jobs.append((('pin', name), lambda f2=f2, name=name: C.run_variant(task, trees, f2, baseline=bd, label='literal ' + name, tests_if_unbuilt=lang not in COMPILED, tmo=VT[0])))
            # text pins: added lines of changed files
            tf, ntext = text_variant(task, gold_files, sorted({task.units[u]['path'] for u in sel_all}), ptext, ttext, added=gold_added)
            REP['text_pins_strings'] = ntext
            if ntext:
                jobs.append((('text',), lambda: C.run_variant(task, trees, tf, baseline=bd, label='text pins', tmo=VT[0])))
        REP['n_variants'] = len(jobs)
        rest = [j for j in jobs if j[0][0] not in ('base', 'gold')]
        for (k, _), r in zip(rest, C.parallel(a.jobs, [j[1] for j in rest])): R[k] = r

        def repair_hollow(sid, h):
            """hollow variants that do not build: follow the compiler errors (LESSONS row 18), primary form then alt form, bounded tries"""
            info = {'tries': 0, 'forms': [], 'extra': [], 'extra_steps': [], 'built': False}
            forms = [('primary', h['files'], R[('hol', sid)], 4)]
            if h['alt_files'] is not None: forms.append(('alt', h['alt_files'], R.get(('hola', sid)), 2))
            for form, variant, run, maxtry in forms:
                tries, extra, eown = 0, [], set()
                while run is not None and not run['built'] and tries < maxtry:
                    new, names, own = HL.expand(task, variant, run.get('diagnostics_all') or run['diagnostics'], gold_files, ostep)
                    if not new: break
                    tries += 1; variant = new; extra += names; eown |= set(own)
                    run = C.run_variant(task, trees, variant, baseline=bd, label='hollow-fix %s %s %d' % (sid, form, tries), tests_if_unbuilt=False, tmo=VT[0])
                info['forms'].append({'form': form, 'tries': tries, 'built': bool(run and run['built']),
                                      'first_errors': [(d.get('file'), d.get('line'), (d.get('msg') or '')[:90]) for d in ((run or {}).get('diagnostics') or [])[:2]]})
                info['tries'] += tries
                if tries: info.update(extra=extra, extra_steps=sorted(eown))
                if run and run['built']:
                    info['built'] = True; info['form'] = form
                    return run, info
            return None, info

        if not skip_heavy and lang in COMPILED:
            for sid, h in hol.items():
                if not R[('hol', sid)]['built'] and h['alt_files'] is not None:
                    R[('hola', sid)] = C.run_variant(task, trees, h['alt_files'], baseline=bd, label='hollow-alt ' + sid, tests_if_unbuilt=False, tmo=VT[0])
            todo = [(sid, h) for sid, h in hol.items() if not R[('hol', sid)]['built'] and not R.get(('hola', sid), {}).get('built')]
            for (sid, h), (run, info) in zip(todo, C.parallel(a.jobs, [lambda sid=sid, h=h: repair_hollow(sid, h) for sid, h in todo])):
                h['repair'] = info
                if run is not None: R[('holr', sid)] = run
        gt0 = list(R[('gold', 0)]['tests'])

        def failing(r):
            return [k for k in gt0 if r['tests'].get(k) != 'passed']

        def load_error_only(r):
            """v3: a variant whose only failures are load errors says nothing (test results absent, the suite or package could not load)"""
            f = failing(r)
            return bool(f) and all(k not in r['tests'] for k in f)

        def viable(r):
            if r.get('timed_out'): return False
            if lang in COMPILED and not r['built']: return False
            return not load_error_only(r)
        # mutation_kill (12-04): cap resampling to <= 8 extra mutants total across weak files (prevents 148-mutant explosions)
        if not skip_heavy and not a.no_mut:
            fk, killed, viab, surv = collections.OrderedDict(), 0, 0, []
            for k, (p, d, t) in enumerate(mut_sample):
                r = R[('mut', k)]
                if not viable(r): continue
                acc = fk.setdefault(p, [0, 0]); acc[1] += 1; viab += 1
                if failing(r): acc[0] += 1; killed += 1
                else: surv.append(d)
            weak = [p for p, (kk, v) in fk.items() if v >= 3 and kk / v < 0.34]
            extra_n = {}
            if weak:
                sampled = {d for _, d, _ in mut_sample}
                more = []
                per_w = max(1, 8 // len(weak))
                for p in weak:
                    rest_m = [(p, d, t) for _, d, t in mut_cands.get(p, []) if d not in sampled]
                    pick = rest_m[::max(1, len(rest_m) // per_w)][:per_w]
                    more += pick; extra_n[p] = len(pick)
                more = more[:8]
                for (p, d, t), r in zip(more, C.parallel(a.jobs, [lambda p=p, t=t, d=d: C.run_variant(task, trees, dict(gold_files, **{p: t}), baseline=bd, label=d,
                                                                                                   tests_if_unbuilt=lang not in COMPILED, tmo=VT[0]) for p, d, t in more])):
                    if not viable(r): continue
                    acc = fk[p]; acc[1] += 1; viab += 1
                    if failing(r): acc[0] += 1; killed += 1
                    else: surv.append(d)
                weak = [p for p, (kk, v) in fk.items() if v >= 3 and kk / v < 0.34]
            REP['mutation'] = {'sampled': len(mut_sample), 'viable': viab, 'killed': killed, 'rate': round(killed / viab, 2) if viab else None,
                               'per_file': {p.split('/')[-1]: '%d/%d' % tuple(v) for p, v in fk.items()}, 'survivors': surv[:25]}
            if extra_n: REP['mutation']['resampled'] = {p.split('/')[-1]: n for p, n in extra_n.items()}
            REP['_mut'] = (viab, killed, weak, surv)
        # unit observation report (only when --observe is passed)
        if not skip_heavy and a.observe and not a.no_observe:
            unobs, nobs, noev = [], 0, 0
            for u in obs_units:
                r = R[('obs', u)]
                if not viable(r): noev += 1; continue
                if failing(r): nobs += 1
                else:
                    uu = task.units[u]
                    unobs.append({'unit': u, 'path': uu['path'], 'rows': uu.get('anchor'), 'step': next((s0['id'] for s0 in steps if u in s0['units']), None)})
            REP['unit_observation'] = {'units': len(obs_units), 'observed': nobs, 'no_evidence': noev, 'unobserved': unobs, 'no_effect': obs_noeffect}
        # stub_kill (12-04): evenly cap to <= 16 representative functions across files
        if not skip_heavy and not a.no_mut and gt0:
            t0 = time.time()
            vs = GT.stub_variants(g, fspans)
            STUB_CAP = 16
            if len(vs) > STUB_CAP:
                by_f = collections.OrderedDict()
                for v in vs: by_f.setdefault(v['path'], []).append(v)
                picked = []
                while len(picked) < STUB_CAP and any(by_f.values()):
                    for lst in list(by_f.values()):
                        if lst and len(picked) < STUB_CAP: picked.append(lst.pop(0))
                vs = picked

            def sjob(v):
                for k, f in enumerate(v['forms']):
                    r = C.run_variant(task, trees, dict(gold_files, **{v['path']: f}), baseline=bd, label='stub ' + v['label'], tests_if_unbuilt=lang not in COMPILED, tmo=VT[0])
                    if lang in COMPILED and not r['built']:
                        continue                          # Rust: unimplemented!() only when Default::default() does not build
                    if r.get('timed_out'): return 'missed'
                    return 'caught' if failing(r) and not load_error_only(r) else 'missed'
                return 'unbuilt'
            sres = C.parallel(a.jobs, [lambda v=v: sjob(v) for v in vs])
            missed = ['%s:%s' % (v['path'].split('/')[-1], v['label']) for v, r in zip(vs, sres) if r == 'missed']
            built = sum(1 for r in sres if r != 'unbuilt')
            stub = {'functions': len(vs), 'built': built, 'caught': sum(1 for r in sres if r == 'caught'), 'unbuilt': len(vs) - built, 'missed': missed[:15], 'n_missed': len(missed),
                    'seconds': round(time.time() - t0, 1)}
    finally:
        trees.close()

    base_runs = [R[('base', i)] for i in range(rounds)]
    gold_runs = [R[('gold', i)] for i in range(rounds)]
    b0, g0 = base_runs[0], gold_runs[0]
    gt = g0['tests']

    # -- ids, requirements (v3 ids_of: the ids at the start of the title)
    ids = {k: C.ids_of(lang, k) for k in gt}
    reqs = [r['id'] for s in steps for r in s.get('requirements') or []] + [r['id'] for r in chain.get('e2e') or []] + [r['id'] for r in chain.get('keep') or []]
    own = {s['id']: {k for k in gt if any(i.split('.')[0] == s['id'] for i in ids[k])} for s in steps}
    e2e = {k for k in gt if any(i.startswith('E2E.') for i in ids[k])}
    keep_t = {k for k in gt if any(i.startswith('KEEP.') for i in ids[k])}
    covered = set().union(*ids.values()) if ids else set()
    REP.update(n_tests=len(gt), tests_per_step={k: len(v) for k, v in own.items()})

    def status(run, tid):
        if tid in run['tests']: return run['tests'][tid]
        if {i.split('.')[0] for i in ids.get(tid, ())} & set(run.get('unit_errors', {})): return 'error'
        return 'missing'
    passing = lambda run, tid: status(run, tid) == 'passed'
    uncovered = sorted(set(reqs) - covered)
    no_id = sorted(C.test_title(lang, k)[:70] or k[-70:] for k in gt if not ids[k] & set(reqs))
    try:      # message detail: an uncovered id that some title holds outside the part the id reader reads
        late = sorted({r for r in uncovered for k in gt if re.search(r'(?i)(?<![A-Za-z0-9])%s(?![0-9])' % re.escape(r).replace(r'\.', '[._]'), C.test_title(lang, k))})
    except Exception: late = []
    ck('requirements_mapped', bool(reqs) and all((s.get('requirements') or []) for s in steps) and len(chain.get('e2e') or []) >= 2 and bool(chain.get('keep'))
       and not uncovered and not no_id,
       'every sub-task needs requirements, >= 2 E2E and >= 1 KEEP; requirements without a test: %s%s; tests without a known [id] prefix at the start of the title: %s -- '
       'ids are read from the first bracket group of the title only (`[S1.R1, S1.R2] ...` carries both; `[S1.R1][S1.R2] ...` carries S1.R1 only; an id is '
       'S<n>.R<n>, E2E.R<n> or KEEP.R<n>); a Python or Rust test name carries one id, at its start (`test_S1_R1_...`, `s1_r1_...`)' % (
           uncovered[:6], ('; these appear in a title but not where the id is read: %s' % late[:6]) if late else '', no_id[:4]))

    # -- base_fails / gold_passes
    sig = lambda run: json.dumps(sorted((k, status(run, k)) for k in gt))
    notp = [k for k in gt if not passing(b0, k)]
    non_assert, compile_unit = [], {}
    pt_back = set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', ' '.join(re.findall(r'`([^`]+)`', ptext))))
    for k in notp:
        kind = b0['kinds'].get(k)
        ue = [u for u in {i.split('.')[0] for i in ids[k]} if u in b0.get('unit_errors', {})]
        if k not in b0['tests'] and ue:
            for u in ue: compile_unit[u] = b0['unit_errors'][u]
        elif kind and kind != 'assertion':
            non_assert.append('%s (%s: %s)' % (k[-60:], kind, (b0['msgs'].get(k) or '')[:90].replace('\n', ' ')))
        elif k not in b0['tests']:
            non_assert.append('%s (missing result)' % k[-60:])
    unallowed = {}
    for u, msg in compile_unit.items():
        if lang in COMPILED:
            miss = missing_symbols(msg)
            if not miss or not miss <= pt_back: unallowed[u] = sorted(miss - pt_back) or 'unrecognised build error: ' + msg[-120:].replace('\n', ' ')
        else:
            non_assert.append('%s (suite error: %s)' % (u, msg[-100:].replace('\n', ' ')))
    REP['base_compile_failed_units'] = {u: m[-160:] for u, m in compile_unit.items()}
    ck('base_fails', notp and not non_assert and not unallowed and len({sig(r) for r in base_runs}) == 1,
       'on the base every failing test must fail by assertion (Go/Rust: a test unit may fail to compile only when the missing names are new public APIs named in backticks in problem.md). '
       'non-assertion failures: %s; unnamed missing symbols per unit: %s; base passes: %s; rounds differ: %s' % (non_assert[:3], unallowed, not notp, len({sig(r) for r in base_runs}) > 1) + REPRO(['base']))
    gp = bool(gt) and all(all(passing(r, k) for k in gt) for r in gold_runs) and len({sig(r) for r in gold_runs}) == 1
    ck('gold_passes', gp, ('the reference fails: %s%s' % ([(k[-70:], status(g0, k), (g0['msgs'].get(k) or '')[-260:].replace('\n', ' ')) for k in gt if not passing(g0, k)][:3], REPRO(['gold']))) if gt else
       'the reference run produced no test results (no benchmark test files, or the tests did not run). tail: %s' % (g0.get('log_tail') or '')[-300:].replace('\n', ' | ') + REPRO(['gold']))
    ck('gold_compiles', g0['built'], 'the reference adds diagnostics under the production build check (tests excluded): %s -- select the hunks that define what the kept code uses and the hunks that '
       'update every caller of what it changes' % [(d.get('file'), d.get('msg', '')[:90]) for d in g0['diagnostics'][:3]] + REPRO(['gold']))
    f2p = {k for k in gt if not passing(b0, k)}; p2p = {k for k in gt if passing(b0, k)}
    REP.update(f2p=len(f2p), p2p=len(p2p))
    ck('f2p_p2p', f2p and p2p, 'need >= 1 test failing on base (F2P) and >= 1 KEEP test passing on base (P2P)')
    ck('keep_tests_pass_on_base', keep_t and all(k in p2p for k in keep_t), 'KEEP tests must pass on the base: %s' % [k[-60:] for k in keep_t if k not in p2p][:4])
    rt_bad = []
    main_entry = str(chain.get('entry') or '')
    for s in steps:
        if not rt[s['id']]: continue
        # 11-26 (valibot802s): a feature that is a new subsystem has no caller in the base; its main entry, which the statement names anyway,
        # serves as the caller from above, so the inner sub-tasks are tested through it instead of each naming an entry of its own
        if main_entry and str(s.get('entry') or '') == main_entry: continue
        path, _, sym = str(s.get('entry') or '').partition('::')
        short = re.split(r'[.#]', sym)[-1] if sym else ''
        if not short or not re.search(r'\b%s\b' % re.escape(short), task.base_read(path) or ''): rt_bad.append('%s (entry %s)' % (s['id'], s.get('entry')))
    ck('reached_through_from_base', not rt_bad, 'a sub-task lists reached_through but its entry neither exists in the base nor is the feature\'s main `entry`: %s -- reached_through is for a sub-task '
       'tested through an existing caller, or through the main entry, that reaches its code once a later sub-task adds the call; test it through one of those' % rt_bad)
    ck('steps_have_tests', all(own.values()), 'sub-tasks without [Sk.Rn] tests: %s' % [k for k, v in own.items() if not v])
    ck('own_tests_f2p', all(k in f2p for v in own.values() for k in v), 'sub-task tests passing on the base (they must fail there): %s' % [k[-60:] for v in own.values() for k in v if k not in f2p][:4])

    # -- flow graph (v3: removal experiments)
    if not skip_heavy:
        why_none = {}

        def bfail(run, k):
            """hollowed variant: test k fails at run time; a test unit that does not build does not count"""
            st = run['tests'].get(k)
            if st == 'passed': return False
            if st is None: return not ({i.split('.')[0] for i in ids.get(k, ())} & set(run.get('unit_errors', {})))
            return True

        judged = {}                                   # message detail: the run each removal was judged on

        def removal_fails(sid):
            if lang in COMPILED:
                h = hol.get(sid)
                if h is None: why_none[sid] = 'adds no function body to hollow (no runtime behaviour)'; return set()
                for key in (('hol', sid), ('hola', sid), ('holr', sid)):
                    r = R.get(key)
                    if key[0] == 'holr' and set((h.get('repair') or {}).get('extra_steps') or []) - {sid}: continue     # stubs inside another sub-task's rows blur the evidence
                    if r and r['built']:
                        judged[sid] = r
                        return {k for k in gt if bfail(r, k)}
                why_none[sid] = 'the hollowed variant does not build (%s)' % ((h.get('repair') or {}).get('forms') or '')
                return set()
            r = R[('rm', sid)]
            judged[sid] = r
            return {k for k in gt if r['tests'].get(k) not in (None, 'passed')}
        fails = {s: removal_fails(s) for s in sids}

        def unrun(sid, ks):
            """message detail: tests among ks that the removal of sid left without a countable result (a test file that did not load or a
            test unit that did not build counts as not failing)"""
            try:
                r = judged.get(sid)
                if r is None: return ''
                if lang in COMPILED:
                    ue = sorted({i.split('.')[0] for k in ks if k not in r['tests'] for i in ids.get(k, ())} & set(r.get('unit_errors', {})))
                    return ('; rm:%s: test unit %s does not build in that variant, so its tests count as not failing (%s)' % (
                        sid, ue, r['unit_errors'][ue[0]][-120:].replace('\n', ' '))) if ue else ''
                nr = [k for k in ks if r['tests'].get(k) is None]
                if not nr: return ''
                err = next((l.strip() for l in (r.get('log_tail') or '').splitlines()
                            if re.search(r'ERROR collecting|ImportError|ModuleNotFoundError|SyntaxError|Cannot find module|Failed to load|Interrupted', l)), '')
                return ('; rm:%s: %d of these tests have no result because their test file did not load%s; a test without a result counts as not '
                        'failing -- load the module and look up its names inside each test (language notes), so a missing piece fails the test '
                        'by assertion' % (sid, len(nr), (' (%s)' % err[:120]) if err else ''))
            except Exception:
                return ''
        REP['removal'] = {s: {'failing': len(fails[s]), 'no_evidence': why_none.get(s)} for s in sids}
        if lang in COMPILED:
            REP['hollow'] = {s: {'functions': (hol[s]['names'][:12] if s in hol else []), 'repair': (hol.get(s) or {}).get('repair')} for s in sids}
        misses = sorted(s for s in sids if not (fails[s] & e2e))
        ck('e2e_covers_all', len(e2e) >= 2 and all(k in f2p for k in e2e) and not misses,
           'need >= 2 F2P [E2E.Rn] tests; removing these sub-tasks fails no E2E test: %s%s%s%s' % (misses, ''.join('; %s: %s' % (s, why_none[s]) for s in misses if s in why_none),
                                                                                                   ''.join(unrun(s, e2e) for s in misses[:3]), REPRO(['rm:' + s for s in misses])))
        derived = {(i, k) for i in sids for k in sids if i != k and fails[i] & own[k]}
        declared = {(d, s['id']) for s in steps for d in s.get('depends_on') or []}
        not_needed = [s for s in sids if not (fails[s] & own[s])]
        ck('steps_needed', not not_needed, 'removing these sub-tasks leaves their own tests passing (tests do not check what they add): %s%s' % (
            not_needed, ''.join('; %s: %s' % (s, why_none[s]) for s in not_needed if s in why_none) + ''.join(unrun(s, own[s]) for s in not_needed[:3])
            + REPRO(['rm:' + s for s in not_needed])))
        ck('prereqs_proven', not (declared - derived), 'declared i->k not proven (removing i leaves all tests of k passing): %s; make k\'s tests use what i adds, or drop the edge%s%s' % (
            sorted(declared - derived), ''.join(unrun(i, own[k]) for i, k in sorted(declared - derived)[:3]), REPRO(sorted({'rm:' + i for i, k in declared - derived}))))
        backward = sorted((i, k) for (i, k) in derived if k in anc.get(i, set()) and i not in reach[k])
        ck('no_backward_deps', not backward, '; '.join('removing later %s fails tests of its prerequisite %s, e.g. %s' % (i, k, sorted(fails[i] & own[k])[0][-60:]) for i, k in backward[:3]) +
           ' -- test k through an entry that works without the later sub-task, or fix the depends_on' + REPRO(sorted({'rm:' + i for i, k in backward[:3]})))
        inc_bad = {}
        for s in steps:
            r = R[('inc', s['id'])]
            bad = [k for k in own[s['id']] if not passing(r, k)]
            # the first failing test that carries a message (a panic stops the Go test binary: the tests after it have no result)
            if not bad: continue
            k0 = next((k for k in bad if (r['msgs'].get(k) or '').strip()), bad[0])
            m0 = ' '.join(l.strip() for l in (r['msgs'].get(k0) or '').splitlines() if l.strip() and not C.GO_MARK.match(l))[:160]
            inc_bad[s['id']] = '%s: %s%s' % (k0[-60:], m0 or ('no result: the test did not run' if k0 not in r['tests'] else 'no message'), '' if r['built'] else '; production build fails: %s' % r['diagnostics'][:1])
        ck('incremental', not inc_bad, 'with only its prerequisites (and the sub-tasks it is reached through) applied, these sub-tasks fail their own tests: %s%s' % (inc_bad, REPRO(['inc:' + k for k in inc_bad])))
        ok_shape, shape, depth = C.flow_shape(sids, declared & derived)
        REP['flow'] = {'declared': sorted('%s->%s' % e for e in declared), 'proven': sorted('%s->%s' % e for e in derived), 'backward': backward, 'depth': depth, 'shape': shape}
        ck('flow_depth', ok_shape, 'proven prerequisite graph is %s; %s' % (shape, C.FLOW_REQUIREMENT))
        # mutation
        if not a.no_mut and '_mut' in REP:
            viab, killed, weak, surv = REP.pop('_mut')
            ck('mutation_kill', bool(viab) and killed / viab >= 0.6 and not weak,
               'single statement deletions noticed: %s overall (need 60%%), per file %s; files below a third of their deletions noticed: %s; unnoticed deletions e.g. %s -- '
               'each variant deletes one statement (`pass` in Python) inside a function whose lines the reference adds, and counts as noticed when any test fails; add requirements and tests '
               'for the behaviour these lines produce, or list a line whose effect problem.md, the base and the domain leave open under `unspecified` in CHAIN.json (one line per entry, named by `path:<line number>` or by text unique in that file; at most a quarter of a file\'s lines)%s' % (REP['mutation']['rate'], REP['mutation']['per_file'], [p.split('/')[-1] for p in weak], surv[:5],
                    ('; these entries name several lines and exempt none: %s' % REP_UNSPEC_AMBIG[:4]) if REP_UNSPEC_AMBIG else ''))
        # stub
        if stub is not None:
            REP['stub'] = stub
            ck('stub_kill', stub['n_missed'] <= max(2, stub['built'] // 20),
               'replacing a function of the reference by a constant body (the zero value of its return type: 0, empty string or collection, None/nil/undefined, '
               'Default::default(); a boolean function once true and once false) goes unnoticed for %d of %d variants (allowed: %d): %s -- add requirements and tests '
               'for what each of these functions decides%s' % (
                   stub['n_missed'], stub['built'], max(2, stub['built'] // 20), stub['missed'][:10], (' (%d variants do not build and are excluded)' % stub['unbuilt']) if stub['unbuilt'] else ''))
        # text pins
        if ('text',) in R:
            r = R[('text',)]
            bad = [k for k in gt if not passing(r, k)]
            REP['text_pins'] = [k[-60:] for k in bad][:5]
            ck('no_text_pins', not bad and (r['built'] or lang not in COMPILED),
               'rewording the product\'s prose strings (headings, labels, sentences problem.md does not quote) breaks: %s%s -- read structure from the data the code exposes, or match meaning, '
               'not exact wording' % (REP['text_pins'][:3], '' if r['built'] else '; the reworded variant does not build: %s' % r['diagnostics'][:1]))
        else:
            ck('no_text_pins', True)
        # literal pins: a pin is a variant that fails with at least one assertion failure
        lp = []
        for name in pin_names:
            r = R[('pin', name)]
            bad = [k for k in gt if not passing(r, k)]
            if bad and any(r['kinds'].get(k) == 'assertion' for k in bad if k in r['tests']):
                lp.append({'mutation': name, 'failing': [k[-60:] for k in bad][:3]})
        REP['literal_pins'] = lp
        lp_why = ''
        if lp:
            try:      # message detail: which literals the variants change, and the first assertion each failing variant hits
                pl = getattr(LP, 'places', [])
                rule = {'all->2': 'each set to 2', 'all->half': 'each halved, at least 2', 'all->2v+3': 'each v set to 2v+3'}
                parts = []
                for x in lp[:3]:
                    r = R[('pin', x['mutation'])]
                    k0 = next((k for k in gt if not passing(r, k) and k in r['tests'] and r['kinds'].get(k) == 'assertion'), None)
                    m0 = ' '.join((r['msgs'].get(k0) or '').split())[:140] if k0 else ''
                    parts.append('%s (%s) fails %s%s' % (x['mutation'], rule.get(x['mutation'], ''), x['failing'], ('; first assertion in %s: %s' % (k0[-60:], m0)) if m0 else ''))
                lp_why = 'changed literals: %s%s; %s' % (', '.join('%s at %s:%d' % (v, p, r) for p, r, v in pl[:8]), (' (+%d more places)' % (len(pl) - 8)) if len(pl) > 8 else '',
                                                        '; '.join(parts))
            except Exception:
                lp_why = str(lp[:2])
        ck('no_literal_pins', not lp, 'tests break when the reference\'s unstated integer literals (argument positions, sizes, limits) change: %s -- each variant rewrites, all '
           'at once, every integer literal >= 2 on the reference\'s added code lines that neither problem.md nor the tests write; derive positions and sizes from '
           'the input or from the solver\'s own description, assert by value, or state the number in problem.md' % lp_why)

    # -- names and statement (gates.py)
    sg, extra = GT.run_static_gates(g)
    for name, ok, why in sg:
        if a.draft and name in DRAFT_SKIP: continue   # prose rules of problem.md: the statement writer meets them
        ck(name, ok, why)
    REP.update(extra)
    dup_ids = sorted(k for k in gt if re.search(r'#\d+$', k))
    if dup_ids: ck('unique_titles', False, 'duplicate test titles: %s' % dup_ids[:4])

    # Style and DAG-shape gates warn by default; core validity (base_fails, gold_passes, f2p, keep, compiles, mutation, pins),
    # statement_not_restated, and leak checks (no_ref_names) remain blocking, and fairness is judged by independent review.
    # Set PG_SOFT_GATES=0 to treat soft gates as blocking.
    soft = set() if os.environ.get('PG_SOFT_GATES', '1') == '0' else SOFT_GATES
    # 12-05 (user: problem.md is final once locked): after the lock no fix may edit problem.md, so its statement gates cannot be met by
    # changing it; with the locked text unchanged they only warn (tests are not bent to fit the statement)
    _lk = os.path.join(a.workdir, 'problem.locked.md'); _pm = os.path.join(a.workdir, 'repo', 'problem.md')
    if os.path.exists(_lk) and os.path.exists(_pm) and open(_lk).read().split() == open(_pm).read().split():
        soft = set(soft) | {'statement', 'statement_not_restated'}
    fail = [k for k, v in CK.items() if not v and k not in soft]
    REP['warnings'] = {k: WHY[k] for k, v in CK.items() if not v and k in soft}
    REP.update(checks=CK, passed=not fail, failures={k: WHY[k] for k in fail}, seconds=round(time.time() - t_start, 1))
    for k in REP['warnings']: print('WARNING (not blocking) %s: %s' % (k, WHY[k][:300]))
    REP['runtimes_s'] = {'base': base_runs[0].get('total_s'), 'gold': g0.get('total_s')}
    if a.json: json.dump(REP, open(a.json, 'w'), indent=1, default=str)
    if fail:
        print('FAILURES (%s mode):' % REP['mode'])
        for k in fail: print('- %s: %s' % (k, WHY[k]))
    else:
        print('ALL CHECKS PASSED (%s mode)' % REP['mode'])
    uo = REP.get('unit_observation') or {}
    if uo.get('unobserved'):
        print('NOTE unit_observation: %d of %d behavioural units in existing files are not observed by any test (leaving one out keeps every test '
              'passing): %s' % (len(uo['unobserved']), uo['units'], ['%s %s:%s' % (x['unit'], x['path'].split('/')[-1], x['rows']) for x in uo['unobserved'][:8]]))
    print('check: %s | %d/%d checks | tests=%d f2p=%s p2p=%s variants=%s | flow %s | mutation %s | unobserved units %s | %.0fs' % (
        'FAIL' if fail else 'PASS', len(CK) - len(fail), len(CK), len(gt), REP.get('f2p'), REP.get('p2p'), REP.get('n_variants'),
        (REP.get('flow') or {}).get('shape'), (REP.get('mutation') or {}).get('rate'),
        ('%d/%d' % (len(uo.get('unobserved') or []), uo.get('units', 0))) if uo else '-', REP['seconds']))
    return 1 if fail else 0


if __name__ == '__main__':
    sys.exit(main())
