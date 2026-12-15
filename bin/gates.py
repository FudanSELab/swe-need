"""polyglot statement / name / strength gates: the static checks of v3 check.py and tools/leak_check.py, made language-neutral
(tree-sitter syntax layer + STATIC.json caller graph).  Rules, thresholds, exemptions and scan scopes follow v3; each gate names the
v3 rule it implements.

Used by check.py.  Everything here is a pure function of the workspace; the experiments (stub variants) are driven by check.py.
Languages: go, rs, ts, js, py (short names as in pgcommon.SHORT).
"""
import re, os, json, collections, subprocess
import pgcommon as C

STR_T = {'go': {'interpreted_string_literal', 'raw_string_literal'}, 'ts': {'string', 'template_string'}, 'js': {'string', 'template_string'},
         'py': {'string'}, 'rs': {'string_literal', 'raw_string_literal'}}
CMT_T = C.COMMENT_TYPES
FN_T = {'go': {'function_declaration', 'method_declaration'}, 'rs': {'function_item'},
        'ts': {'function_declaration', 'generator_function_declaration', 'method_definition', 'arrow_function', 'function_expression', 'function'},
        'py': {'function_definition'}}
FN_T['js'] = FN_T['ts']
ANY_FN_T = {'go': {'function_declaration', 'method_declaration', 'func_literal'}, 'rs': {'function_item', 'closure_expression'},
            'ts': FN_T['ts'], 'py': {'function_definition', 'lambda'}}
ANY_FN_T['js'] = ANY_FN_T['ts']


# ------------------------------------------------------------------------------------------------ syntax helpers
def _parse(lang, path, text):
    src = text.encode('utf8', 'replace')
    return src, C.tsdefs.parser(C.LONG[lang], path).parse(src)


def _walk(root):
    stack = [(root, ())]
    while stack:
        n, anc = stack.pop()
        yield n, anc
        a2 = anc + (n,)
        for c in reversed(n.children):
            stack.append((c, a2))


def _t(n, src):
    return src[n.start_byte:n.end_byte].decode('utf8', 'replace') if n is not None else ''


def blank_comments(lang, path, text):
    """text with every comment replaced by spaces (newlines kept)"""
    try: src, tree = _parse(lang, path, text)
    except Exception: return text
    b = bytearray(src)
    for n, _ in _walk(tree.root_node):
        if n.type in CMT_T:
            for i in range(n.start_byte, n.end_byte):
                if b[i] not in (10, 13): b[i] = 32
    return bytes(b).decode('utf8', 'replace')


def _unquote(lang, t):
    if lang == 'py':
        m = re.match(r'^[a-zA-Z]*("""|\'\'\'|"|\')(.*)\1$', t, re.S)
        return m.group(2) if m else t
    if lang == 'rs':
        m = re.match(r'^r(#*)"(.*)"\1$', t, re.S)
        if m: return m.group(2)
    if len(t) >= 2 and t[0] in '"\'`' and t[-1] == t[0]: return t[1:-1]
    return t


def str_lits(lang, path, text):
    """[(value, row1)] of string literals (comments excluded)"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, anc in _walk(tree.root_node):
        if n.type in STR_T[lang] and n.is_named:
            if lang == 'py' and any(a.type == 'string' for a in anc): continue
            out.append((_unquote(lang, _t(n, src)), n.start_point[0] + 1))
    return out


def _params(lang, node, src):
    """[(name, type)] of a function node's parameters"""
    out = []
    p = node.child_by_field_name('parameters')
    if p is None:
        p1 = node.child_by_field_name('parameter')
        return [(_t(p1, src), '')] if p1 is not None else []
    for c in p.named_children:
        if c.type in CMT_T: continue
        if lang == 'go':
            names = c.children_by_field_name('name')
            ty = _t(c.child_by_field_name('type'), src)
            if c.type == 'variadic_parameter_declaration': ty = '...' + ty
            if names: out += [(_t(x, src), ty) for x in names]
            else: out.append(('', ty))
        elif lang == 'rs':
            if c.type == 'self_parameter': continue
            out.append((_t(c.child_by_field_name('pattern'), src), _t(c.child_by_field_name('type'), src)))
        elif lang in ('ts', 'js'):
            pat = c.child_by_field_name('pattern')
            ty = c.child_by_field_name('type')
            out.append((_t(pat, src) if pat is not None else _t(c, src), _t(ty, src).lstrip(': ') if ty is not None else ''))
        else:
            if c.type == 'identifier': nm, ty = _t(c, src), ''
            elif c.type in ('typed_parameter',): nm, ty = _t(c.children[0], src), _t(c.child_by_field_name('type'), src)
            elif c.type in ('default_parameter', 'typed_default_parameter'): nm, ty = _t(c.child_by_field_name('name'), src), _t(c.child_by_field_name('type'), src)
            else: nm, ty = _t(c, src).lstrip('*'), ''
            if nm in ('self', 'cls'): continue
            out.append((nm, ty))
    return out


def _go_recv(node, src):
    r = node.child_by_field_name('receiver')
    if r is None: return ''
    m = re.search(r'\*?\s*([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\)?\s*$', _t(r, src))
    return m.group(1) if m else ''


def functions(lang, path, text):
    """top-level and member functions (not closures): list of dicts with name, qual, rows (1-based, inclusive), body node bytes, params, ret, flags"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, anc in _walk(tree.root_node):
        if n.type not in FN_T[lang]: continue
        if any(a.type in ANY_FN_T[lang] for a in anc): continue          # closures and nested functions
        name_n = n.child_by_field_name('name')
        owner = ''
        is_method = False
        if lang == 'go':
            if n.type == 'method_declaration': is_method, owner = True, _go_recv(n, src)
        elif lang == 'rs':
            for a in reversed(anc):
                if a.type == 'impl_item':
                    is_method = True; owner = _t(a.child_by_field_name('type'), src).split('<')[0]; break
                if a.type == 'trait_item':
                    is_method = True; owner = _t(a.child_by_field_name('name'), src); break
        elif lang in ('ts', 'js'):
            if n.type in ('arrow_function', 'function_expression', 'function'):
                par = n.parent
                if par is not None and par.type == 'variable_declarator': name_n = par.child_by_field_name('name')
                elif par is not None and par.type in ('public_field_definition', 'field_definition'): name_n = par.child_by_field_name('name'); is_method = True
                else: continue
            if n.type == 'method_definition':
                is_method = True
            for a in reversed(anc):
                if a.type in ('class_declaration', 'class', 'abstract_class_declaration'):
                    nn = a.child_by_field_name('name'); owner = _t(nn, src); is_method = True; break
        else:
            for a in reversed(anc):
                if a.type == 'class_definition':
                    is_method = True; owner = _t(a.child_by_field_name('name'), src); break
        if name_n is None: continue
        name = _t(name_n, src)
        body = n.child_by_field_name('body')
        ret_n = n.child_by_field_name('result') if lang == 'go' else n.child_by_field_name('return_type')
        ctor = (lang in ('ts', 'js') and name == 'constructor') or (lang == 'py' and name in ('__init__', '__new__'))
        asyn = any(c.type == 'async' or _t(c, src) == 'async' for c in n.children[:4]) if lang != 'go' else False
        out.append(dict(name=name, owner=owner, qual=(owner + '.' + name) if owner else name, is_method=is_method, is_ctor=ctor, is_async=asyn,
                        r0=n.start_point[0] + 1, r1=n.end_point[0] + 1, nrow=name_n.start_point[0] + 1,
                        body=(body.start_byte, body.end_byte, body.type) if body is not None else None,
                        params=_params(lang, n, src), ret=_t(ret_n, src).strip(': ').strip() if ret_n is not None else None,
                        ret_node=ret_n, node=n, src=src))
    return out


def type_decls(lang, path, text):
    """[(name, row1)] of type-like declarations"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    kinds = {'go': {'type_spec'}, 'rs': {'struct_item', 'enum_item', 'trait_item', 'type_item', 'union_item'},
             'ts': {'class_declaration', 'abstract_class_declaration', 'interface_declaration', 'type_alias_declaration', 'enum_declaration'},
             'py': {'class_definition'}}
    kinds['js'] = {'class_declaration'}
    for n, anc in _walk(tree.root_node):
        if n.type in kinds[lang]:
            nn = n.child_by_field_name('name')
            if nn is not None: out.append((_t(nn, src), nn.start_point[0] + 1))
    return out


def calls(lang, path, text):
    """[(name, nargs, row1)] of call expressions"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, _ in _walk(tree.root_node):
        name = None
        args = n.child_by_field_name('arguments')
        if lang == 'go' and n.type == 'call_expression':
            f = n.child_by_field_name('function')
            if f is None: continue
            if f.type == 'identifier': name = _t(f, src)
            elif f.type == 'selector_expression': name = _t(f.child_by_field_name('field'), src)
            elif f.type == 'index_expression' or f.type == 'generic_type':
                m = re.match(r'[\w.]*?(\w+)\s*\[', _t(f, src)); name = m.group(1) if m else None
        elif lang in ('ts', 'js') and n.type in ('call_expression', 'new_expression'):
            f = n.child_by_field_name('function') or n.child_by_field_name('constructor')
            if f is None: continue
            if f.type == 'identifier': name = _t(f, src)
            elif f.type == 'member_expression': name = _t(f.child_by_field_name('property'), src)
        elif lang == 'py' and n.type == 'call':
            f = n.child_by_field_name('function')
            if f is None: continue
            if f.type == 'identifier': name = _t(f, src)
            elif f.type == 'attribute': name = _t(f.child_by_field_name('attribute'), src)
        elif lang == 'rs' and n.type in ('call_expression', 'method_call_expression'):
            if n.type == 'method_call_expression': name = _t(n.child_by_field_name('name'), src)
            else:
                f = n.child_by_field_name('function')
                if f is None: continue
                while f.type == 'generic_function': f = f.child_by_field_name('function')
                if f.type == 'identifier': name = _t(f, src)
                elif f.type == 'scoped_identifier': name = _t(f.child_by_field_name('name'), src)
                elif f.type == 'field_expression': name = _t(f.child_by_field_name('field'), src)
        if name and args is not None:
            k = len([c for c in args.named_children if c.type not in CMT_T])
            out.append((name, k, n.start_point[0] + 1))
    return out


def member_idents(lang, path, text):
    """[(name, row1)] identifiers in member / field / key position"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, anc in _walk(tree.root_node):
        t = n.type
        if lang == 'go':
            if t == 'field_identifier': out.append((_t(n, src), n.start_point[0] + 1))
            elif t == 'keyed_element' and n.children:
                k = n.children[0]
                kk = k.children[0] if k.type == 'literal_element' and k.children else k
                if kk.type in ('identifier', 'interpreted_string_literal'): out.append((_t(kk, src).strip('"'), kk.start_point[0] + 1))
        elif lang in ('ts', 'js'):
            if t in ('property_identifier', 'shorthand_property_identifier'): out.append((_t(n, src), n.start_point[0] + 1))
            elif t == 'pair':
                k = n.child_by_field_name('key')
                if k is not None and k.type == 'string': out.append((_unquote(lang, _t(k, src)), k.start_point[0] + 1))
        elif lang == 'py':
            if t == 'attribute':
                a = n.child_by_field_name('attribute'); out.append((_t(a, src), a.start_point[0] + 1))
            elif t == 'pair':
                k = n.child_by_field_name('key')
                if k is not None and k.type == 'string': out.append((_unquote(lang, _t(k, src)), k.start_point[0] + 1))
        elif lang == 'rs':
            if t == 'field_identifier' or t == 'shorthand_field_identifier': out.append((_t(n, src), n.start_point[0] + 1))
    return [(a, b) for a, b in out if a and re.fullmatch(r'[A-Za-z_]\w*', a)]


def fed_keys(lang, path, text):
    """keys of object / map / struct literals the tests build: [(name, row1)]"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, anc in _walk(tree.root_node):
        t = n.type
        if lang == 'go' and t == 'keyed_element' and n.children:
            k = n.children[0]
            kk = k.children[0] if k.type == 'literal_element' and k.children else k
            if kk.type == 'identifier' or kk.type == 'interpreted_string_literal': out.append(_t(kk, src).strip('"'))
        elif lang in ('ts', 'js') and t == 'pair':
            k = n.child_by_field_name('key')
            if k is not None: out.append(_unquote(lang, _t(k, src)) if k.type == 'string' else _t(k, src))
        elif lang in ('ts', 'js') and t == 'shorthand_property_identifier':
            out.append(_t(n, src))
        elif lang == 'py' and t == 'pair':
            k = n.child_by_field_name('key')
            if k is not None and k.type == 'string': out.append(_unquote(lang, _t(k, src)))
        elif lang == 'rs' and t in ('field_initializer', 'shorthand_field_initializer'):
            k = n.child_by_field_name('field') or (n.children[0] if n.children else None)
            if k is not None: out.append(_t(k, src))
    return [x for x in out if re.fullmatch(r'[A-Za-z_]\w*', x)]


# ------------------------------------------------------------------------------------------------ base text
def _code_globs(lang):
    exts = C.code_ext(lang) if lang not in ('ts', 'js') else C.code_ext('ts') + C.code_ext('js')
    return ['*' + e for e in exts]


def base_blob(task):
    """text of the base code files and JSON data (v3: `git grep ... -- *.ts *.ets *.js *.json *.json5`): the scope of `derivable` and of the
    as-member / UI-text lookups"""
    if hasattr(task, '_blob'): return task._blob
    r = subprocess.run(['git', '-C', task.repo, 'grep', '-I', '-h', '--no-color', '-e', '', 'HEAD', '--'] + _code_globs(task.lang) + ['*.json', '*.json5'],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    blob = r.stdout.decode('utf8', 'replace')[:120_000_000]
    task._blob = blob
    task._base_words = set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', blob))
    task._base_words_ci = {w.lower() for w in task._base_words}
    return blob


def base_words(task):
    base_blob(task); return task._base_words


def add_standards(task, chain):
    """11-26 (user): a public specification the feature implements is a source like the base. The names and values CHAIN.json lists under
    `standards` (each with the document and section that define them; the review checks the citation) count as held by the base, so the
    tests may use them without problem.md stating them. A function or class the reference declares stays an interface fact (gate standards_names)."""
    names = [n.strip() for x in (chain.get('standards') or []) if isinstance(x, dict) for n in (x.get('names') or []) if isinstance(n, str) and n.strip()]
    if not names or getattr(task, '_std_added', False): return
    base_blob(task); base_all(task)
    txt = '\n' + '\n'.join('"%s"' % n for n in names) + '\n'
    words = set(re.findall(r'[A-Za-z_$][\w$]*', ' '.join(names)))
    task._blob += txt; task._base_words |= {w for w in words if '$' not in w}
    task._base_words_ci |= {w.lower() for w in words}
    task._all_blob += txt; task._all_words |= words | set(names)
    task._std_added = True


def gate_standards_names(g):
    names = {n.strip() for x in (g.chain.get('standards') or []) if isinstance(x, dict) for n in (x.get('names') or []) if isinstance(n, str)}
    own = sorted(names & g.declared_names())
    return 'standards_names', not own, ('`standards` lists functions or classes the reference declares: %s -- a caller needs them as interface facts: list them under '
                                        '`public` instead' % own[:8])


PUBLIC_RULE = re.compile(r"\b(must|should|shall|instead|unless|otherwise|throws?|thrown|raises?|rejects?|warns?|warning|logs?|logged|fails?)\b", re.I)


def gate_public_what_plain(g):
    """11-26 (valibot802s: `force` "when true, an unsupported conversion logs a warning instead of throwing"): a `public` entry gives a caller's
    interface facts (inputs in order, what an omitted input means, the shape of the result); a behaviour rule written there reaches the statement
    without a basis, so it belongs in a requirement whose basis the review checks"""
    # message detail: every rule word of the entry (the decision stays PUBLIC_RULE.search, findall is non-empty exactly when it matches)
    bad = ['%s: %s' % (x.get('name'), sorted({w.lower() for w in PUBLIC_RULE.findall(str(x.get('what') or ''))})) for x in (g.chain.get('public') or [])
           if isinstance(x, dict) for m in [PUBLIC_RULE.search(str(x.get('what') or ''))] if m]
    return 'public_what_plain', not bad, ('`public` entries state behaviour rules in `what`: %s -- these whole words (any case) mark a rule and may not appear '
                                         'in `what`: must, should, shall, instead, unless, otherwise, throw, throws, thrown, raise, raises, reject, rejects, '
                                         'warn, warns, warning, log, logs, logged, fail, fails. `what` gives inputs in order, what an omitted input '
                                         'means and the shape of the result; write the rule as a requirement with its basis' % bad[:6])


def base_all(task):
    """v3 BaseRepo: words of every base text file and every path segment (and its stem); `contains` searches every base text file"""
    if hasattr(task, '_all_blob'): return task._all_blob, task._all_words
    r = subprocess.run(['git', '-C', task.repo, 'grep', '-I', '-h', '--no-color', '-e', '', 'HEAD'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    blob = r.stdout.decode('utf8', 'replace')[:200_000_000]
    words = set(re.findall(r'[A-Za-z_$][\w$]*', blob))
    paths = subprocess.run(['git', '-C', task.repo, 'ls-tree', '-r', '-t', '--name-only', 'HEAD'], stdout=subprocess.PIPE).stdout.decode('utf8', 'replace').split('\n')
    for rel in paths:
        for seg in re.split(r'[/\\]', rel):
            if not seg: continue
            words.add(seg); words.add(seg.split('.')[0]); words.update(re.findall(r'[A-Za-z_$][\w$]*', seg))
    task._all_blob, task._all_words = blob, words
    return blob, words


def repo_grep(task, args):
    """git grep over the base commit; -> CompletedProcess"""
    return subprocess.run(['git', '-C', task.repo, 'grep'] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def base_decl_names(task):
    """names the base declares as functions/methods/types somewhere, -> {name: set(paths)}; cached"""
    if hasattr(task, '_decl_index'): return task._decl_index
    pat = {'go': r'^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)|^\s*type\s+([A-Za-z_]\w*)',
           'rs': r'\bfn\s+([A-Za-z_]\w*)|\b(?:struct|enum|trait)\s+([A-Za-z_]\w*)',
           'py': r'^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)|^\s*class\s+([A-Za-z_]\w*)',
           'ts': r'\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)|\bclass\s+([A-Za-z_$][\w$]*)|^\s*(?:(?:public|private|protected|static|async|override|abstract)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::[^{;=]+)?\{'}
    pat['js'] = pat['ts']
    r = subprocess.run(['git', '-C', task.repo, 'grep', '-I', '-n', '--no-color', '-E', '-e', pat[task.lang].replace('\\s', '[[:space:]]').replace('\\w', '[[:alnum:]_]'), 'HEAD', '--'] + _code_globs(task.lang),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    idx = collections.defaultdict(set)
    funcs = set()                                    # names declared as functions or methods (group 2 is the type/class group)
    rx = re.compile(pat[task.lang], re.M)
    for line in r.stdout.decode('utf8', 'replace').splitlines():
        parts = line.split(':', 3)
        if len(parts) < 4: continue
        path, text = parts[1], parts[3]
        for m in rx.finditer(text):
            for gi, g in enumerate(m.groups()):
                if g and g not in ('if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'constructor'):
                    idx[g].add(path)
                    if gi != 1: funcs.add(g)
    task._decl_index = idx
    task._decl_funcs = funcs
    return idx


def base_func_names(task):
    base_decl_names(task); return task._decl_funcs


# ------------------------------------------------------------------------------------------------ context
IMPORT_LINE_RE = re.compile(r'(?m)^\s*(?:from\s+[\w.]+\s+import\b.*|import\s+[\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+(?:\s+as\s+\w+)?)*\s*$|import\s.*\bfrom\s*[\'"][^\'"]+[\'"];?\s*$|use\s+[\w:]+.*;\s*$)')
STR_LIT_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'|`[^`]*`')
TEST_PATH_RE = re.compile(r'(^|/)(tests?|benchmark|__tests__)/|_test\.go$|\.(test|spec)\.')
PATH_SPAN_RE = re.compile(r'\.(?:[cm]?[jt]sx?|py|go|rs|json5?|ya?ml|toml|md|txt)$')


class G:
    """derived data shared by the gates"""

    def __init__(self, task, chain, steps, ptext, ttexts, gold_files, gold_added, sel_all):
        self.task, self.chain, self.steps, self.ptext = task, chain, steps, ptext
        self.lang = task.lang
        self.gold_files, self.gold_added, self.sel_all = gold_files, gold_added, sel_all
        self.ttexts = ttexts
        self.tcode = {f: blank_comments(self.lang, f, t) for f, t in ttexts.items()}
        self.tall = '\n'.join(self.tcode.values())                       # v3 `code`: the tests without comments
        self.tunit = collections.defaultdict(list)                       # test unit -> files
        for f in ttexts:
            m = re.search(r'(?i)(?:^|[/_.])(s\d+|e2e|keep)(?:[/_.]|$)', f)
            if m: self.tunit[m.group(1).upper()].append(f)
        self.changed_paths = sorted(p for p in gold_files if p in gold_added)
        self.unit_paths = {u['path'] for u in task.units.values()}
        self.add_lines = {}                                              # path -> list of added line texts (code files)
        self.add_all_lines = []                                          # v3 `add`: every added line of the reference (code and data)
        add_nc_lines = []
        for p, txt in gold_files.items():
            if txt is None or p not in gold_added or TEST_PATH_RE.search(p): continue
            lines = txt.split('\n')
            al = [lines[i - 1] for i in sorted(gold_added[p]) if 0 < i <= len(lines)]
            self.add_all_lines += al
            if p.endswith(C.code_ext(self.lang)):
                self.add_lines[p] = al
                nc = blank_comments(self.lang, p, txt).split('\n')
                add_nc_lines += [nc[i - 1] for i in sorted(gold_added[p]) if 0 < i <= len(nc)]
            else:
                add_nc_lines += al
        self.add_txt = '\n'.join('\n'.join(ls) for ls in self.add_lines.values())
        self.add = '\n'.join(self.add_all_lines)
        self.add_nocomment = '\n'.join(add_nc_lines)
        self.base_src = {p: (task.base_read(task.gold_files.get(p, {}).get('old_path', p)) or '') for p in gold_files}
        self.scope_words = set()                                         # v3 base_txt: words of the changed files' base text
        for t in self.base_src.values(): self.scope_words |= set(re.findall(r'[A-Za-z_$][\w$]*', t))
        self.scope_members = set()                                       # v3 scope_txt: names the base uses as member, key or string in those files
        for t in self.base_src.values():
            self.scope_members |= set(re.findall(r'\.([A-Za-z_$][\w$]*)', t)) | set(re.findall(r'\b([A-Za-z_$][\w$]*)\??\s*:(?!:)', t)) | \
                set(re.findall(r'[\'"]([A-Za-z_$][\w$]*)[\'"]', t))
        self.base_paths = set(subprocess.run(['git', '-C', task.repo, 'ls-tree', '-r', '--name-only', 'HEAD'], stdout=subprocess.PIPE).stdout.decode().split('\n'))
        self.blob = base_blob(task)
        self.bwords = task._base_words
        self.bwords_ci = task._base_words_ci
        self.spans = re.findall(r'`([^`]+)`', ptext)
        # v3: coded = every word in backticks; path_only = words that appear only inside backticked file paths;
        # sig_param_only = words appearing only inside parameter lists of backticked signatures `fn(a, b)`
        self.coded = {w for c in self.spans for w in re.findall(r'[A-Za-z_$][\w$]*', c)}
        is_path = lambda c: '/' in c or PATH_SPAN_RE.search(c) is not None
        self.path_only = {w for c in self.spans if is_path(c) for w in re.findall(r'[A-Za-z_$][\w$]*', c)} - \
            {w for c in self.spans if not is_path(c) for w in re.findall(r'[A-Za-z_$][\w$]*', c)}
        no_sig_args = [re.sub(r'([A-Za-z_$][\w$]*)\s*\([^()]*\)', r'\1()', c) for c in self.spans if not is_path(c)]
        self.sig_param_only = (self.coded - self.path_only) - {w for c in no_sig_args for w in re.findall(r'[A-Za-z_$][\w$]*', c)}
        self.backt = self.coded
        # 11-12 (fastapi16403p RCA): a backticked span that the reference's added code holds inside a string literal (the whole literal or one token of it:
        # `http.server.active_requests`, `REDACTED`, `none`) is a string value, not a name; its words count as string values where the reference never
        # uses them as bare identifiers (12-02: comments excluded via add_nocomment so comment words never masquerade as bare code identifiers)
        lits = STR_LIT_RE.findall(self.add)
        nostr = STR_LIT_RE.sub('""', IMPORT_LINE_RE.sub('', self.add_nocomment))     # module paths of import lines and comments are no identifiers
        bare = lambda w: re.search(r'(?<![\w$])%s(?![\w$])' % re.escape(w), nostr) is not None
        self.str_spans = {c for c in set(self.spans) if c.strip() and any(re.search(r'(?<![\w$])%s(?![\w$])' % re.escape(c), l) for l in lits)
                          and not (re.fullmatch(r'[A-Za-z_$][\w$]*', c) and bare(c))}
        self.str_words = {w for c in self.str_spans for w in re.findall(r'[A-Za-z_$][\w$]*', c) if not bare(w)}
        self.prose_ci = ptext.lower()
        self._tp = None
        self.tp_info = {}
        self._decls = None
        self.fn_cache = {}
        self._calls = None

    # reference declarations in added lines
    def decls(self):
        if self._decls is None:
            d = {}
            for p, txt in self.gold_files.items():
                if txt is None or p not in self.gold_added or not p.endswith(C.code_ext(self.lang)) or TEST_PATH_RE.search(p): continue
                rows = self.gold_added[p]
                for f in self.funcs(p):
                    if f['nrow'] in rows or f['r0'] in rows:
                        d.setdefault(f['name'], dict(kind='method' if f['is_method'] else 'func', path=p, qual=f['qual'], params=f['params'], row=f['nrow']))
                for name, row, cls in type_decls_k(self.lang, p, txt):
                    if row in rows: d.setdefault(name, dict(kind='class' if cls else 'type', path=p, qual=name, params=[], row=row))
            self._decls = d
        return self._decls

    def declared_names(self):
        """v3 declared_names: functions, methods and classes (class / struct / interface; not enums or type aliases) the reference declares"""
        return {n for n, d in self.decls().items() if d['kind'] in ('func', 'method', 'class') and n not in ('constructor', '__init__', 'new')}

    def funcs(self, p):
        if p not in self.fn_cache: self.fn_cache[p] = functions(self.lang, p, self.gold_files[p])
        return self.fn_cache[p]

    def derivable(self, name):
        """v3: a name the base code or data holds (also ignoring case), or a word of problem.md; 11-12: or public vocabulary of an imported third-party package"""
        return name in self.bwords or name.lower() in self.bwords_ci or re.search(r'\b%s\b' % re.escape(name.lower()), self.prose_ci) is not None or \
            name in self.tp_names()

    def tp_names(self):
        """11-12: names defined in the installed sources of the third-party packages the reference's added code or the tests import (read from the task
        image, tpvocab.py), minus every name the reference itself declares: those stay reference-only"""
        if self._tp is None:
            try:
                import tpvocab
                names, params, self.tp_info = tpvocab.vocab(self.task.image, self.lang, self.task.profile.get('workdir', '/src'), tpvocab.specs_of(self))
            except Exception as e:
                names, params, self.tp_info = set(), set(), {'error': '%s: %s' % (type(e).__name__, str(e)[:160])}
            self._tp = set(names) - set(self.decls())
            # keyword parameters of third-party functions, minus every parameter name the reference's own signatures declare
            own = {a for m in re.finditer(r'(?ms)\bdef\s+\w+\s*\((.*?)\)\s*(?:->[^:\n]*)?:', self.add) for a in re.findall(r'([A-Za-z_]\w*)\s*[:=,)]', m.group(1) + ')')}
            self._tp_params = set(params) - own - set(self.decls())
        return self._tp

    def tp_kwarg(self, name):
        """11-12: the tests pass `name=` as a keyword argument and `name` is a keyword parameter of an imported third-party function (not of the reference)"""
        self.tp_names()
        return name in self._tp_params and re.search(r'[(,]\s*%s\s*=(?!=)' % re.escape(name), self.tall) is not None

    def test_calls(self):
        if self._calls is None:
            self._calls = [c for f, t in self.tcode.items() for c in calls(self.lang, f, t)]
        return self._calls

    def test_defined(self):
        """v3 test_defined: functions, classes, methods, variables and object-literal methods the tests define themselves"""
        out = set()
        for f, t in self.tcode.items():
            out |= {x['name'] for x in functions(self.lang, f, t)} | {n for n, _ in type_decls(self.lang, f, t)} | test_vars(self.lang, f, t)
        return out - {'if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'test', 'it', 'describe'}

    def base_decl_elsewhere(self, n):
        """v3: the base declares the name in a file the PR leaves unchanged (an existing API of that name)"""
        idx = base_decl_names(self.task)
        return n in idx and bool(idx[n] - self.unit_paths)


def type_decls_k(lang, path, text):
    """[(name, row1, class_like)]: class_like = class / struct / interface / trait (v3 declared_names), not enums or aliases"""
    out = []
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, anc in _walk(tree.root_node):
        t = n.type
        cls = None
        if lang in ('ts', 'js'):
            if t in ('class_declaration', 'abstract_class_declaration', 'interface_declaration', 'class'): cls = True
            elif t in ('type_alias_declaration', 'enum_declaration'): cls = False
        elif lang == 'py':
            if t == 'class_definition': cls = True
        elif lang == 'go':
            if t == 'type_spec':
                ty = n.child_by_field_name('type'); cls = ty is not None and ty.type in ('struct_type', 'interface_type')
            elif t == 'type_alias': cls = False
        elif lang == 'rs':
            if t in ('struct_item', 'trait_item', 'union_item'): cls = True
            elif t in ('enum_item', 'type_item'): cls = False
        if cls is None: continue
        nn = n.child_by_field_name('name')
        if nn is not None: out.append((_t(nn, src), nn.start_point[0] + 1, cls))
    return out


def test_vars(lang, path, text):
    """variable names and object-literal methods a test file declares"""
    out = set()
    try: src, tree = _parse(lang, path, text)
    except Exception: return out
    for n, _ in _walk(tree.root_node):
        t = n.type
        if lang in ('ts', 'js'):
            if t == 'variable_declarator':
                nm = n.child_by_field_name('name')
                if nm is not None and nm.type == 'identifier': out.add(_t(nm, src))
            elif t == 'pair':
                v = n.child_by_field_name('value'); k = n.child_by_field_name('key')
                if v is not None and k is not None and v.type in ('arrow_function', 'function_expression', 'function'): out.add(_unquote(lang, _t(k, src)))
            elif t == 'method_definition' and n.parent is not None and n.parent.type == 'object':
                nm = n.child_by_field_name('name')
                if nm is not None: out.add(_t(nm, src))
        elif lang == 'py':
            if t == 'assignment':
                l = n.child_by_field_name('left')
                if l is not None and l.type == 'identifier': out.add(_t(l, src))
        elif lang == 'go':
            if t == 'short_var_declaration':
                l = n.child_by_field_name('left')
                for c in (l.named_children if l is not None else []):
                    if c.type == 'identifier': out.add(_t(c, src))
            elif t == 'var_spec':
                for c in n.children_by_field_name('name'): out.add(_t(c, src))
        elif lang == 'rs':
            if t == 'let_declaration':
                pat = n.child_by_field_name('pattern')
                if pat is not None and pat.type == 'identifier': out.add(_t(pat, src))
    return out


def word_in(tok, text):
    return re.search(r'(?<![\w$])' + re.escape(tok) + r'(?![\w$])', text) is not None


def titles_of(lang, text):
    if lang == 'go': return re.findall(r't\.Run\(\s*"([^"]+)"', text)
    if lang in ('ts', 'js'): return [m[1] for m in re.findall(r'\b(?:test|it)(?:\.\w+)?\s*\(\s*([\'"`])(.*?)\1', text)]
    if lang == 'py': return re.findall(r'^\s*(?:async\s+)?def\s+(test_\w+)', text, re.M)
    return re.findall(r'#\[test\]\s*(?:#\[[^\]]*\]\s*)*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)', text)


# ------------------------------------------------------------------------------------------------ core vocabulary (v3 tools/data/vocab_core.txt)
def _py_core():
    import builtins, keyword
    s = set(dir(builtins)) | set(keyword.kwlist)
    for t in (str, bytes, bytearray, list, dict, set, frozenset, tuple, int, float, complex, object, type, BaseException, Exception, range, memoryview):
        s |= set(dir(t))
    s |= set('self cls args kwargs pytest raises fixture mark parametrize approx monkeypatch tmp_path capsys caplog unittest TestCase setUp tearDown '
             'assertEqual assertTrue assertFalse assertIn assertIs assertIsNone assertIsNotNone assertRaises assertAlmostEqual assertNotEqual mock patch MagicMock '
             'os sys re json typing collections itertools functools dataclasses dataclass field asdict Optional List Dict Any Union Tuple Callable Iterable '
             'Iterator Sequence Mapping Set FrozenSet Type Literal Protocol TypeVar Generic NamedTuple defaultdict OrderedDict Counter deque namedtuple path '
             'pathlib Path importlib import_module reload asyncio await async abc abstractmethod property staticmethod classmethod enum Enum IntEnum'.split())
    return s


_JS_CORE = set('''abstract any as async await boolean break case catch class const constructor continue debugger declare default delete do else enum export extends
false finally for from function get if implements import in instanceof interface is keyof let module namespace never new null number object of package private
protected public readonly require return set static string super switch symbol this throw true try type typeof undefined unique unknown var void while with yield
Array Object String Number Boolean Symbol BigInt Map Set WeakMap WeakSet Promise Date RegExp Error TypeError RangeError SyntaxError JSON Math Reflect Proxy Intl
Buffer console process globalThis window document setTimeout clearTimeout setInterval clearInterval queueMicrotask structuredClone
length push pop shift unshift slice splice concat join reverse sort indexOf lastIndexOf includes find findIndex findLast findLastIndex filter map reduce
reduceRight forEach some every flat flatMap fill keys values entries from isArray at copyWithin toSorted toReversed toSpliced with
charAt charCodeAt codePointAt endsWith startsWith padStart padEnd repeat replace replaceAll search split substring substr toLowerCase toUpperCase trim trimStart
trimEnd normalize localeCompare match matchAll fromCharCode fromCodePoint raw toString toFixed toPrecision valueOf toJSON toISOString getTime now parse stringify
assign create defineProperty freeze isFrozen getOwnPropertyNames getPrototypeOf hasOwnProperty hasOwn fromEntries
get set has delete clear size add then catch finally resolve reject all allSettled race any
floor ceil round abs max min pow sqrt random trunc sign log exp sin cos tan atan2 hypot PI
isNaN isFinite parseInt parseFloat isInteger MAX_SAFE_INTEGER MIN_SAFE_INTEGER EPSILON NaN Infinity
message name stack cause code prototype call apply bind arguments
describe it test expect beforeEach afterEach beforeAll afterAll vi jest mock fn spyOn mockReturnValue mockResolvedValue mockImplementation toHaveBeenCalled
toHaveBeenCalledWith toHaveBeenCalledTimes toBe toEqual toStrictEqual toBeTruthy toBeFalsy toBeNull toBeUndefined toBeDefined toContain toContainEqual toHaveLength
toHaveProperty toMatch toMatchObject toThrow toThrowError toBeGreaterThan toBeGreaterThanOrEqual toBeLessThan toBeLessThanOrEqual toBeCloseTo toBeInstanceOf
resolves rejects not assert ok equal strictEqual deepEqual deepStrictEqual notEqual notStrictEqual throws doesNotThrow match rejects fail
default exports module __dirname __filename'''.split())
_GO_CORE = set('''break case chan const continue default defer else fallthrough for func go goto if import interface map package range return select struct switch type var
bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 rune string uint uint8 uint16 uint32 uint64 uintptr any comparable
true false iota nil append cap clear close complex copy delete imag len make max min new panic print println real recover
testing Run Errorf Error Fatal Fatalf Fatalln Log Logf Helper Skip Skipf Cleanup Parallel TempDir Setenv Name Failed FailNow Fail
fmt Sprintf Printf Println Sprint Sprintln Errorf Fprintf Stringer String strings Contains HasPrefix HasSuffix Split Join TrimSpace Trim TrimPrefix TrimSuffix
Replace ReplaceAll ToLower ToUpper Index Fields Repeat Builder WriteString errors New Is As Unwrap Join bytes Buffer Equal reflect DeepEqual TypeOf ValueOf
sort Slice Strings Ints strconv Itoa Atoi FormatInt ParseInt ParseFloat Quote time Now Since Duration Second Millisecond After Sleep context Background
WithCancel WithTimeout TODO sync Mutex RWMutex WaitGroup Lock Unlock Add Done Wait Once io Reader Writer EOF ReadAll os Getenv slices maps Keys Values
require assert NoError Nil NotNil True False Len Empty NotEmpty ElementsMatch Grow WriteByte WriteRune Bytes Cap Reset'''.split())
_RS_CORE = set('''as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super
trait true type unsafe use where while i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize f32 f64 bool char str String Vec Option Some None Result Ok Err
Box Rc Arc RefCell Cell HashMap HashSet BTreeMap BTreeSet VecDeque Default Clone Copy Debug Display PartialEq Eq PartialOrd Ord Hash From Into TryFrom TryInto
Iterator IntoIterator AsRef Send Sync Sized Drop Fn FnMut FnOnce std core alloc fmt io collections sync
unwrap expect unwrap_or unwrap_or_else unwrap_or_default unwrap_err is_some is_none is_ok is_err ok err map map_err and_then or_else ok_or ok_or_else
iter iter_mut into_iter collect len is_empty push pop insert remove get get_mut contains contains_key keys values entry or_insert or_default extend
clone to_string to_owned as_str as_ref as_mut borrow borrow_mut into from new default with_capacity first last sort sort_by sort_by_key dedup retain
filter filter_map find position any all count sum fold enumerate zip rev chain take skip next peekable chars bytes lines split trim starts_with ends_with
replace to_lowercase to_uppercase parse format fmt write writeln println print eprintln panic assert assert_eq assert_ne debug_assert vec matches todo
unimplemented unreachable test cfg derive Formatter'''.split())


def core_vocab(lang):
    if lang == 'py':
        global _PYC
        try: return _PYC
        except NameError: _PYC = _py_core(); return _PYC
    return {'ts': _JS_CORE, 'js': _JS_CORE, 'go': _GO_CORE, 'rs': _RS_CORE}[lang]


# ------------------------------------------------------------------------------------------------ no_ref_names (v3 tools/leak_check.py + _refscan.py)
MIN_NAME, MIN_VALUE = 3, 4
UNIT_VALUE = re.compile(r'^(#[0-9a-fA-F]{3,8}|[\d.]+(%|vp|fp|px|lpx|ms|s)?|rgba?\(.*\)|\s*)$')
GENERIC_VALUES = {'utf8', 'utf-8', 'ascii', 'base64', 'hex', 'latin1', 'binary', 'ucs2', 'utf16le', 'base64url',
                  'GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS', 'Content-Type', 'Content-Length',
                  'application/json', 'text/plain', 'text/html', 'undefined', 'object', 'function', 'string',
                  'number', 'boolean', 'symbol', 'bigint', 'true', 'false', 'null', 'none', 'auto', 'center',
                  'start', 'end', 'left', 'right', 'top', 'bottom', 'default', 'error', 'success', 'hidden',
                  'visible', 'bold', 'normal', 'test', 'data', 'value', 'name', 'type', 'text'}
IDENT_RE = re.compile(r'[A-Za-z_$][\w$]*')
ID_T = set(C.tsdefs.IDENT) | {'identifier', 'type_identifier', 'field_identifier', 'property_identifier', 'shorthand_field_identifier'}
_ESC = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.S)


def unescape(s):
    def rep(m):
        e = m.group(1)
        if e[0] == 'u' and len(e) > 1:
            try: return chr(int(e[2:-1] if e[1] == '{' else e[1:], 16))
            except ValueError: return e
        if e[0] == 'x' and len(e) == 3:
            try: return chr(int(e[1:], 16))
            except ValueError: return e
        return {'n': '\n', 't': '\t', 'r': '\r', '0': '\0', 'b': '', 'f': '', 'v': ''}.get(e, e)
    return _ESC.sub(rep, s)


def code_shaped(tok):
    return bool(re.search(r'[a-z][A-Z]|_|\d|[.\-/]', tok)) or (tok.isupper() and len(tok) > 3)


def split_segments(s):
    return set(x for x in re.split(r'[^\w$]+', s) if x)


def _inside_fn(lang, anc):
    return any(a.type in ANY_FN_T[lang] for a in anc)


def _name_role(lang, n, anc, src):
    """v3 _refscan roles: member | own | decl | local | key | destructure | ref"""
    p = anc[-1] if anc else None
    if p is None: return 'ref'
    pt = p.type
    if lang in ('ts', 'js'):
        if pt == 'member_expression' and _same(p.child_by_field_name('property'), n):
            o = p.child_by_field_name('object')
            return 'own' if o is not None and o.type in ('this', 'super') else 'member'
        if pt == 'pair' and _same(p.child_by_field_name('key'), n): return 'key'
        if n.type == 'shorthand_property_identifier': return 'key'
        if n.type == 'shorthand_property_identifier_pattern' or (pt == 'pair_pattern' and _same(p.child_by_field_name('key'), n)): return 'destructure'
        if pt == 'method_definition' and _same(p.child_by_field_name('name'), n):
            return 'key' if len(anc) >= 2 and anc[-2].type == 'object' else 'decl'
        if pt in ('function_declaration', 'generator_function_declaration', 'class_declaration', 'abstract_class_declaration', 'interface_declaration',
                  'type_alias_declaration', 'enum_declaration', 'public_field_definition', 'field_definition', 'property_signature', 'method_signature',
                  'abstract_method_signature', 'class', 'enum_assignment') and (_same(p.child_by_field_name('name'), n) or _same(p.child_by_field_name('property'), n)):
            return 'decl'
        if pt == 'enum_body': return 'decl'
        if pt == 'variable_declarator' and _same(p.child_by_field_name('name'), n): return 'local' if _inside_fn(lang, anc) else 'decl'
        return 'ref'
    if lang == 'py':
        if pt == 'attribute' and _same(p.child_by_field_name('attribute'), n):
            o = p.child_by_field_name('object')
            return 'own' if o is not None and _t(o, src) in ('self', 'cls') else 'member'
        if pt in ('function_definition', 'class_definition') and _same(p.child_by_field_name('name'), n): return 'decl'
        if pt == 'keyword_argument' and _same(p.child_by_field_name('name'), n): return 'key'
        if pt == 'assignment' and _same(p.child_by_field_name('left'), n): return 'local' if _inside_fn(lang, anc) else 'decl'
        return 'ref'
    if lang == 'go':
        if pt == 'selector_expression' and _same(p.child_by_field_name('field'), n): return 'member'
        if pt in ('field_declaration', 'method_elem', 'method_spec') and n.type == 'field_identifier': return 'decl'
        if pt in ('function_declaration', 'method_declaration', 'type_spec', 'type_alias', 'const_spec', 'package_clause') and n.type in ('identifier', 'field_identifier', 'type_identifier', 'package_identifier'):
            return 'decl'
        if pt == 'var_spec': return 'local' if _inside_fn(lang, anc) else 'decl'
        if pt == 'keyed_element' and p.children and _same(p.children[0], n): return 'key'
        if pt == 'literal_element' and len(anc) >= 2 and anc[-2].type == 'keyed_element' and anc[-2].children and _same(anc[-2].children[0], p): return 'key'
        if pt == 'expression_list' and len(anc) >= 2 and anc[-2].type == 'short_var_declaration' and _same(anc[-2].child_by_field_name('left'), p): return 'local'
        return 'ref'
    if lang == 'rs':
        if pt == 'field_expression' and _same(p.child_by_field_name('field'), n):
            o = p.child_by_field_name('value')
            return 'own' if o is not None and o.type == 'self' else 'member'
        if pt == 'scoped_identifier' and _same(p.child_by_field_name('name'), n): return 'member'
        if pt in ('function_item', 'function_signature_item', 'struct_item', 'enum_item', 'enum_variant', 'trait_item', 'type_item', 'const_item', 'static_item',
                  'mod_item', 'union_item', 'field_declaration', 'macro_definition') and _same(p.child_by_field_name('name'), n):
            return 'decl'
        if pt in ('field_initializer', 'shorthand_field_initializer'): return 'key'
        if pt in ('field_pattern', 'shorthand_field_pattern'): return 'destructure'
        if pt == 'let_declaration' and _same(p.child_by_field_name('pattern'), n): return 'local'
        return 'ref'
    return 'ref'


def _same(a, b):
    return a is not None and b is not None and a.start_byte == b.start_byte and a.end_byte == b.end_byte and a.type == b.type


def _import_string(lang, n, anc, src):
    """the string node is a module specifier (import source, require/import() argument, Go import path)"""
    p = anc[-1] if anc else None
    if p is None: return False
    if lang in ('ts', 'js'):
        if p.type in ('import_statement', 'export_statement'): return True
        if p.type == 'arguments' and len(anc) >= 2 and anc[-2].type == 'call_expression':
            f = anc[-2].child_by_field_name('function')
            return f is not None and re.search(r'(?:^|\.)(require|import|resolve)$', _t(f, src)) is not None
        return False
    if lang == 'go': return p.type == 'import_spec'
    return False


def _repo_roots(g):
    """top-level module names of the repository (Python packages/modules, Go module path) for telling external APIs apart"""
    if hasattr(g, '_roots'): return g._roots
    roots = set()
    for p in g.base_paths | set(g.gold_files):
        parts = p.split('/')
        for i, seg in enumerate(parts[:3]):
            roots.add(seg.split('.')[0])
    gomod = re.search(r'(?m)^module\s+(\S+)', g.task.base_read('go.mod') or '') if g.lang == 'go' else None
    g._roots = (roots, gomod.group(1) if gomod else None)
    return g._roots


def external_aliases(g, tree, src):
    """names a file binds to modules outside the repository (stdlib, third party): members read through them are external API vocabulary,
    the language-neutral counterpart of v3's core vocabulary of platform names"""
    lang, out = g.lang, set()
    roots, gomod = _repo_roots(g)
    for n, _ in _walk(tree.root_node):
        if lang == 'go' and n.type == 'import_spec':
            path = _unquote(lang, _t(n.child_by_field_name('path'), src))
            if gomod and (path == gomod or path.startswith(gomod + '/')): continue
            nm = n.child_by_field_name('name')
            out.add(_t(nm, src) if nm is not None else path.split('/')[-1])
        elif lang == 'py' and n.type in ('import_statement', 'import_from_statement'):
            mod = n.child_by_field_name('module_name') if n.type == 'import_from_statement' else None
            if mod is not None:
                top = _t(mod, src).lstrip('.').split('.')[0]
                if not top or top in roots or _t(mod, src).startswith('.'): continue
                for c in n.named_children:
                    if not _same(c, mod) and c.type in ('dotted_name', 'aliased_import'): out.add(_t(c, src).split(' as ')[-1].strip())
            else:
                for c in n.named_children:
                    t = _t(c, src); top = t.split(' as ')[0].split('.')[0].strip()
                    if top and top not in roots: out.add(t.split(' as ')[-1].strip().split('.')[0])
        elif lang in ('ts', 'js') and n.type == 'import_statement':
            srcn = n.child_by_field_name('source')
            if srcn is None or _unquote(lang, _t(srcn, src)).startswith(('.', '/', '@/', '~/')): continue
            cl = next((c for c in n.named_children if c.type == 'import_clause'), None)
            if cl is not None: out |= {_t(x, src) for x, _ in _walk(cl) if x.type == 'identifier'}
        elif lang == 'rs' and n.type == 'use_declaration':
            t = _t(n, src)
            m = re.match(r'use\s+(std|core|alloc)\b', t)
            if m: out |= set(re.findall(r'\b([A-Za-z_]\w*)\s*(?:[,};]|$)', t))
    if lang == 'rs': out |= {'std', 'core', 'alloc'}
    return out


def _receiver(lang, n, anc, src):
    """identifier text of the object a member is read on, or ''"""
    p = anc[-1] if anc else None
    if p is None: return ''
    o = {'ts': 'object', 'js': 'object', 'py': 'object', 'go': 'operand', 'rs': 'value'}[lang]
    if lang == 'rs' and p.type == 'scoped_identifier': o = 'path'
    x = p.child_by_field_name(o)
    if x is None: return ''
    if lang == 'rs' and x.type == 'scoped_identifier': return _t(x, src).split('::')[0]
    return _t(x, src) if x.type in ('identifier', 'package_identifier', 'crate', 'self') else ''


def scan_reference(g):
    """v3 _refscan.scan_reference: names {token: {roles, kinds, at}} and values {text: at} the reference introduces (absent from the base)"""
    task, lang = g.task, g.lang
    blob, bwords = base_all(task)
    core = core_vocab(lang)
    names, values, strs = {}, {}, []

    tp = g.tp_names()

    def add_name(tok, kind, role, at):
        if len(tok) < MIN_NAME or tok.isdigit() or tok in bwords or tok in tp: return
        if kind == 'code' and tok in core: return
        d = names.setdefault(tok, {'roles': set(), 'kinds': set(), 'at': at})
        d['roles'].add(role); d['kinds'].add(kind)

    def add_value(v, at):
        s = unescape(v).strip()
        if len(s) < MIN_VALUE or not re.search(r'[^\W\d_]', s) or UNIT_VALUE.match(s) or s in GENERIC_VALUES: return
        if IDENT_RE.fullmatch(s) and (s in core or s in bwords): return
        if v in blob or s in blob: return
        values.setdefault(s, at)

    for p, txt in sorted(g.gold_files.items()):
        if txt is None or p not in g.gold_added or TEST_PATH_RE.search(p): continue
        rows = g.gold_added[p]
        if p not in g.base_paths and task.gold_files.get(p, {}).get('status') == 'A':
            add_name(os.path.basename(p).split('.')[0], 'file', 'file', '%s:0' % p)
        if p.endswith(('.json', '.json5')):
            lines = txt.split('\n')
            for r in rows:
                if 0 < r <= len(lines):
                    for k in re.findall(r'["\']?([A-Za-z_$][\w$]*)["\']?\s*:', lines[r - 1]): add_name(k, 'json_key', 'key', '%s:%d' % (p, r))
            continue
        if not p.endswith(C.code_ext(lang)): continue
        try: src, tree = _parse(lang, p, txt)
        except Exception: continue
        ext = external_aliases(g, tree, src)
        for n, anc in _walk(tree.root_node):
            row = n.start_point[0] + 1
            if row not in rows: continue
            if n.type in ID_T and n.child_count == 0:
                role = _name_role(lang, n, anc, src)
                if role == 'member' and _receiver(lang, n, anc, src) in ext: continue        # external API vocabulary (strings.IndexByte, os.path.join)
                add_name(_t(n, src), 'code', role, '%s:%d' % (p, row))
            elif n.type in STR_T[lang] and n.is_named and not (lang == 'py' and any(a.type == 'string' for a in anc)):
                if _import_string(lang, n, anc, src) or any(a.type in ('import_statement', 'import_from_statement', 'import_spec', 'use_declaration') for a in anc): continue
                strs.append((_unquote(lang, _t(n, src)), '%s:%d' % (p, row)))
    for v, at in strs:
        if IDENT_RE.fullmatch(v) and v in names: names[v]['roles'].add('string'); continue
        add_value(v, at)
    for v in list(values):
        if IDENT_RE.fullmatch(v) and v in names: values.pop(v)
    for tok in list(names):                     # tokens seen only as locals / bare references (params, locals, external globals)
        if names[tok]['roles'] <= {'local', 'ref', 'string'} and not (names[tok]['kinds'] - {'code'}): names.pop(tok)
    return names, values


def scan_tests(g):
    """v3 _refscan.scan_test: occurrences [dict(kind=member|key|destructure|string|regex|import, text, file, line)] in the tests (comments excluded)"""
    lang, out = g.lang, []
    for f, text in sorted(g.ttexts.items()):
        try: src, tree = _parse(lang, f, text)
        except Exception: continue
        for n, anc in _walk(tree.root_node):
            if any(a.type in CMT_T for a in anc) or n.type in CMT_T: continue
            row = n.start_point[0] + 1
            if n.type in ID_T and n.child_count == 0:
                role = _name_role(lang, n, anc, src)
                if role in ('member', 'own'): out.append(dict(kind='member', text=_t(n, src), file=f, line=row))
                elif role in ('key', 'destructure'): out.append(dict(kind=role, text=_t(n, src), file=f, line=row))
            elif n.type in STR_T[lang] and n.is_named and not (lang == 'py' and any(a.type == 'string' for a in anc)):
                v = unescape(_unquote(lang, _t(n, src)))
                if _import_string(lang, n, anc, src):
                    if not v.startswith('.') and '/' not in v: continue          # 'node:url', 'fs', 'fmt' ...
                    out.append(dict(kind='import', text=v, file=f, line=row))
                else:
                    out.append(dict(kind='string', text=v, file=f, line=row))
            elif lang in ('ts', 'js') and n.type == 'regex':
                pat = n.child_by_field_name('pattern')
                out.append(dict(kind='regex', text=_t(pat, src) if pat is not None else _t(n, src), file=f, line=row))
            elif lang == 'py' and n.type in ('import_statement', 'import_from_statement'):        # the module path (like an ES import source)
                mods = [n.child_by_field_name('module_name')] if n.type == 'import_from_statement' else [c for c in n.named_children if c.type in ('dotted_name', 'aliased_import')]
                for c in mods:
                    if c is not None: out.append(dict(kind='import', text=_t(c, src).split(' as ')[0], file=f, line=row))
            elif lang == 'rs' and n.type in ('use_declaration', 'extern_crate_declaration'):
                out.append(dict(kind='import', text=_t(n, src), file=f, line=row))
    return out


def gate_no_ref_names(g):
    """v3 leak_check + check.py: tests and problem.md use no name or value only the reference introduces; backticked words are exempt"""
    names, values = scan_reference(g)
    pt = g.ptext
    tick_words = set()
    for t in set(re.findall(r'`([^`\n]+)`', pt)): tick_words |= split_segments(t)
    hits, seen = [], set()
    for tok in sorted(t for t in names if word_in(t, pt)):
        if code_shaped(tok) or tok in tick_words:
            m = re.search(r'(?<![\w$])' + re.escape(tok) + r'(?![\w$])', pt)
            hits.append(dict(where='problem', kind='name', token=tok, line=pt.count('\n', 0, m.start()) + 1))
    occ = scan_tests(g)
    for o in occ:
        k, cand = o['kind'], []
        if k in ('member', 'key', 'destructure'):
            if o['text'] in names: cand.append(o['text'])
        elif k in ('string', 'regex', 'import'):
            s = o['text']
            if s in names: cand.append(s)
            else:
                prose = bool(re.search(r'\s', s))
                cand += [seg for seg in split_segments(s) if seg in names and (not prose or code_shaped(seg))]
                cand += [tok for tok in names if 'file' in names[tok]['kinds'] and not IDENT_RE.fullmatch(tok) and tok in s]
        for tok in cand:
            key = (tok, o['file'], o['line'])
            if key in seen: continue
            seen.add(key)
            hits.append(dict(where='test', kind='name', how=k, token=tok, file=o['file'], line=o['line']))
    tstr = [o for o in occ if o['kind'] in ('string', 'regex')]
    pnorm = ' '.join(pt.split())
    for v in values:
        vv = v.strip()
        for o in tstr:
            if vv in o['text'] or (o['kind'] == 'regex' and vv in o['text'].replace('\\', '')):
                if ' '.join(vv.split()) not in pnorm:
                    hits.append(dict(where='test', kind='value', token=v[:120], file=o['file'], line=o['line']))
                break
    hits = [h for h in hits if h['token'] not in g.coded and not (h['where'] == 'test' and h['kind'] == 'name' and g.tp_kwarg(h['token']))]
    why = '; '.join('%s %s "%s" (line %s)' % (h['where'], h['kind'], h['token'], h['line']) for h in hits[:8]) + \
        ' -- a VALUE: say it in problem.md prose; a NAME: the test may use it only if problem.md names it in backticks as a public function/class or as a field or key of a result the tests read, otherwise observe the behaviour through the entry without that name'
    return ('no_ref_names', not hits, why), {'ref_names': hits[:20], 'ref_only_names': len(names), 'ref_only_values': len(values)}


# ------------------------------------------------------------------------------------------------ entries
def _entries(g):
    return [g.chain.get('entry', '')] + list(g.chain.get('test_entries') or []) + [s.get('entry', '') for s in g.steps]


def _from_entry_where(g, n):
    """message detail for from_entry: the first test call of name n (file:line and its text) and the package it is read on when that
    package is outside the repository (a same-named library call such as os.Lstat)"""
    for f, t in sorted(g.tcode.items()):
        rows = sorted(r for c, _, r in calls(g.lang, f, t) if c == n)
        if not rows: continue
        line = t.split('\n')[rows[0] - 1].strip() if rows[0] <= t.count('\n') + 1 else ''
        lib = ''
        try:
            src, tree = _parse(g.lang, f, t)
            ext = external_aliases(g, tree, src)
            m = re.search(r'(?<![\w.$])([A-Za-z_$][\w$]*)\s*(?:\.|::)\s*%s\s*[(<\[]' % re.escape(n), line)
            if m and m.group(1) in ext: lib = m.group(1)
        except Exception: pass
        return '%s:%d `%s`' % (f, rows[0], line[:70]), lib
    return '?', ''


_BUILTIN_METHODS = set('append extend insert remove pop clear copy count index sort reverse update get keys items values setdefault add discard union '
                       'intersection difference join split strip lstrip rstrip replace format startswith endswith lower upper encode decode '
                       'push shift unshift slice splice concat includes indexOf map filter reduce forEach find some every has set delete entries '
                       'toString trim then catch finally'.split())


def gate_from_entry(g):
    """v3 from_entry: tests call no function or class the reference declares, except the declared entries, names in backticks and the tests' own.
    A call is matched by its NAME alone (calls() keeps the last name of `x.N(...)`, whatever x is), so a test calling a standard-library or
    third-party function that has the name of a function the reference declares (os.Lstat while the reference adds a method Lstat) counts as
    a direct call; excluded are: names of the declared entries (last and first dot part of each `path::Symbol`), words in problem.md
    backticks, names the tests define, names of 2 characters or fewer, and names the base declares in a file the PR leaves unchanged."""
    ents = [e for e in _entries(g) if e]
    entries = {e.split('::')[-1].split('.')[-1] for e in ents} | {e.split('::')[-1].split('.')[0] for e in ents}
    called = {n for n, _, _ in g.test_calls()}
    td = g.test_defined()
    direct = sorted(n for n in g.declared_names() - entries - g.coded - td if len(n) > 2 and n in called)
    direct = [n for n in direct if not g.base_decl_elsewhere(n)]
    # 12-05 (adaptix228w `candidates.extend(...)` vs the reference's method AdornedConverterRetort.extend): a method the reference declares
    # under a name of a built-in container/string method is not reached by a test calling that built-in on its own list, dict or string
    _decl = g.decls()
    direct = [n for n in direct if not (n in _BUILTIN_METHODS and (_decl.get(n) or {}).get('kind') == 'method')]
    if not direct: return 'from_entry', True, ''
    decl, where, libs = g.decls(), [], []
    for n in direct[:6]:
        at, lib = _from_entry_where(g, n)
        d = decl.get(n) or {}
        where.append('%s: test %s%s matches the reference\'s %s %s at %s:%s' % (n, at, (' [library call on %s]' % lib) if lib else '', d.get('kind', '?'),
                                                                          d.get('qual', n), d.get('path', '?'), d.get('row', '?')))
        if lib: libs.append(n)
    return 'from_entry', False, ('tests call names the reference declares, outside the declared entries: %s -- the match is by name alone: a call `x.N(...)` '
                                 'or `N(...)` anywhere in test code counts when the reference declares a function, method or class N, whatever x is. '
                                 'Reach that code through a declared entry (CHAIN.json `entry`, a step `entry` or `test_entries`; `path::Type.method` '
                                 'covers Type and method) or a new public name in problem.md backticks%s' % (
                                     '; '.join(where) + (' (+%d more)' % (len(direct) - 6) if len(direct) > 6 else ''),
                                     ('. %s: a same-named library call, not reference code: call it through a local the test binds (`lstat := os.Lstat`, '
                                      'then `lstat(p)`), or use another library function' % libs) if libs else ''))


def gate_entries_known(g):
    bad = []
    for e in sorted({x for x in _entries(g) if x}):
        path, _, sym = e.partition('::')
        txt = g.task.base_read(path)
        segs = [x for x in sym.split('.') if x]
        if txt and all(re.search(r'\b%s\b' % re.escape(x), txt) for x in segs): continue
        if all(x in g.coded for x in segs): continue
        miss = [x for x in segs if not (txt and re.search(r'\b%s\b' % re.escape(x), txt))]
        bad.append('%s (%s; not in problem.md backticks: %s)' % (e, ('base has no file %s' % path) if not txt else ('base %s lacks %s' % (path, miss)),
                                                                [x for x in segs if x not in g.coded]))
    return 'entries_known', not bad, ('entries neither found in the base nor named in problem.md: %s -- an entry is `path::Symbol`: the repository-relative '
                                      'file that declares it, then the function or class, a method as `Type.method` (Go `worktree.go::Worktree.Checkout`, '
                                      'Python `pkg/mod.py::Parser.parse`, TypeScript `src/parse.ts::parse`, Rust `src/lib.rs::Filter.run`). It is known '
                                      'when the base file at that path holds every dot-separated part as a whole word, or when every part is in problem.md '
                                      'backticks (a new public function or class)' % bad)


# ------------------------------------------------------------------------------------------------ statement
_TALK = re.compile(r"\b(?:the|unit|hidden|automated|our|these|those|its|their) tests?\b|\btest (?:suite|runner|harness|cases?|code|files?)\b|\btests (?:run|load|drive|reach|inject|call|check|expect|import|use)\b|\bgrader\b|\bverifier\b|\bbenchmark\b|\bcounts? as (?:a )?fail(?:ure|ed)\b|\breference (?:solution|implementation|patch)\b|\bgolden? patch\b", re.I)


def fed_keys_all(g):
    """v3 fed_keys: keys of the data the tests feed (object/map/struct literal keys)"""
    out = set(re.findall(r'[{,]\s*([A-Za-z_][\w]*)\s*:', g.tall)) | set(re.findall(r'[{,]\s*[\'"]([A-Za-z_][\w]*)[\'"]\s*:', g.tall))
    for f, t in g.tcode.items(): out |= set(fed_keys(g.lang, f, t))
    return out


def fed_keys_ext(g):
    """11-12: keys of the data the tests feed, also as Python keyword arguments of calls (`FastAPI(telemetry=...)`) and as subscript-assignment keys
    (`config["logger_provider"] = ...`); used where the statement names are judged, the v3 key set stays for input_keys_stated / no_new_members"""
    out = set(fed_keys_all(g))
    for t in g.tcode.values():
        out |= set(re.findall(r'\[\s*[\'"]([A-Za-z_][\w]*)[\'"]\s*\]\s*=(?!=)', t))
        if g.lang == 'py':
            body = re.sub(r'(?ms)^\s*(?:async\s+)?def\s+\w+\s*\(.*?\)\s*(?:->[^:\n]*)?:', '', t)
            body = re.sub(r'\blambda\b[^:\n]*:', '', body)
            out |= set(re.findall(r'[(,]\s*([A-Za-z_]\w*)\s*=(?!=)', body))
    return out


def _strval(n, text):
    return re.search(r"""['"`]%s['"`](?!\s*[:\]])""" % re.escape(n), text) is not None


def statement_names(g):
    """v3: new_named (backticked words new to the changed files and present in the reference), str_vals, budget, top-level names, entries"""
    if hasattr(g, '_snames'): return g._snames
    cand = g.coded - g.path_only - g.sig_param_only
    tp = g.tp_names()
    new_named = sorted(n for n in cand if n not in g.scope_words and n not in tp and word_in(n, g.add_nocomment))
    str_vals = {n for n in cand if n not in g.scope_words and ((_strval(n, g.add) and _strval(n, g.tall)) or n in g.str_words)}
    fk = fed_keys_ext(g)
    # a method name the base already declares (write, close; Go: Write, Close) is vocabulary the caller knows; new class names always count
    base_methods = base_func_names(g.task)
    budget = [n for n in new_named if n not in fk and n not in str_vals and not (n in base_methods and (n[:1].islower() or g.lang == 'go'))]
    decl = g.decls()
    top = [n for n in budget if (n in decl and decl[n]['kind'] in ('func', 'class', 'type')) or
           re.search(r'(?m)\b(?:const|let|var|static|namespace|mod)\s+(?:mut\s+)?%s\b' % re.escape(n), g.add) or
           (g.lang == 'py' and re.search(r'(?m)^%s\s*[:=]' % re.escape(n), g.add))]
    ents = [n for n in budget if word_in(n, g.tall) and n in decl and decl[n]['kind'] in ('func', 'method', 'class')]
    g._snames = dict(new_named=new_named, str_vals=str_vals, fed_keys=fk, budget=budget, top=top, entries=ents)
    return g._snames


def gate_statement(g):
    """v3 statement: problem.md exists, no code block, never talks about tests or grading, English outside backticks, and backticked new names
    are functions or classes the reference declares, keys of the data the tests feed, or string values (else unknown to the base code)"""
    pt = g.ptext
    probs = []
    if not pt.strip(): probs.append('problem.md missing')
    if '```' in pt: probs.append('code block')
    hits = [m.group(0) for m in _TALK.finditer(re.sub(r'`[^`]*`', '', pt))]
    if hits: probs.append('problem.md talks about tests or grading (%s): state the constraint as a requirement of the code, e.g. "the module loads without platform services"' % ', '.join(sorted(set(hits))[:5]))
    if len(re.findall(r'[一-鿿]', re.sub(r'`[^`]*`', '', pt))) > 20: probs.append('not English (outside backticked texts)')
    sn = statement_names(g)
    declared = g.declared_names()
    tp = g.tp_names()
    bad = sorted(n for n in g.coded - g.path_only - g.sig_param_only if n not in g.scope_words and n not in declared and n not in sn['fed_keys'] and n not in sn['str_vals']
                 and n not in tp and word_in(n, g.add_nocomment))
    if bad: bad = sorted(set(bad) - _tested_new_members(g, _new_members(g)))   # 11-24: a field or key of a new result the tests read may be named
    bad = [n for n in bad if repo_grep(g.task, ['-q', '-w', '-F', '-e', n, 'HEAD', '--'] + _code_globs(g.lang)).returncode != 0]
    # 11-26 (valibot802s): names a cited specification defines (`standards`) are the domain's vocabulary, like base names
    std = {n.strip() for x in (g.chain.get('standards') or []) if isinstance(x, dict) for n in (x.get('names') or []) if isinstance(n, str)}
    bad = [n for n in bad if n not in std]
    # 12-01 (onedump37w): a new public type the tests spell (Go `type DatabaseType string`, a Rust enum, a TS type alias) must be named,
    # since no_ref_names requires every reference name the tests use to be stated; asking to describe it in words deadlocked the two gates
    tdecl = g.decls()
    bad = [n for n in bad if not (n in tdecl and tdecl[n]['kind'] not in ('func', 'method', 'class') and word_in(n, g.tall))]
    # 12-01/12-02: pipeline statement_fix requires every CHAIN.json `public` name in backticks; punctuated public items (`--coupling`,
    # `tar.gz`, `Foo.Bar(a, b)`) split into identifier tokens in g.coded, so accept tokens of tested `public` entries here too
    pub = {str(p.get('name')).strip() for p in (g.chain.get('public') or []) if isinstance(p, dict) and p.get('name')}
    pub_toks = pub | {w for c in pub for w in re.findall(r'[A-Za-z_$][\w$]*', re.sub(r'\(.*\)', '', c))}
    bad = [n for n in bad if not (n in pub_toks and (word_in(n, g.tall) or any(p in g.tall for p in pub if n in re.findall(r'[A-Za-z_$][\w$]*', p))))]
    # 12-05 (cattrs312w): parameter names of a public entry's own signature (its `what` text "f(a, b=None)") are interface, not internals;
    # the writer was told to describe `union_strategy` in words, the lock restored the signature, and the round looped
    sig_params = set()
    for p in (g.chain.get('public') or []):
        if not isinstance(p, dict): continue
        nm = re.escape(str(p.get('name') or '').strip().split('.')[-1])
        for m in re.finditer(r'\b%s\s*\(([^()]*)\)' % nm, str(p.get('what') or '') + ' ' + str(p.get('name') or '')) if nm else ():
            sig_params |= set(re.findall(r'(?:^|,)\s*\*{0,2}([A-Za-z_$][\w$]*)', m.group(1)))
    bad = [n for n in bad if n not in sig_params]
    if bad:
        # 12-01 (scc733w): the writer twice kept `coupling` while the tests pass the flag "--coupling"; show the literal the tests use
        hint = []
        for n in bad:
            lits = sorted({m for m in re.findall(r'["\'`]([^"\'`\n]{1,60})["\'`]', g.tall) if re.search(r'(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])' % re.escape(n), m) and m != n})
            if lits: hint.append('`%s`: the tests pass it as %s; quote one of those exactly or describe it in words' % (n, ', '.join('"%s"' % x for x in lits[:3])))
        probs.append('backticked new names that are not public functions/classes, fed keys, string values or result fields the tests read: %s (describe them in words)%s'
                     % (bad, ('; ' + '; '.join(hint)) if hint else ''))
    return ('statement', not probs, '; '.join(probs)), {'statement_string_values': sorted(sn['str_vals']), 'third_party_vocab': dict(g.tp_info, used=sorted(
        n for n in g.coded | set(re.findall(r'[A-Za-z_$][\w$]*', g.tall)) if n in tp)[:40])}


def gate_statement_names_tested(g):
    sn = statement_names(g)
    untested = [n for n in sn['new_named'] if not word_in(n, g.tall)]
    return ('statement_names_tested', not untested, 'problem.md names new code the tests never exercise: %s -- describe that part by behaviour, or test it' % untested), \
        {'statement_new_names': len(sn['new_named'])}


def gate_statement_names_few(g):
    sn = statement_names(g)
    b, top = sn['budget'], sn['top']
    return ('statement_names_few', len(top) <= 12 and len(b) <= 20,
            'problem.md names %d identifiers new to the repository, %d of them top-level classes/functions/types (%s); a developer request names the few entry points a caller '
            'uses (at most 12 top-level names, at most 20 with the methods called on them) and describes the rest by behaviour' % (len(b), len(top), b[:14])), \
        {'statement_budget_names': len(b), 'statement_budget_top_names': len(top)}


# statement_mood (v3 check.py, 10-14 meeting: statements in the DeepSWE normative register)
IMPERATIVE = r"(?:Add|Implement|Introduce|Provide|Expose|Create|Build|Make|Give|Extend|Write|Teach|Let|Wire|Support|Publish|Export|Fix|Keep|Track|Store|Record|Turn|Rework|Allow|Enable|Move|Replace|Route|Hand|Render|Draw|Show|Display|Finish|Complete|Bring|Put|Accept|Handle|Port|Rewrite|Change|Update|Connect|Register|Define|Persist|Save|Parse|Decode|Encode|Compute|Validate|Detect|Recover|Fill|Return|Stop|Remove|Reject|Refuse|Report|Emit|Use|Run|Treat|Read|Load|Restore|Reconcile|Generate|Convert|Split|Merge|Sort|Group|Map|Apply|Clean|Close|Open|Start|Resume|Retry|Schedule|Cache|Animate|Lay|Place|Paint|Format|Count|Measure|Score|Rank|Select|Filter|Match|Search|Find|Resolve|Translate|Sync|Send|Receive|Play|Pause|Download|Upload|Import|Delete|Insert|Wrap|Mark|Clear|Reset|Set|Get)"


def _stmt_sentences(text):
    out = []
    for bi, block in enumerate(re.split(r'\n\s*\n', text.strip())):
        for item in re.split(r'\n(?=\s*(?:[-*]|\d+[.)])\s)', block):
            item = re.sub(r'^\s*(?:[-*]|\d+[.)])\s+', '', item)
            prot = re.sub(r'`[^`]*`', lambda m: m.group(0).replace('.', '\x00').replace('!', '\x01').replace('?', '\x02'), ' '.join(l.strip() for l in item.split('\n')))
            for s in re.split(r'(?<=[.!?])\s+(?=[A-Z`(*"\'0-9])', prot):
                s = s.replace('\x00', '.').replace('\x01', '!').replace('\x02', '?').strip()
                if s: out.append((bi, re.sub(r'^\*\*[^*]+\*\*\s*', '', s)))
    return out


def mood_problems(ptx, entries):
    if not ptx.strip().startswith('#'): return ['no ### title line']
    probs = []
    body = [(bi, s) for bi, s in _stmt_sentences(ptx) if bi > 0]
    second = [s for bi, s in body if bi == 2]
    if not second or not re.match(IMPERATIVE + r'\b', second[0]):
        probs.append('the second paragraph opens with %r; open it with the request as an imperative sentence ("Add ...", "Implement ...", "Fix ...") after a first paragraph on the current state' % (second[0][:60] if second else ''))
    late = []
    for n in entries:
        first = next((s for bi, s in body if re.search(r'`[^`]*\b%s\b[^`]*`' % re.escape(n), s)), None)
        if first is not None and not re.search(r'(?:^|[:;—]\s*|\b(?:and|then)\s+)%s\b' % IMPERATIVE, first): late.append(n)
    if late: probs.append('new entry points first named outside an imperative sentence: %s; name each in the request ("Add `X` ...")' % late[:8])
    plain = re.sub(r'"[^"\n]*"|“[^”\n]*”', ' ', re.sub(r'`[^`]*`', ' ', ptx))
    words_ = sorted({m.group(0).lower() for m in re.finditer(r'\b(?:should|shall|is expected to|are expected to|please)\b', plain, re.I)})
    if words_: probs.append('uses %s; state behaviour with "must" / "must not" and a freedom with "may"' % ', '.join('"%s"' % w for w in words_))
    if len(re.findall(r'\bmust\b', plain)) < 3: probs.append('fewer than 3 "must" sentences; state each behaviour the change delivers with "must" or "must not"')
    return probs


def gate_statement_mood(g):
    mp = mood_problems(g.ptext, statement_names(g)['entries'])
    return 'statement_mood', not mp, '; '.join(mp)


ENTRY_MAX_HOPS = 6


def gate_new_entries_needed(g):
    """v3 new_entries_needed: a new function or class problem.md names and the tests call has no existing (in_base) caller whose PR-version call chain
    passes through it.  A caller whose call into the new code is added only by units of the remainder (the wiring never enters the task) does not
    count; wiring added by a later sub-task does count (11-25: that sub-task is then tested through the caller, reached_through).  Chains come from STATIC.json top_callers.  v3: an interface or override call counts only when the caller's reachable code
    creates the class; the static layer marks each hop (`hop_kinds`) and, for a dispatch-only hop, whether code reachable from the chain's entry
    instantiates the target's class (`dispatch_instantiated`); a chain with such a hop before the named code and no instantiation does not count
    (chains from older STATIC.json files without these fields count as before)."""
    st = g.task.static
    cunits = {u['id']: u for u in st['units']}
    # 11-26 (valibot802s): the feature's main entry is a caller from above too: the statement names it anyway, so an inner free function it
    # reaches is tested through it (reached_through) instead of being named. Classes and their members stay nameable through it: they reach the
    # caller in the objects the main entry returns (happydom2335l: `Document.timeline` under `Element.animate`)
    main_entry = str(g.chain.get('entry') or '')
    free_fns = {a['qual'] for u in st['units'] for a in u.get('adds') or [] if a.get('kind') == 'function' and not re.search(r'[.#]', a['qual'])}
    chains = [t for u in st['units'] for t in u.get('top_callers') or [] if t.get('in_base') or (main_entry and t.get('entry') == main_entry)]
    unit_step = {i: s['id'] for s in g.steps for i in s.get('units') or []}
    anc = C.closure(g.steps)
    order = [s['id'] for s in g.steps]
    syms = {i: ['%s::%s' % (u['path'], a['qual']) for a in (u.get('adds') or []) + (u.get('changes') or [])] for i, u in cunits.items()}
    base_has = {}
    pr_owner = {}                                    # added lines of every unit (steps and remainder) in the PR version: {path: {row: unit}}
    try: pr_files = C.apply_units(g.task, set(cunits), pr_owner)[0]
    except C.ApplyError: pr_files = {}
    pr_lines = {p: t.split('\n') for p, t in pr_files.items() if t}

    def in_base(sym):
        path, _, name = sym.partition('::'); short = re.split(r'[.#]', name)[-1]
        if path not in base_has: base_has[path] = g.task.base_read(path) or ''
        return bool(short) and bool(re.search(r'\b%s\b' % re.escape(short), base_has[path]))

    def wired_elsewhere(t, pat):
        ch = t['chain']; k = next(i for i in range(1, len(ch)) if pat.search(ch[i]))
        def_steps = [unit_step[i] for i in syms if i in unit_step and any(pat.search(x) for x in syms[i])]
        if not def_steps: return False
        sn = min(def_steps, key=order.index); allowed = {sn} | anc.get(sn, set())
        gi = next((i for i in range(k - 1, -1, -1) if in_base(ch[i])), None)
        if gi is None: return False
        nxt = re.split(r'[.#:]', ch[gi + 1])[-1]; gpath = ch[gi].partition('::')[0]
        wiring = sorted({u for r, u in pr_owner.get(gpath, {}).items() if 0 < r <= len(pr_lines.get(gpath, [])) and re.search(r'\b%s\b' % re.escape(nxt), pr_lines[gpath][r - 1])})
        # 11-25: wiring added by another sub-task still makes the caller an entry (the sub-task is tested through it, reached_through); only
        # wiring that stays in the remainder, so that the caller never reaches the new code in the task, frees the name
        return bool(wiring) and all(i not in unit_step for i in wiring)
    def dispatch_ok(t, pat):
        hk, inst = t.get('hop_kinds'), t.get('dispatch_instantiated')
        if not hk or not inst: return True
        k = next(i for i in range(1, len(t['chain'])) if pat.search(t['chain'][i]))
        return not any(hk[i] == 'dispatch' and inst[i] is False for i in range(min(k, len(hk))))
    avoidable, wired = [], []
    # 11-24: a field (a dataclass or struct field is a static symbol too) is data the tests read, never an entry a caller reaches
    code_syms = {re.split(r'[.#]', a['qual'])[-1] for u in st['units'] for a in (u.get('adds') or []) + (u.get('changes') or []) if a.get('kind') not in ('field', 'const')}
    for n in statement_names(g)['new_named']:
        if not word_in(n, g.tall) or n not in code_syms: continue
        pat = re.compile(r'(::|\.)%s(\.|$)' % re.escape(n))
        # the new code lives in the files of the units that define the name; a same-named symbol elsewhere (11-12: idxfile's Decode for the
        # new revfile Decode) is another function
        dpaths = {cunits[i]['path'] for i in syms if any(pat.search(x) for x in syms[i])}
        hit = lambda x: pat.search(x) and (not dpaths or x.partition('::')[0] in dpaths)
        # 11-25: a caller counts only within ENTRY_MAX_HOPS calls of the named code; a caller further away observes it through so many layers
        # that it is no entry for it (happydom: CSSKeyframesRule.cssText reaches KeyframeEffect in 25 hops through navigation and window set-up)
        near = lambda t: next((i for i in range(1, len(t['chain'])) if hit(t['chain'][i])), 99) <= ENTRY_MAX_HOPS
        # 12-05 (cattrs312w): a module whose only use of the name is an import or `__all__` entry re-exports it; that is no call, so the
        # module is no caller (`strategies/__init__.py` importing the new `include_subclasses`)
        def reexport_only(t):
            if not t['entry'].endswith('<module>') or len(t['chain']) < 2 or not hit(t['chain'][1]): return False
            mp = t['entry'].partition('::')[0]
            txt = '\n'.join(pr_lines.get(mp) or []) or (g.task.base_read(mp) or '')
            txt = re.sub(r'(?ms)^\s*from\s+\S+\s+import\s*\(.*?\)', '', txt)              # from x import (a, b)
            txt = re.sub(r'(?m)^\s*(from\s+\S+\s+)?import\s+[^\n]*', '', txt)             # import lines
            txt = re.sub(r'(?ms)^\s*__all__\s*[+]?=\s*[\[(].*?[\])]', '', txt)            # __all__ = [...]
            txt = re.sub(r'(?m)^\s*(export\s+\{[^}]*\}\s+from[^\n]*|export\s+\*[^\n]*|pub\s+use\s+[^\n]*)', '', txt)   # JS/TS/Rust re-exports
            return not re.search(r'(?<![\w])%s(?![\w])' % re.escape(n), txt)
        cand = [t for t in chains if not hit(t['entry']) and any(hit(x) for x in t['chain'][1:]) and dispatch_ok(t, pat) and near(t)
                and (t.get('in_base') or n in free_fns) and not reexport_only(t)]
        via_t = sorted((t for t in cand if not wired_elsewhere(t, pat)), key=lambda t: t['entry'].endswith('<module>'))   # name a function, not a module, when one exists
        via = [t['entry'] for t in via_t]
        if cand and not via: wired.append('%s <- %s' % (n, cand[0]['entry'].split('::')[-1]))
        if via:
            ch = via_t[0]['chain']; hop = next(i for i in range(1, len(ch)) if hit(ch[i]))
            avoidable.append('%s (caller %s%s, %d call%s: %s)' % (n, via[0], ' [base]' if via_t[0].get('in_base') else ' [main entry]', hop, 's' if hop > 1 else '',
                                                               ' -> '.join(x.split('::')[-1] for x in ch[:hop + 1])))
    return ('new_entries_needed', not avoidable, 'problem.md names new code the tests call although an existing caller or the feature\'s main entry reaches it: %s -- a caller '
            'counts when it exists in the base (or is the main `entry`, for a free function) and its call chain in the PR version (STATIC.json top_callers) reaches '
            'the named code within %d calls. Drive those tests from that caller (the sub-task lists the later sub-tasks on the way under reached_through), '
            'describe the behaviour instead of naming the new code, and drop the name from problem.md backticks' % (avoidable[:6], ENTRY_MAX_HOPS)), {'callers_wired_elsewhere': wired}


def gate_call_order_stated(g):
    """v3 call_order_stated: a function or class (constructor) the reference adds that a test calls with two or more inputs has its input order in problem.md"""
    best = collections.defaultdict(int)
    for n, k, _ in g.test_calls(): best[n] = max(best[n], k)
    tl = set()
    for f, t in g.tcode.items(): tl |= {x['name'] for x in functions(g.lang, f, t) if not x['is_method']} | test_vars(g.lang, f, t)
    sentences_ = re.split(r'(?<=[.])\s+', g.ptext)
    unordered = []
    for n in sorted(g.declared_names() - g.scope_words - tl):
        if g.base_decl_elsewhere(n): continue
        if best.get(n, 0) < 2: continue
        if re.search(r'`[^`]*\b%s\s*\([^`)]*,[^`]*\)`' % re.escape(n), g.ptext): continue
        if any(re.search(r'\b%s\b' % re.escape(n), x) and re.search(r'\b(in (that|this|the following) order|first|second|followed by|then)\b', x) for x in sentences_): continue
        unordered.append('%s (%d inputs)' % (n, best[n]))
    return 'call_order_stated', not unordered, ('tests call new functions with several inputs whose order problem.md does not give: %s -- in the sentence that names each one, say its inputs in order '
                                                '("`name` takes the id and the change, in that order"), or give the signature in backticks' % unordered[:6])


def gate_nullish_stated(g):
    """v3 nullish_stated: a strict assertion on the language's absent value needs that exact value in backticks in problem.md"""
    lang, code = g.lang, g.tall
    pinned = set()
    if lang in ('ts', 'js'):
        for m in re.finditer(r'\.(toBeNull|toBeUndefined)\(\s*\)', code):
            if code[max(0, m.start() - 12):m.start()].rstrip().endswith('.not'): continue
            pinned.add('null' if m.group(1) == 'toBeNull' else 'undefined')
        for m in re.finditer(r'\.(toBe|toStrictEqual|toEqual)\(\s*(null|undefined)\s*\)', code):
            if not code[max(0, m.start() - 6):m.start()].endswith('.not'): pinned.add(m.group(2))
        for m in re.finditer(r'assert\.(?:strictEqual|equal|deepStrictEqual|deepEqual)\(', code):
            depth, args, cur, q = 1, [], '', None
            for c in code[m.end():m.end() + 2000]:
                if q:
                    cur += c
                    if c == q: q = None
                    continue
                if c in '\'"`': q = c; cur += c; continue
                if c in '([{': depth += 1
                elif c in ')]}':
                    depth -= 1
                    if depth == 0: args.append(cur); break
                if c == ',' and depth == 1: args.append(cur); cur = ''; continue
                cur += c
            if len(args) >= 2 and args[1].strip() in ('null', 'undefined'): pinned.add(args[1].strip())
    elif lang == 'py':
        if re.search(r'\bassert\s+[^\n#]+?\s+is\s+None\b|\bassertIsNone\(|\bassert\s+[^\n#]+?==\s*None\b|\bassertEqual\([^\n]*,\s*None\s*\)', code): pinned.add('None')
    elif lang == 'go':
        if re.search(r'if\s+(?!err\b|e\b|\w*[eE]rr\w*)[\w.\[\]()*"]+\s*!=\s*nil\s*\{|\.Nil\(\s*t\s*,|reflect\.DeepEqual\([^)]*,\s*nil\s*\)|\b(?:want|expected)\w*\s*(?::=|=)\s*nil\b', code): pinned.add('nil')
    elif lang == 'rs':
        if re.search(r'assert_eq!\([^;]*,\s*None\s*\)|assert!\([^;]*\.is_none\(\)\)', code): pinned.add('None')
    bad = sorted(v for v in pinned if '`%s`' % v not in g.ptext)
    at = _nullish_where(g, bad) if bad else []
    hint = {'ts': 'check absence with == null (or expect(x == null).toBe(true))', 'js': 'check absence with == null', 'py': 'accept None and an empty value alike',
            'go': 'check emptiness (len(x) == 0) instead of comparing with nil', 'rs': 'assert on the documented Ok/Err or empty form'}[lang]
    return ('nullish_stated', not bad, 'tests assert exactly %s for an absent result, and problem.md does not name it in backticks: %s -- %s, or name the value in problem.md'
            % (bad, ', '.join(at[:6]) + (' (+%d more)' % (len(at) - 6) if len(at) > 6 else ''), hint)), {'nullish_pins': bad}


_NULLISH_AT = {'ts': r'\.(?:toBeNull|toBeUndefined)\(\s*\)|\.(?:toBe|toStrictEqual|toEqual)\(\s*(?:null|undefined)\s*\)|assert\.(?:strictEqual|equal|deepStrictEqual|deepEqual)\([^\n]*,\s*(?:null|undefined)\s*\)',
               'py': r'\bassert\s+[^\n#]+?\s+is\s+None\b|\bassertIsNone\(|\bassert\s+[^\n#]+?==\s*None\b|\bassertEqual\([^\n]*,\s*None\s*\)',
               'go': r'if\s+(?!err\b|e\b|\w*[eE]rr\w*)[\w.\[\]()*"]+\s*!=\s*nil\s*\{|\.Nil\(\s*t\s*,|reflect\.DeepEqual\([^)]*,\s*nil\s*\)|\b(?:want|expected)\w*\s*(?::=|=)\s*nil\b',
               'rs': r'assert_eq!\([^;]*,\s*None\s*\)|assert!\([^;]*\.is_none\(\)\)'}
_NULLISH_AT['js'] = _NULLISH_AT['ts']


def _nullish_where(g, vals):
    """message detail for nullish_stated: test file:line of each strict assertion on an absent value (same patterns, line by line; the
    decision is made on the whole test text above)"""
    out = []
    rx = re.compile(_NULLISH_AT[g.lang])
    for f, t in sorted(g.tcode.items()):
        for i, l in enumerate(t.split('\n'), 1):
            m = rx.search(l)
            if not m: continue
            if g.lang in ('ts', 'js') and l[:m.start()].rstrip().endswith('.not'): continue
            if g.lang in ('ts', 'js') and not any(v in m.group(0) or (v == 'null' and 'Null' in m.group(0)) or (v == 'undefined' and 'Undefined' in m.group(0)) for v in vals): continue
            out.append('%s:%d' % (f, i))
    return out


def new_files(g):
    return sorted(p for p, t in g.gold_files.items() if t is not None and p not in g.base_paths and p.endswith(C.code_ext(g.lang)) and not TEST_PATH_RE.search(p))


def _rs_crate_roots(g, crate_dir):
    """12-01 (L3): the names a Rust integration test reaches the crate at crate_dir through: its library name ([lib] name, else [package] name,
    '-' read as '_') and every `use <name> as alias;` / `extern crate <name> as alias;` of the tests; [] when the manifest gives no literal name"""
    p = (crate_dir + '/' if crate_dir else '') + 'Cargo.toml'
    txt = g.task.base_read(p) or (g.gold_files.get(p) or '')
    name = None
    for sec in ('lib', 'package'):
        m = re.search(r'(?ms)^\[%s\][ \t]*$(.*?)(?=^\[|\Z)' % sec, txt)
        n = m and re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', m.group(1))
        if n: name = n.group(1).replace('-', '_'); break
    if not name: return []
    roots = {name}
    roots |= set(re.findall(r'\b(?:use|extern\s+crate)\s+(?:::)?%s\s+as\s+(\w+)\s*;' % re.escape(name), g.tall))
    return sorted(roots)


def gate_new_module_paths_stated(g):
    """v3 new_module_paths_stated: a module the reference creates that a test loads directly is named in problem.md by its path"""
    lang, pt = g.lang, g.ptext
    nf = new_files(g)
    unstated = []
    how = {}                                         # message detail: unstated module -> how a test loads it
    if lang in ('ts', 'js'):
        loaded = {o for f, t in g.tcode.items() for o, _ in str_lits(lang, f, t) if '/' in o}

        def names_module(f, x):
            t = re.sub(r'^(?:\.{1,2}/)+', '', x); t = re.sub(r'\.[cm]?[jt]sx?$', '', t)
            if not t or t.endswith('/'): return False
            fs = f.rsplit('.', 1)[0]
            return fs == t or fs.endswith('/' + t)
        unstated = [f for f in nf if any(names_module(f, x) for x in loaded) and f not in pt and f.rsplit('.', 1)[0] not in pt]
        for f in unstated: how[f] = '`%s`' % next(x for x in sorted(loaded) if names_module(f, x))
    elif lang == 'py':
        mods = set()
        for f, t in g.tcode.items():
            mods |= {a or b for a, b in re.findall(r'^\s*(?:from\s+(\.*[\w.]+)\s+import|import\s+([\w.]+))', t, re.M)}
            mods |= set(re.findall(r'(?:import_module|__import__)\(\s*[\'"]([\w.]+)[\'"]', t))
        for f in nf:
            fs = f[:-3]
            fs_pkg = fs[:-len('/__init__')] if fs.endswith('/__init__') else fs
            for m in mods:
                t = m.strip('.').replace('.', '/')
                if t and (fs_pkg == t or fs_pkg.endswith('/' + t)) and f not in pt and fs not in pt:
                    unstated.append(f); how[f] = '`%s`' % m; break
    elif lang == 'go':
        paths = {o for f, t in g.tcode.items() for o in re.findall(r'"([\w.\-/]+)"', '\n'.join(re.findall(r'import\s*(?:\([^)]*\)|"[^"]*")', t, re.S)))}
        base_dirs = {os.path.dirname(p) for p in g.base_paths if p.endswith('.go')}
        new_dirs = sorted({os.path.dirname(f) for f in nf} - base_dirs)
        for d in new_dirs:
            if d and any(x == d or x.endswith('/' + d) for x in paths) and d not in pt and not any(f in pt for f in nf if os.path.dirname(f) == d):
                unstated.append(d + '/'); how[d + '/'] = '`%s`' % next(x for x in sorted(paths) if x == d or x.endswith('/' + d))
    elif lang == 'rs':
        paths_all = re.findall(r'\b(?:use\s+[^;]+;|[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+)', g.tall)
        uses = ' '.join(paths_all)
        for f in nf:
            m = re.match(r'(?:(.*)/)?src/(.+?)(?:/mod)?\.rs$', f)
            if not m or m.group(2) in ('lib', 'main'): continue
            segs = m.group(2).split('/')
            # 12-01 (L3, tests enter through base entries): a module counts as imported only through a path rooted at its own crate (library
            # name or a `use <crate> as x` alias); `std::process::abort` in a test that drives JavaScript through `boa_runtime::register`
            # imports no new module `abort`. Without a readable crate name the old crate-blind match stays.
            roots = _rs_crate_roots(g, m.group(1) or '')
            scope = ' '.join(u for u in paths_all if re.match(r'(?:use\s+)?(?:::)?\s*(?:%s)\s*::' % '|'.join(map(re.escape, roots)), u)) if roots else uses
            if re.search(r'\b%s\b' % r'\s*::\s*'.join(re.escape(s) for s in segs), scope) and f not in pt and f.rsplit('.', 1)[0] not in pt:
                unstated.append(f)
    def forms(f):
        """the texts problem.md may hold for module f (any one, anywhere in problem.md; backticks are the convention)"""
        if lang == 'go': return [f] + ['%s' % x for x in nf if os.path.dirname(x) == f.rstrip('/')][:1]
        if lang == 'py' and f.endswith('/__init__.py'): return [f, f[:-3]]
        return [f, f.rsplit('.', 1)[0]]
    det = ['%s (tests load it as %s; problem.md holds none of %s)' % (f, how.get(f, '?'), ' / '.join('`%s`' % x for x in forms(f))) for f in unstated[:8]]
    return ('new_module_paths_stated', not unstated, 'tests load new modules by path that problem.md never gives: %s -- write one of the listed forms in problem.md, '
            'in backticks: the repository-relative path, with or without its extension (Go: the new directory, or a file in it); a dotted module name '
            '(pkg.mod) or a path relative to another directory does not count. Or reach the code through a module that exists in the base' % det), \
        {'new_module_paths_unstated': unstated}


LIT_PAT = r'([\'"`])((?:(?!\1)[^\\\n]){1,40})\1'


def report_statement_values(g):
    pinned = {m[1] for m in re.findall(LIT_PAT, g.tall)} & {m[1] for m in re.findall(LIT_PAT, g.add)}
    transcribed = sorted(v for v in pinned if v.strip() and v in g.ptext)
    return {'statement_values': len(transcribed), 'statement_values_few': len(transcribed) <= 30}


def _tested_new_members(g, new_members):
    used = set()
    # 11-26 (valibot802t): names may start with or contain `$` (JSON Schema `$defs`, `$ref`); with \w only, `$defs` was neither a new
    # member nor a tested one, so the statement gate refused it in backticks and no_ref_names refused it unbackticked
    for m in re.finditer(r'\.([A-Za-z_$][\w$]{2,})(?![\w$])|(?<![\w$])([A-Za-z_$][\w$]{2,})\s*:|\[\s*[\'"]([A-Za-z_$][\w$]{2,})[\'"]\s*\]|[\'"]([A-Za-z_$][\w$]{2,})[\'"]', g.tall):
        t = next(x for x in m.groups() if x)
        if t in new_members: used.add(t)
    return used


def _new_members(g):
    member_pat = r'\.([A-Za-z_$][\w$]{2,})|(?:^|[{,(\s])([A-Za-z_$][\w$]{2,})\??\s*:(?!:)|[\'"]([A-Za-z_$][\w$]{2,})[\'"]'
    declared = g.declared_names()
    out = set()
    for m in re.finditer(member_pat, g.add, re.M):
        t = next(x for x in m.groups() if x)
        tp_read = m.group(1) is not None and t in g.tp_names() and not re.search(r'\.%s\s*=(?!=)' % re.escape(t), g.add)
        if t not in g.scope_members and t not in declared and not tp_read: out.add(t)
    return out


def gate_no_new_members(g):
    """v3 no_new_members: field/key/property names the reference introduces in the files it changes (absent from those files' base as member, key or
    string) that the tests read appear in problem.md; a name the base code holds anywhere, or that is derivable, is no new member"""
    new_members = _new_members(g)
    used = _tested_new_members(g, new_members)
    std = {n.strip() for x in (g.chain.get('standards') or []) if isinstance(x, dict) for n in (x.get('names') or []) if isinstance(n, str)}
    unstated = sorted(t for t in used if t not in std and not re.search(r'(?<![\w$])%s(?![\w$])' % re.escape(t), g.ptext))
    unstated = [t for t in unstated if not re.search(r'(?<![\w$])%s(?![\w$])' % re.escape(t), g.blob) and not g.derivable(t)]
    return 'no_new_members', not unstated, ("tests read field/key/property names that the reference introduces in the files it changes and problem.md never mentions: %s -- find the value the "
                                            "test passed in, derive the name from what the solver's own code publishes, or state the name in problem.md" % unstated[:10])


def _go_ret_types(f):
    """Go result types in order; the names of named results are not part of what a caller sees (11-25: `(out T, err error)` -> `(_ T, err error)`
    was taken for a changed signature)"""
    r = f.get('ret_node')
    if r is None or r.type != 'parameter_list': return re.sub(r'\s+', ' ', f['ret'] or '')
    src, out = f['src'], []
    for c in r.named_children:
        tn = c.child_by_field_name('type')
        if tn is None: continue
        k = max(1, sum(1 for x in c.named_children if x.type == 'identifier' and x != tn))
        out += [re.sub(r'\s+', ' ', _t(tn, src))] * k
    return '(' + ', '.join(out) + ')'


def _sig(lang, f):
    """parameter names (v3); Go and Rust compare parameter types and the result, since a call there is positional and typed"""
    if lang == 'go': return (tuple(t for _, t in f['params']), _go_ret_types(f))
    if lang == 'rs': return (tuple(t for _, t in f['params']), re.sub(r'\s+', ' ', f['ret'] or ''))
    return (tuple(n for n, _ in f['params']),)


def gate_changed_signatures_stated(g):
    """v3 changed_signatures_stated: a base function (constructors included) of a changed file whose parameters the reference changes, called by the tests,
    is named in backticks in problem.md"""
    resig = []
    for p in g.changed_paths:
        base = g.base_src.get(p)
        if not base or g.gold_files.get(p) is None or not p.endswith(C.code_ext(g.lang)): continue
        b = collections.defaultdict(set)
        for f in functions(g.lang, p, base): b[f['qual']].add(_sig(g.lang, f))
        gs = collections.defaultdict(set)
        for f in g.funcs(p): gs[f['qual']].add(_sig(g.lang, f))
        for q in set(b) & set(gs):
            n = q.split('.')[-1]
            if b[q] != gs[q] and re.search(r'(?:\.|\b)%s\s*\(' % re.escape(n), g.tall): resig.append(n)
    bad = sorted({n for n in resig if n not in g.coded})
    return 'changed_signatures_stated', not bad, ('tests call base functions whose parameters the reference changes, and problem.md does not name them: %s -- name each in backticks with the '
                                                  'inputs it now takes in order, or call it the way the base does' % bad)


def gate_input_keys_stated(g):
    new = sorted(k for k in fed_keys_all(g) if k not in g.scope_members and k not in g.coded and len(k) > 2 and word_in(k, g.add) and not g.derivable(k))
    return 'input_keys_stated', not new, ('tests feed data with keys the base never uses and problem.md does not name in backticks: %s -- describe that input format in problem.md with its '
                                          'key names in backticks' % new[:12])


def gate_statement_numbers_tested(g):
    nums = sorted({n for n in re.findall(r'(?<![\w.])(\d{2,})(?![\w.])', re.sub(r'`[^`]*`', '', g.ptext)) if int(n) >= 2})
    untested = [n for n in nums if not re.search(r'(?<![\w.])%s(?![\w.])' % n, g.tall)]
    return 'statement_numbers_tested', not untested, 'problem.md states numbers the tests never use: %s -- test the rule each number sets (at and past the limit), or drop it from problem.md' % untested


def gate_statement_transcription(g):
    """v3 statement_transcription: strings the tests invent (in neither the reference nor anywhere in the base) stay out of problem.md"""
    lits = {m[1] for m in re.findall(r'([\'"`])((?:(?!\1).){4,80})\1', g.tall) if re.search(r'[A-Za-z]', m[1])}
    new_mod = {os.path.splitext(os.path.basename(f))[0] for f in new_files(g)}
    lits = {l for l in lits if not (l != l.strip() and re.fullmatch(r'[A-Za-z]+', l.strip()))}
    fixtures = sorted(l for l in lits if l not in g.add and l not in new_mod and not re.search(r'[\\^$*+?()\[\]{}|/]', l) and l.lower() in g.prose_ci
                      and repo_grep(g.task, ['-q', '-F', '-e', l, 'HEAD']).returncode != 0)
    return 'statement_transcription', not fixtures, 'problem.md repeats values the tests invent: %s -- describe the behaviour, keep test inputs private; when a listed string is only the name or label of a test or table case (not an input), rename that label in the test and keep the sentence' % fixtures[:8]


def _cited_repo(g):
    cited = ''
    for r in [r for st in g.steps for r in st.get('requirements') or []] + list(g.chain.get('e2e') or []):
        m = re.match(r'\s*repo:\s*(.+?):(\d+)', r.get('basis') or '')
        if m:
            lines = (g.task.base_read(m.group(1).strip()) or '').splitlines()
            k = int(m.group(2)); cited += '\n'.join(lines[max(0, k - 3):k + 2])
    return cited


def gate_expected_values_stated(g):
    """v3 expected_values_stated (code-like strings, lowercase wire values, CJK UI texts)"""
    pt, cited = g.ptext, _cited_repo(g)
    q = r'([\'"`])([A-Za-z_][\w.:-]{2,60})\1'
    emitted = {m[1] for m in re.findall(q, g.add)}
    tlits = {m[1] for m in re.findall(q, g.tall)}
    bad = sorted(v for v in tlits & emitted if v not in pt and v not in cited and not re.fullmatch(r'[a-z]+', v) and not (re.fullmatch(r'[A-Za-z_]\w*', v) and g.derivable(v)))
    quote_cls = "[" + chr(39) + chr(34) + chr(96) + "]"
    for v in sorted(tlits & emitted):
        invented = bool(re.search(r'[0-9_]', v))
        stated = ('`%s`' % v) in pt or (not invented and re.search(r'\b%s\b' % re.escape(v), pt))
        if re.fullmatch(r'[a-z][a-z0-9_]{2,40}', v) and not stated and v not in cited and v not in bad:
            as_member = re.search(r'(\.%s\b|\b%s\??\s*[:=][^=])' % (re.escape(v), re.escape(v)), g.blob) is not None
            if repo_grep(g.task, ['-q', '-E', '-e', quote_cls + re.escape(v) + quote_cls, 'HEAD']).returncode != 0 and not as_member:
                bad.append(v)
    wide_re = r'([\'"`])([^\'"`\n]{0,40}?[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af][^\'"`\n]{0,40}?)\1'
    for v in sorted({m[1] for m in re.findall(wide_re, g.tall)} & {m[1] for m in re.findall(wide_re, g.add)}):
        if v in pt or v in cited or v in bad: continue
        if v not in g.blob: bad.append(v)
    bad = sorted(set(bad))
    return 'expected_values_stated', not bad, ('tests expect code-like values the reference emits but problem.md never states and no repo basis cites: %s -- state the rule that fixes each value, '
                                               'cite the base line (repo: path:line) whose convention fixes it, or assert the behaviour without the value' % bad[:10])


def gate_requirements_basis(g):
    """v3 requirements_basis: sub-task and E2E requirements (KEEP excluded)"""
    norm = lambda x: re.sub(r'\s+', ' ', x).strip().lower()
    pn = norm(g.ptext)
    reqs = [r for s in g.steps for r in s.get('requirements') or []] + list(g.chain.get('e2e') or [])
    is_doc = lambda p: bool(re.search(r'\.(md|markdown|txt|rst|adoc|pdf|docx?|html?)$', p, re.I) or re.search(r'(^|/)(docs?|documentation|design|spec)/', p, re.I))
    bad, doc_unnamed = [], []
    for r in reqs:
        b = (r.get('basis') or '').strip(); kind, _, val = b.partition(':'); val = val.strip(); ok = False
        if kind == 'statement': ok = bool(val) and norm(val) in pn
        elif kind == 'repo':
            m = re.match(r'(.+?):(\d+)', val)
            if m:
                bpath = m.group(1).strip()
                txt = g.task.base_read(bpath)
                ok = bool(txt) and int(m.group(2)) <= txt.count('\n') + 1
                if ok and is_doc(bpath) and bpath not in g.ptext and os.path.basename(bpath) not in g.ptext: ok = False; doc_unnamed.append(r['id'])
        elif kind == 'domain': ok = len(val) >= 15
        elif kind == 'reverted': ok = len(val) >= 15   # 12-05: sentence removed from problem.md by the owner; a hidden requirement
        if not ok: bad.append(r['id'])
    mix = {k: sum(1 for r in reqs if (r.get('basis') or '').startswith(k)) for k in ('statement', 'repo', 'domain')}
    share = mix['statement'] / max(1, len(reqs))
    return ('requirements_basis', not bad, 'invalid basis (statement sentence not found verbatim / repo path:line missing / domain reason too short / repo document that problem.md does not name: '
            '%s): %s -- a repo basis cites base code the change touches or calls, or a document problem.md names; otherwise state the rule in problem.md' % (doc_unnamed[:6], bad[:8])), \
        dict(basis_mix=mix, statement_basis_share=round(share, 2))


# ------------------------------------------------------------------------------------------------ statement evidence (11-12, ported from ftbench 10-28)
# A statement basis carries the same burden of proof as a repo or domain basis: the author says why the solver cannot work the rule out,
# and faces the base wherever it already holds a value or name the requirement pins.  Without it every requirement lands on the statement
# (polyglot 11-06..11-12: 90-100% statement bases, problem.md isomorphic to the tests); in the 151 v3 tasks a lower statement share
# goes with a lower solve rate after controlling for reference size.  A repo or domain requirement is left for the solver, so problem.md
# must not restate it (ftbench echo: 14 restated sentences, 651 -> 267 words once gated).
_EV_SKIP = {'nil', 'null', 'none', 'true', 'false', 'error', 'string', 'bool', 'int', 'self', 'this', 'undefined',
            # language keywords and built-in types: holding them says nothing about the rule
            'const', 'let', 'var', 'function', 'return', 'class', 'new', 'async', 'await', 'import', 'export', 'type', 'interface', 'number', 'object',
            'boolean', 'symbol', 'bigint', 'void', 'any', 'unknown', 'never', 'def', 'lambda', 'float', 'dict', 'list', 'tuple', 'bytes', 'func',
            'struct', 'map', 'chan', 'byte', 'rune', 'uint', 'uint8', 'uint16', 'uint32', 'uint64', 'int8', 'int16', 'int32', 'int64', 'float32',
            'float64', 'usize', 'isize', 'u8', 'u16', 'u32', 'u64', 'i8', 'i16', 'i32', 'i64', 'f32', 'f64', 'str', 'vec', 'option', 'result',
            'impl', 'trait', 'enum', 'match', 'pub', 'mut', 'some', 'ok', 'err'}
# base code outside the product (examples, scripts, fixtures, docs, codemods, benchmarks) holds words by accident
_EV_OUT = re.compile(r'(^|/)(_?examples?|scripts?|fixtures?|__\w*fixtures__|testdata|docs?|codemods?|benchmarks?|bench|vendor|third_party)/')


def gate_statement_evidence(g):
    reqs = [r for s in g.steps for r in s.get('requirements') or []] + list(g.chain.get('e2e') or [])
    weak = [r.get('id') for r in reqs if (r.get('basis') or '').startswith('statement') and len((r.get('why_stated') or '').strip()) < 20]
    return ('statement_evidence', not weak, 'statement requirements without a why_stated of at least 20 characters: %s -- for each, describe in "why_stated" its counterexample: an implementation '
            'that a maintainer who knows the goal would accept as correct under problem.md without this sentence (the usual meaning of its words in the domain, what the '
            'base already does for the same concept, the stated requirements) and that fails a test of this requirement; name the base code or convention it follows and that test. When no such implementation exists, the requirement is derivable: give it a repo or domain basis '
            'and take it out of problem.md' % weak[:10])


_NUM_COMMON = {'10', '12', '16', '20', '24', '30', '32', '60', '64', '100', '128', '256', '512', '1000', '1024', '2048', '4096'}


def gate_statement_value_in_base(g):
    reqs = [r for s in g.steps for r in s.get('requirements') or []] + list(g.chain.get('e2e') or [])
    exts = C.code_ext(g.lang)
    # v3 repo basis: base code the change touches or calls -- the files the reference changes and their siblings in the same directories
    near = {os.path.dirname(p) for p in g.gold_files}
    in_base = []
    for r in reqs:
        if not (r.get('basis') or '').startswith('statement'): continue
        ws = r.get('why_stated') or ''
        src = r.get('text', '') + ' ' + (r.get('basis') or '')[len('statement:'):]
        q_toks = set(re.findall(r'`([^`]{3,80})`', src)) | set(re.findall(r'"([^"\n]{3,60})"', src))
        n_toks = {n for n in re.findall(r'(?<![\w.])(\d{2,})(?![\w.])', src) if n not in _NUM_COMMON or n in q_toks}
        toks = {t for t in (q_toks | n_toks) if t.lower() not in _EV_SKIP}
        for t in sorted(toks):
            out = C.sh(['git', '-C', g.task.repo, 'grep', '-n', '-I', '-F', '-e', t, 'HEAD', '--'] + ['*' + e for e in exts]).stdout.strip().split('\n')
            hits = [x[5:] for x in out if x.startswith('HEAD:')]          # git errors share stdout (sh merges stderr): keep real matches only
            hits = [x for x in hits if os.path.dirname(x.split(':')[0]) in near and not TEST_PATH_RE.search(x.split(':')[0]) and not _EV_OUT.search(x.split(':')[0])
                    and not re.match(r'\s*(//|#|\*|/\*|<!--|--)', x.split(':', 2)[2] if x.count(':') >= 2 else '')]   # comment lines say nothing
            if hits and not any(x.split(':')[0] in ws or os.path.basename(x.split(':')[0]) in ws for x in hits[:20]):
                hp, hl, htx = (hits[0].split(':', 2) + ['', ''])[:3]
                fl = sorted({x.split(':')[0] for x in hits[:20]})
                kind = 'number' if t.isdigit() else ('`%s`' % t in src and 'backticked' or 'quoted')
                in_base.append('%s: %s "%s" is in base %s:%s `%s`; why_stated names none of %s' % (r.get('id'), kind, t, hp, hl, htx.strip()[:70],
                                                                                                fl[:5] + (['+%d' % (len(fl) - 5)] if len(fl) > 5 else [])))
                break
    return ('statement_value_in_base', not in_base, 'statement requirements pin a value or name the base already holds: %s -- the check takes from the requirement\'s '
            'text and its basis sentence every `backticked` span and every "double-quoted" span of 3 or more characters and every number of 2 or more digits, '
            'and searches the base code files in the directories of the files the reference changes (comment lines, tests, examples, docs, fixtures and '
            'scripts excluded). When that base line shows the same behaviour, give the requirement `repo: path:line` and take it out of problem.md; otherwise '
            'name one of the listed files (its path or file name) in why_stated and say how the base differs there' % in_base[:8])


_NR_STOP = {'the', 'and', 'for', 'with', 'that', 'its', 'when', 'must', 'not', 'are', 'from', 'each', 'every', 'into', 'than', 'this', 'one', 'any',
            'all', 'has', 'have', 'may', 'only', 'also', 'which', 'their', 'them', 'then', 'there', 'does'}


def _nr_toks(s):
    out = set()
    for t in re.findall(r'`[^`]+`|[A-Za-z][A-Za-z0-9_.]{2,}', s.lower()):
        t = t.strip('`.')
        if t in _NR_STOP: continue
        out.add(re.sub(r'(?<=[a-z]{3})(?:es|s|ed)$', '', t))
    return out


_FRAME_RE = re.compile(r'(?:#+\s*)?(?:currently|add|implement|make|support|introduce|extend|allow|provide|create|build|teach|enable)\b')


def gate_statement_not_restated(g):
    psents = [s for _, s in _stmt_sentences(g.ptext)]
    norm = lambda x: re.sub(r'\s+', ' ', x).strip().lower()
    allr = {r.get('id'): r for st in g.steps for r in st.get('requirements') or []}
    restated = []
    stated_all = [norm((r.get('basis') or '').partition(':')[2]) for r in allr.values() if (r.get('basis') or '').startswith('statement')]
    for st in g.steps:
        for r in st.get('requirements') or []:
            if not (r.get('basis') or '').startswith(('repo', 'domain')): continue
            t = _nr_toks(r.get('text', ''))
            if len(t) < 5: continue
            # 11-24: a `domain: follows from <id>` requirement shares words with the stated sentence it follows from; that sentence is no restatement
            src = [norm((allr[i].get('basis') or '').partition(':')[2]) for i in re.findall(r'\b(?:S\d+|E2E)\.R\d+\b', r.get('basis') or '')
                   if i in allr and (allr[i].get('basis') or '').startswith('statement')]
            # 11-26 (statemachine575s): the issue's frame -- the "Currently" gap and the request that asks for the feature -- names the
            # feature a domain requirement details; it is the goal, never a restatement (the gate made the writer delete the request)
            # 12-05 (meriyah579w S2.R8): a sentence some `statement:` requirement quotes is that requirement's sentence, needed by the solver;
            # word overlap with a repo requirement nearby (static block vs switch case, both about `await using`) is no restatement
            src = src + stated_all
            cand = [s for s in psents if not any(q and (norm(s) in q or q in norm(s)) for q in src) and not _FRAME_RE.match(norm(s))]
            best = max(((len(t & _nr_toks(s)), s) for s in cand), default=(0, ''))
            if best[0] >= 5 and best[0] / len(t) >= 0.6:
                restated.append('%s (%s) ~ "%s"' % (r.get('id'), (r.get('basis') or '').split(':')[0], best[1][:90]))
    return ('statement_not_restated', not restated, 'problem.md restates requirements whose basis is repo or domain: %s -- a solver works these out from the cited '
            'base code or the domain, so take the sentence out of problem.md (keep only the public names the tests call); when the solver cannot work it '
            'out without the sentence, the basis is `statement: <that sentence>` with its why_stated' % restated[:8]), {'restated_requirements': restated}


# ------------------------------------------------------------------------------------------------ shared_clause_tested (grading adequacy)
# A sentence that distributes one rule over several callables ("`a`, `b` and `c` must each return a new value to millisecond precision")
# is a rule for each of them. Structural sentences (argument order, file placement, implemented interface) are not distributed rules.
_SC_STOP = set("""a an the and or of to in on at by for with from as is are be been must not no that this these those it its their they them then
than when where which who whose what while each every any all both either one two only also so such do does did done has have had can may will
would should shall into onto over under same other another own more most less there here if else otherwise up out new get gets got made make makes""".split())
_SC_LIST = re.compile(r'`([A-Za-z_$][\w$.]*)`(?:\s*\([^)]*\))?(?:(?:\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)`([A-Za-z_$][\w$.]*)`(?:\s*\([^)]*\))?)+')
_SC_PRED = re.compile(r'^\s*,?\s*(?:(?:which|that)\s+)?(?:must|each|both|all)\b')
_SC_STRUCT = re.compile(r'^\s*,?\s*(?:(?:which|that)\s+)?must\s+(?:each\s+|both\s+|all\s+)?(?:(?:also\s+)?(?:take|accept|go|live|sit|be\s+(?:placed|exported|declared|defined|named|written|kept\s+in)|'
                        r'implement|extend|follow\s+the\s+conventions|keep\s+their\s+(?:names|signatures)))\b')
_SC_ID = re.compile(r'(?i)(?<![A-Za-z0-9])(S\d+|E2E|KEEP)[._]R(\d+)')


def _sc_words(t):
    t = re.sub(r'`[^`]*`', ' ', t); out = set()
    for w in re.findall(r"[A-Za-z][A-Za-z-]+", t.lower()):
        if w in _SC_STOP or len(w) < 3: continue
        out.add(w[:-1] if w.endswith('s') and len(w) > 4 else w)
    return out


def _sc_test_blocks(g):
    """{requirement id: [test text, helpers it calls expanded]} from the test files: a test runs from its title to the next title."""
    lang = g.lang
    title_re = {'go': r't\.Run\(\s*"([^"]+)"', 'py': r'^\s*(?:async\s+)?def\s+(test_\w+)', 'rs': r'(?:pub\s+)?(?:async\s+)?fn\s+(\w+)'}.get(lang, r'\b(?:test|it)(?:\.\w+)?\s*\(\s*[\'"`]([^\'"`]*)')
    helper_re = {'go': r'^func\s+(?:\([^)]*\)\s*)?(\w+)', 'py': r'^(?:async\s+)?def\s+(\w+)', 'rs': r'^\s*(?:pub(?:\([^)]*\))?\s+)?fn\s+(\w+)'}.get(
        lang, r'^(?:export\s+)?(?:async\s+)?function\s*\*?\s*(\w+)|^(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=')
    helpers, blocks = {}, {}
    for txt in g.tcode.values():
        hd = list(re.finditer(helper_re, txt, re.M))
        for i, m in enumerate(hd):
            nm = next(x for x in m.groups() if x)
            if not _SC_ID.search(nm): helpers[nm] = txt[m.start(): hd[i + 1].start() if i + 1 < len(hd) else len(txt)]
    def expand(body, seen):
        out = [body]
        for h in set(re.findall(r'[A-Za-z_$][\w$]*', body)):
            if h in helpers and h not in seen:
                seen.add(h); out.append(expand(helpers[h], seen))
        return '\n'.join(out)
    for txt in g.tcode.values():
        heads = [m for m in re.finditer(title_re, txt, re.M) if _SC_ID.search(m.group(1))]
        for i, h in enumerate(heads):
            body = expand(txt[h.start(): heads[i + 1].start() if i + 1 < len(heads) else len(txt)], set())
            for a, b in _SC_ID.findall(h.group(1)):
                blocks.setdefault('%s.R%s' % (a.upper(), b), []).append(body)
    return blocks


def gate_shared_clause_tested(g):
    callables = set()
    for p, txt in g.gold_files.items():
        if txt and p.endswith(C.code_ext(g.lang)) and not TEST_PATH_RE.search(p):
            callables |= {f['name'] for f in functions(g.lang, p, txt)}
    callables |= set(re.findall(r'(?<![\w$])([A-Za-z_$][\w$]*)\s*\(', g.tall))
    reqs = [r for s in g.steps for r in s.get('requirements') or []] + list(g.chain.get('e2e') or []) + list(g.chain.get('keep') or [])
    norm = lambda x: re.sub(r'\s+', ' ', x).strip()
    blocks = _sc_test_blocks(g)
    missing = []
    for _, sent in _stmt_sentences(g.ptext):
        if not re.search(r'\bmust\b', sent): continue
        named, pred = [], {}      # pred: name -> content words of the predicate the list shares (the text after the list)
        for m in _SC_LIST.finditer(sent):
            rest = sent[m.end():]
            if not _SC_PRED.search(rest) or _SC_STRUCT.search(rest) or len(_sc_words(rest)) < 3: continue
            for n in re.findall(r'`([A-Za-z_$][\w$.]*)`', m.group(0)):
                short = n.split('.')[-1]
                if short in callables and n not in named: named.append(n); pred[n] = _sc_words(rest)
        if len(named) < 2: continue
        P = _sc_words(sent); ns = norm(sent)
        citing = {r['id'] for r in reqs if (r.get('basis') or '').startswith('statement:') and
                  (norm(r['basis'][10:]) in ns or ns in norm(r['basis'][10:]))}
        for r in reqs:
            if r['id'] not in citing and P and len(P & _sc_words(r.get('text', '') + ' ' + (r.get('basis') or ''))) >= 0.5 * len(P): citing.add(r['id'])
        for n in named:
            short = n.split('.')[-1]; pat = re.compile(r'(?<![\w$])%s(?![\w$])' % re.escape(short))
            Pn = pred[n] - _sc_words(short); cand = set(citing)
            for r in reqs:
                txt = r.get('text', '') + ' ' + (r.get('basis') or '')
                if pat.search(txt) and Pn and len(Pn & _sc_words(txt)) >= 0.5 * len(Pn): cand.add(r['id'])
            if not any(pat.search(b) for rid in cand for b in blocks.get(rid, [])):
                missing.append('%s in "%s"' % (n, sent[:90] + ('...' if len(sent) > 90 else '')))
    return ('shared_clause_tested', not missing,
            'problem.md states one rule for several callables, and no test of a requirement that cites or restates that sentence exercises these ones: %s -- '
            'for each, give a test that checks the shared rule through that callable the id of a requirement whose basis quotes the sentence '
            '(add the id to the title of a test that already checks it, or write one), or rewrite the sentence so each callable gets its own rule' % missing[:6]), \
        dict(shared_clause_missing=missing)


POSITIONAL = {
    'ts': r'\[\s*(?:\w+\.length\s*-\s*\d+|[1-9]\d*)\s*\]', 'js': r'\[\s*(?:\w+\.length\s*-\s*\d+|[1-9]\d*)\s*\]',
    'py': r'\[\s*(?:-\d+|len\([^()]*\)\s*-\s*\d+|[1-9]\d*)\s*\]',
    'go': r'\[\s*(?:len\([^()]*\)\s*-\s*\d+|[1-9]\d*)\s*\]',
    'rs': r'\[\s*(?:[\w.]+\.len\(\)\s*-\s*\d+|[1-9]\d*)\s*\]|\.(?:last|first)\(\)',
}


def gate_order_stated(g):
    pos = re.findall(POSITIONAL[g.lang], g.tall)
    ok = not pos or re.search(r'\b(order|first|last|before|after|sorted|ascending|descending|sequence)\b', g.ptext, re.I) is not None
    return 'order_stated', ok, 'tests assert positions but problem.md states no order'


def gate_unique_titles(g):
    titles = [t for f, t in sorted(g.ttexts.items()) for t in titles_of(g.lang, t)]
    dup = sorted({t for t in titles if titles.count(t) > 1})
    return 'unique_titles', not dup, 'duplicate test titles: %s' % dup[:4]


def run_static_gates(g):
    """-> (list of (name, ok, why), extra report dict).  A gate that raises fails (v3 fails closed)."""
    out, extra = [], {}
    for fn in (gate_from_entry, gate_entries_known, gate_statement, gate_statement_names_tested, gate_statement_names_few, gate_statement_mood,
               gate_new_entries_needed, gate_call_order_stated, gate_nullish_stated, gate_new_module_paths_stated, gate_no_new_members,
               gate_changed_signatures_stated, gate_input_keys_stated, gate_statement_numbers_tested, gate_statement_transcription,
               gate_expected_values_stated, gate_requirements_basis, gate_order_stated, gate_unique_titles, gate_no_ref_names,
               gate_shared_clause_tested, gate_statement_evidence, gate_statement_value_in_base, gate_statement_not_restated, gate_standards_names,
               gate_public_what_plain):
        try:
            r = fn(g)
        except Exception as e:
            import traceback
            r = (fn.__name__[5:], False, 'the check itself failed (%s: %s); report this to the pipeline owner' % (type(e).__name__, str(e)[:160]))
            extra.setdefault('gate_errors', {})[fn.__name__] = traceback.format_exc()[-600:]
        if isinstance(r[0], tuple):
            extra.update(r[1]); r = r[0]
        out.append(r)
    try: extra.update(report_statement_values(g))
    except Exception as e: extra.setdefault('gate_errors', {})['statement_values_few'] = str(e)[:200]
    return out, extra


# ------------------------------------------------------------------------------------------------ stub_kill (v3 check.py + tools/stub_mutation.default_for)
def _split_top_bar(t):
    parts, d, cur = [], 0, ''
    for ch in t:
        if ch in '<([{': d += 1
        elif ch in '>)]}': d -= 1
        if ch == '|' and d == 0: parts.append(cur); cur = ''
        else: cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def ts_default_for(t, is_async=False):
    """v3 stub_mutation.default_for"""
    t = re.sub(r'\s+', '', t or '')
    if is_async:
        m = re.fullmatch(r'Promise<(.*)>', t)
        t = m.group(1) if m else t
    if not t or t in ('void', 'undefined'): return None
    parts = _split_top_bar(t)
    if len(parts) > 1:
        if 'undefined' in parts: return 'undefined'
        if 'null' in parts: return 'null'
        return ts_default_for(parts[0])
    if t == 'number': return '0'
    if t == 'bigint': return '0n'
    if t == 'string': return "''"
    if t == 'boolean': return 'false'
    if t == 'never': return 'THROW'
    if t == 'this': return 'this'
    if t.endswith('[]') or re.match(r'(Readonly)?Array<', t) or t.startswith('['): return '[]'
    if t.startswith('Map<') or t == 'Map': return 'new Map()'
    if t.startswith('Set<') or t == 'Set': return 'new Set()'
    m = re.fullmatch(r'Promise<(.*)>', t)
    if m:
        d = ts_default_for(m.group(1))
        return 'Promise.resolve(%s)' % ('' if d is None else d)
    if t.startswith('{') or t.startswith('Record<') or t in ('object', 'Object'): return '{}'
    if re.fullmatch(r"'[^']*'|\"[^\"]*\"|-?\d+(\.\d+)?|true|false", t): return t
    return 'undefined'


def py_default_for(t):
    t = re.sub(r'\s+', '', (t or '').strip('"\''))
    if not t or t == 'None': return None
    if re.search(r'(^Optional\[|\|None$|^None\||\|None\|)', t): return 'None'
    if t in ('int',): return '0'
    if t == 'float': return '0.0'
    if t == 'str': return "''"
    if t == 'bytes': return "b''"
    if t == 'bool': return 'False'
    if re.match(r'(list|List|Sequence|MutableSequence|Iterable|Iterator|Generator)\b', t): return '[]'
    if re.match(r'(tuple|Tuple)\b', t): return '()'
    if re.match(r'(dict|Dict|Mapping|MutableMapping)\b', t): return '{}'
    if re.match(r'(set|Set|frozenset|FrozenSet)\b', t): return 'set()'
    return 'None'


def stub_variants(g, free_span_map):
    """v3 stub_kill variants: one per reference function (outermost, not a constructor, spanning >= 3 lines, holding an added line, not a free choice)
    with a type-appropriate constant body; a non-async boolean function gives an always-true and an always-false variant.  Rust: Default::default(),
    and unimplemented!() only when that does not build.  -> [dict(path, name, label, row, forms=[text, ...])]"""
    lang = g.lang
    out = []
    for p, txt in sorted(g.gold_files.items()):
        if txt is None or p not in g.gold_added or not p.endswith(C.code_ext(lang)) or TEST_PATH_RE.search(p): continue
        rows = g.gold_added[p]
        for f in g.funcs(p):
            if not f['body'] or f['is_ctor'] or f['r1'] - f['r0'] < 2: continue
            if not any(f['r0'] <= r <= f['r1'] for r in rows): continue
            if any(a <= f['r0'] <= b for a, b in free_span_map.get(p, [])): continue
            r = (f['ret'] or '').strip()
            bodies = None
            if lang in ('ts', 'js'):
                if re.search(r'\bboolean\b', r) and not f['is_async']: bodies = [('true', '{ return true; }'), ('false', '{ return false; }')]
                else:
                    d = ts_default_for(r, f['is_async'])
                    bodies = [(None, '{ }' if d is None else ('{ throw new Error("stub"); }' if d == 'THROW' else '{ return %s; }' % d))]
            elif lang == 'py':
                if re.sub(r'\s+', '', r) == 'bool' and not f['is_async']: bodies = [('True', 'return True'), ('False', 'return False')]
                else:
                    d = py_default_for(r)
                    bodies = [(None, 'pass' if d is None else 'return %s' % d)]
            elif lang == 'go':
                rn = f['ret_node']
                if rn is None: bodies = [(None, '{}')]
                elif rn.type == 'parameter_list':
                    ents, named = [], False
                    for c in rn.named_children:
                        ty = _t(c.child_by_field_name('type'), f['src'])
                        nm = c.children_by_field_name('name')
                        if nm: named = True
                        ents += [ty] * max(1, len(nm))
                    if named: bodies = [(None, '{ return }')]
                    elif len(ents) == 1 and ents[0] == 'bool': bodies = [('true', '{ return true }'), ('false', '{ return false }')]
                    else: bodies = [(None, '{ return ' + ', '.join('*new(%s)' % t for t in ents) + ' }')]
                else:
                    t = _t(rn, f['src']).strip()
                    bodies = [('true', '{ return true }'), ('false', '{ return false }')] if t == 'bool' else [(None, '{ return *new(%s) }' % t)]
            elif lang == 'rs':
                t = r.lstrip('-> ').strip()
                if not t or t == '()': bodies = [(None, '{}')]
                elif t == 'bool' and not f['is_async']: bodies = [('true', '{ true }'), ('false', '{ false }')]
                else: bodies = [(None, '{ Default::default() }', '{ unimplemented!() }')]
            for b in bodies:
                lab = f['qual'] if b[0] is None else '%s=%s' % (f['qual'], b[0])
                out.append(dict(path=p, name=f['qual'], label=lab, row=f['r0'], forms=[stub_source(lang, f, txt, x) for x in b[1:]]))
    seen, uniq = set(), []
    for v in out:
        if (v['path'], v['label'], v['row']) not in seen: seen.add((v['path'], v['label'], v['row'])); uniq.append(v)
    if len(uniq) > 100:   # sample evenly across files and functions
        by = collections.OrderedDict()
        for v in uniq: by.setdefault(v['path'], []).append(v)
        per = max(4, 100 // len(by))
        uniq = [v for lst in by.values() for v in lst[::max(1, len(lst) // per)][:per]]
    return uniq


def stub_source(lang, f, src_text, body_repl):
    """source text with the function body replaced"""
    src = src_text.encode('utf8', 'replace')
    b0, b1, bt = f['body']
    return (src[:b0] + body_repl.encode() + src[b1:]).decode('utf8', 'replace')
