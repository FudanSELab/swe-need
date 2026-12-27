#!/usr/bin/env python3
"""
Static AST measurement of cross-benchmark `interface naming rate` and
`existing-entry-point share`, implementing the static AST rules described in
Section 4.4 of the SWE-Need paper with zero model calls.

Dataset paths can be configured via environment variables (`FEATUREBENCH_JSONL_GZ`,
`FEABENCH_LITE_JSON`, `FEABENCH_LITE_STD_JSON`, `DEEPSWE_TASKS_DIR`,
`DEEPSWE_ROWS_JSON`, `FEATBENCH_V1_JSON`, `SWEBENCH_PRO_JSONL_GZ`) or placed under
`scripts/data/`. Run with:
  python3 scripts/measure_interface_naming.py --smoke
  python3 scripts/measure_interface_naming.py --bench featurebench feabench deepswe featbench
"""
import argparse
import collections
import concurrent.futures
import gzip
import io
import json
import os
import random
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, os.path.join(REPO_ROOT, 'static'))
import tsdefs  # noqa: E402

CACHE_DIR = os.environ.get('SWENEED_AST_CACHE_DIR', os.path.join(HERE, '.cache_bench_tokens'))

TOKEN_BYTES_RE = re.compile(rb'[A-Za-z_][A-Za-z0-9_]*')
TOKEN_STR_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')

EXT_BY_LANG = {
    'python': ('.py',),
    'go': ('.go',),
    'rust': ('.rs',),
    'typescript': ('.ts', '.tsx', '.mts', '.cts'),
    'javascript': ('.js', '.jsx', '.mjs', '.cjs'),
}


def lang_of_path(path: str) -> str | None:
    p = path.lower()
    for lg, exts in EXT_BY_LANG.items():
        if p.endswith(exts):
            return lg
    return None

TEST_PATH_RE = re.compile(
    r'(^|/)(tests?|__tests__|testing|spec|specs|testdata|fixtures?|benches|benchmarks?|examples?|demos?|docs?|vendor|node_modules)(/|$)'
    r'|(_test\.go$|_test\.py$|^test_[^/]*\.py$|/test_[^/]*\.py$|\.test\.[jt]sx?$|'
    r'\.spec\.[jt]sx?$|\.test-d\.ts$|^conftest\.py$|/conftest\.py$)',
    re.I,
)


def is_prod_source(path: str, lang: str) -> bool:
    p = path.lstrip('/')
    if not p.endswith(EXT_BY_LANG[lang]):
        return False
    if TEST_PATH_RE.search(p):
        return False
    return True


def is_public_python_module(path: str) -> bool:
    """True iff no path segment starts with '_' except '__init__.py'."""
    parts = [seg for seg in path.lstrip('/').split('/') if seg]
    for seg in parts[:-1]:
        if seg.startswith('_'):
            return False
    leaf = parts[-1]
    if leaf == '__init__.py':
        return True
    return not leaf.startswith('_')


def parse_unified_diff(diff_text: str):
    """
    Parse unified git diff into list of file records:
      {'old_path': str|None, 'new_path': str|None, 'hunks': [(old_start, old_count, new_start, new_count, lines)]}
    """
    files = []
    cur = None
    lines = diff_text.splitlines(keepends=True)
    i = 0
    hunk_hdr = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
    while i < len(lines):
        line = lines[i]
        if line.startswith('diff --git '):
            if cur is not None:
                files.append(cur)
            m = re.match(r'^diff --git a/(.*?) b/(.*?)\r?\n?$', line)
            cur = {
                'old_path': m.group(1) if m else None,
                'new_path': m.group(2) if m else None,
                'is_new': False,
                'is_deleted': False,
                'hunks': [],
            }
            i += 1
            continue
        if cur is None:
            i += 1
            continue
        if line.startswith('new file mode'):
            cur['is_new'] = True
        elif line.startswith('deleted file mode'):
            cur['is_deleted'] = True
        elif line.startswith('--- '):
            p = line[4:].strip()
            if p == '/dev/null':
                cur['is_new'] = True
                cur['old_path'] = None
            elif p.startswith('a/'):
                cur['old_path'] = p[2:]
        elif line.startswith('+++ '):
            p = line[4:].strip()
            if p == '/dev/null':
                cur['is_deleted'] = True
                cur['new_path'] = None
            elif p.startswith('b/'):
                cur['new_path'] = p[2:]
        elif line.startswith('@@ '):
            m = hunk_hdr.match(line)
            if m:
                os_ = int(m.group(1))
                oc = int(m.group(2)) if m.group(2) is not None else 1
                ns = int(m.group(3))
                nc = int(m.group(4)) if m.group(4) is not None else 1
                hlines = []
                i += 1
                while i < len(lines):
                    hl = lines[i]
                    if hl.startswith(('diff --git ', '@@ ')):
                        break
                    if hl.startswith((' ', '+', '-')):
                        hlines.append(hl)
                    elif hl.startswith('\\ No newline'):
                        pass
                    else:
                        break
                    i += 1
                cur['hunks'].append((os_, oc, ns, nc, hlines))
                continue
        i += 1
    if cur is not None:
        files.append(cur)
    return files


def apply_file_hunks(before_bytes: bytes | None, fdiff: dict, reverse: bool = False):
    """
    Apply `fdiff` hunks forward (or in reverse if reverse=True) to `before_bytes`.
    Returns (after_bytes | None, added_0based_lines: set[int]).
    """
    if not reverse and fdiff['is_deleted']:
        return None, set()
    if reverse and fdiff['is_new']:
        return None, set()

    src_lines = [] if before_bytes is None else before_bytes.decode('utf-8', 'replace').splitlines(keepends=True)
    out = []
    added_rows = set()
    src_idx = 0  # 0-based index into src_lines

    for os_, oc, ns, nc, hlines in fdiff['hunks']:
        start_src = (ns - 1 if reverse else os_ - 1)
        if start_src < 0:
            start_src = 0
        # Copy unchanged lines up to hunk start
        while src_idx < start_src and src_idx < len(src_lines):
            out.append(src_lines[src_idx])
            src_idx += 1
        for hl in hlines:
            tag, body = hl[0], hl[1:]
            if reverse:
                tag = '+' if tag == '-' else ('-' if tag == '+' else ' ')
            if tag == ' ':
                if src_idx < len(src_lines):
                    out.append(src_lines[src_idx])
                    src_idx += 1
                else:
                    out.append(body)
            elif tag == '-':
                src_idx += 1
            elif tag == '+':
                added_rows.add(len(out))
                out.append(body)

    while src_idx < len(src_lines):
        out.append(src_lines[src_idx])
        src_idx += 1

    text = ''.join(out)
    return text.encode('utf-8'), added_rows


def _gh_token():
    try:
        r = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return os.environ.get('GITHUB_TOKEN', '')


GH_TOKEN = _gh_token()


SKIP_TOKEN_EXT = (
    '.min.js', '.map', '.lock', '.svg', '.png', '.jpg', '.jpeg', '.gif', '.ico',
    '.woff', '.woff2', '.ttf', '.eot', '.pdf', '.zip', '.gz', '.tar', '.parquet',
    '.npy', '.npz', '.pkl', '.pt', '.bin', '.onnx', '.wasm',
)
_COMMIT_LOCKS = collections.defaultdict(lambda: __import__('threading').Lock())


def _should_tokenize_file(rel: str, size: int) -> bool:
    if size <= 0 or size > 1024 * 1024:
        return False
    low = rel.lstrip('/').lower()
    if low.startswith('.git/') or re.search(r'(^|/)(node_modules|vendor|dist)(/|$)', low):
        return False
    if low.endswith(SKIP_TOKEN_EXT):
        return False
    return True


def open_commit_stream(repo: str, commit: str, retries: int = 4):
    url = f'https://codeload.github.com/{repo}/tar.gz/{commit}'
    headers = {'User-Agent': 'swe-need-bench-eval/1.0'}
    if GH_TOKEN:
        headers['Authorization'] = f'Bearer {GH_TOKEN}'
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(req, timeout=120)
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'Failed opening {url}: {last_err}')


def load_commit_snapshot(repo: str, commit: str, needed_paths: set[str]):
    """
    Returns (all_tokens: set[str], files_map: dict[str, bytes]) for `(repo, commit)`.
    Streams tarball directly without buffering multi-hundred-MB archives in RAM.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    safe_key = f"{repo.replace('/', '__')}__{commit[:12]}"
    with _COMMIT_LOCKS[safe_key]:
        tok_cache = os.path.join(CACHE_DIR, f'{safe_key}.tokens.gz')
        files_cache = os.path.join(CACHE_DIR, f'{safe_key}.files.json.gz')

        cached_tokens = None
        cached_files = {}
        if os.path.exists(tok_cache):
            try:
                with gzip.open(tok_cache, 'rt', encoding='utf-8') as f:
                    cached_tokens = set(f.read().splitlines())
            except Exception:
                cached_tokens = None
        if os.path.exists(files_cache):
            try:
                with gzip.open(files_cache, 'rt', encoding='utf-8') as f:
                    raw = json.load(f)
                    cached_files = {k: v.encode('utf-8') for k, v in raw.items()}
            except Exception:
                cached_files = {}

        if cached_tokens is not None and needed_paths.issubset(cached_files.keys()):
            return cached_tokens, cached_files

        tokens = set() if cached_tokens is None else cached_tokens
        fetched_files = dict(cached_files)
        present_needed = set()

        with open_commit_stream(repo, commit) as resp:
            with tarfile.open(mode='r|gz', fileobj=resp) as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    parts = member.name.split('/', 1)
                    if len(parts) < 2:
                        continue
                    rel = parts[1]
                    want_file = rel in needed_paths
                    want_tok = (cached_tokens is None) and _should_tokenize_file(rel, member.size)
                    if not want_file and not want_tok:
                        continue
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    data = fobj.read()
                    if want_file:
                        fetched_files[rel] = data
                        present_needed.add(rel)
                    if want_tok and b'\x00' not in data[:4096]:
                        for m in TOKEN_BYTES_RE.finditer(data):
                            tok = m.group(0).decode('ascii', 'ignore')
                            if tok:
                                tokens.add(tok)

        for p in needed_paths - present_needed:
            fetched_files.setdefault(p, b'')

        if cached_tokens is None:
            with gzip.open(tok_cache, 'wt', encoding='utf-8') as f:
                f.write('\n'.join(sorted(tokens)))
        with gzip.open(files_cache, 'wt', encoding='utf-8') as f:
            json.dump({k: v.decode('utf-8', 'replace') for k, v in fetched_files.items()}, f)

        return tokens, fetched_files


def _rust_cfg_test_spans(root_node, src: bytes):
    """Return (start_row, end_row) spans of `#[cfg(test)] mod ...` items in Rust."""
    spans = []
    children = list(root_node.children)
    for idx, ch in enumerate(children):
        if ch.type == 'mod_item':
            # Inspect preceding sibling attribute_items
            j = idx - 1
            is_cfg_test = False
            while j >= 0 and children[j].type in ('attribute_item', 'line_comment', 'block_comment'):
                if children[j].type == 'attribute_item':
                    txt = src[children[j].start_byte:children[j].end_byte].decode('utf-8', 'replace')
                    if re.search(r'#\s*\[\s*cfg\s*\(\s*test\b', txt):
                        is_cfg_test = True
                        break
                j -= 1
            if is_cfg_test:
                spans.append((ch.start_point[0], ch.end_point[0]))
    return spans


def _js_cjs_defs_and_exports(root_node, src: bytes):
    """
    Detect CommonJS exported identifiers and direct CommonJS function/class property
    definitions (`exports.foo = function...`, `Mod.foo = async () => ...` where
    `const Mod = module.exports` or `module.exports = Mod`, and `module.exports = { foo() {} }`).
    Returns (exported_top_names: set[str], extra_defs: list[tsdefs.Def]).
    """
    src_text = src.decode('utf-8', 'replace')
    exported_names = set()
    cjs_objs = {'exports', 'module.exports'}

    for m in re.finditer(r'\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:module\.)?exports\b', src_text):
        cjs_objs.add(m.group(1))
    for m in re.finditer(r'\bmodule\.exports\s*=\s*([A-Za-z_$][A-Za-z0-9_$]*)\b', src_text):
        exported_names.add(m.group(1))
        cjs_objs.add(m.group(1))
    for m in re.finditer(r'\bmodule\.exports\s*=\s*\{([^}]*)\}', src_text, re.S):
        for part in m.group(1).split(','):
            part = part.strip()
            km = re.match(r'^([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::|$)', part)
            if km:
                exported_names.add(km.group(1))

    extra = []
    FN_TYPES = {'function_expression', 'arrow_function', 'generator_function', 'class'}

    def walk_cjs(n, in_fn=False):
        if n.type in ('function_declaration', 'function_expression', 'arrow_function', 'method_definition'):
            in_fn = True
        if not in_fn and n.type == 'assignment_expression':
            lhs = n.child_by_field_name('left')
            rhs = n.child_by_field_name('right')
            if lhs is not None and rhs is not None:
                lhs_txt = src[lhs.start_byte:lhs.end_byte].decode('utf-8', 'replace').strip()
                if lhs.type == 'member_expression':
                    obj = lhs.child_by_field_name('object')
                    prop = lhs.child_by_field_name('property')
                    if obj is not None and prop is not None:
                        obj_txt = src[obj.start_byte:obj.end_byte].decode('utf-8', 'replace').strip()
                        prop_txt = src[prop.start_byte:prop.end_byte].decode('utf-8', 'replace').strip()
                        if obj_txt in cjs_objs and prop_txt != 'exports':
                            if rhs.type in FN_TYPES:
                                kind = 'class' if rhs.type == 'class' else 'function'
                                extra.append(tsdefs.Def(
                                    kind=kind, name=prop_txt, qual=prop_txt,
                                    nl=prop.start_point[0], nc=prop.start_point[1],
                                    start=n.start_point[0], end=n.end_point[0],
                                    sig_end=prop.start_point[0], parent=None,
                                    exported=True, vis=None, idx=-1, nested=False,
                                ))
                            elif rhs.type == 'identifier':
                                exported_names.add(src[rhs.start_byte:rhs.end_byte].decode('utf-8', 'replace').strip())
                elif lhs_txt == 'module.exports' and rhs.type == 'object':
                    for ch in rhs.named_children:
                        if ch.type == 'method_definition':
                            nm = ch.child_by_field_name('name')
                            if nm is not None:
                                ptxt = src[nm.start_byte:nm.end_byte].decode('utf-8', 'replace')
                                extra.append(tsdefs.Def(
                                    kind='function', name=ptxt, qual=ptxt,
                                    nl=nm.start_point[0], nc=nm.start_point[1],
                                    start=ch.start_point[0], end=ch.end_point[0],
                                    sig_end=nm.start_point[0], parent=None,
                                    exported=True, vis=None, idx=-1, nested=False,
                                ))
                        elif ch.type == 'pair':
                            k = ch.child_by_field_name('key')
                            v = ch.child_by_field_name('value')
                            if k is not None and v is not None and v.type in FN_TYPES:
                                ptxt = src[k.start_byte:k.end_byte].decode('utf-8', 'replace').strip('\'"')
                                extra.append(tsdefs.Def(
                                    kind='class' if v.type == 'class' else 'function',
                                    name=ptxt, qual=ptxt,
                                    nl=k.start_point[0], nc=k.start_point[1],
                                    start=ch.start_point[0], end=ch.end_point[0],
                                    sig_end=k.start_point[0], parent=None,
                                    exported=True, vis=None, idx=-1, nested=False,
                                ))
        for c in n.children:
            walk_cjs(c, in_fn)

    walk_cjs(root_node, False)
    return exported_names, extra


def _ts_member_is_private(root_node, d_nl: int, src: bytes) -> bool:
    line = src.decode('utf-8', 'replace').splitlines()[d_nl] if d_nl >= 0 else ''
    return bool(re.match(r'^\s*(private|protected)\b', line))


def extract_public_defs(lang: str, path: str, src_bytes: bytes):
    """
    Extract public symbol definitions `(kind, name, qual, nl)` from `src_bytes`
    following the AST rules in Section 4.4 of the SWE-Need paper.
    """
    if not src_bytes or not is_prod_source(path, lang):
        return []
    if lang == 'python' and not is_public_python_module(path):
        return []

    parsed = tsdefs.parse_file(lang, path, src_bytes)
    defs = parsed['defs']
    out = []

    if lang == 'python':
        for d in defs:
            if d.nested or d.kind not in ('function', 'method', 'class'):
                continue
            if d.name.startswith('_'):
                continue
            # Ensure any enclosing classes are also public
            p = d.parent
            ok_parent = True
            while p is not None:
                pd = defs[p]
                if pd.kind != 'class' or pd.name.startswith('_'):
                    ok_parent = False
                    break
                p = pd.parent
            if ok_parent:
                out.append(d)

    elif lang == 'go':
        for d in defs:
            if d.nested or d.kind not in ('function', 'method', 'struct', 'interface', 'type'):
                continue
            if d.name and d.name[0].isupper():
                out.append(d)

    elif lang == 'rust':
        cfg_spans = _rust_cfg_test_spans(parsed['root'], src_bytes)
        for d in defs:
            if d.nested or d.kind not in ('function', 'method', 'struct', 'enum', 'trait', 'type'):
                continue
            if any(s <= d.nl <= e for s, e in cfg_spans):
                continue
            in_pub_trait = (d.parent is not None and defs[d.parent].kind == 'trait' and defs[d.parent].vis == 'pub')
            if d.vis == 'pub' or in_pub_trait:
                out.append(d)

    elif lang in ('typescript', 'javascript'):
        cjs_names, cjs_defs = _js_cjs_defs_and_exports(parsed['root'], src_bytes)
        # Fix tsdefs.py dropping `exp=True` on `export const/let/var fn = (...) => ...`
        exp_decl_lines = set()
        gen_fn_lines = set()
        for top_n in parsed['root'].children:
            if top_n.type == 'export_statement':
                for ch in top_n.children:
                    if ch.type in ('lexical_declaration', 'variable_declaration'):
                        for vd in ch.children:
                            if vd.type == 'variable_declarator':
                                nm_n = vd.child_by_field_name('name')
                                val_n = vd.child_by_field_name('value')
                                if nm_n is not None:
                                    exp_decl_lines.add((nm_n.start_point[0], src_bytes[nm_n.start_byte:nm_n.end_byte].decode('utf-8', 'replace')))
                                    if val_n is not None and val_n.type in ('generator_function', 'class'):
                                        gen_fn_lines.add((nm_n.start_point[0], 'class' if val_n.type == 'class' else 'function'))
        for d in defs:
            if d.parent is None and (d.name in cjs_names or (d.nl, d.name) in exp_decl_lines):
                d.exported = True
            for gl, gkind in gen_fn_lines:
                if d.parent is None and d.nl == gl and d.kind == 'const':
                    d.kind = gkind
        for d in defs:
            if d.parent is not None and defs[d.parent].exported and d.kind == 'method':
                d.exported = True
        for d in list(defs) + cjs_defs:
            if d.nested or d.kind not in ('function', 'method', 'class', 'interface', 'type', 'enum'):
                continue
            if not d.exported or d.name in ('default', 'constructor') or d.name.startswith('#'):
                continue
            if _ts_member_is_private(parsed['root'], d.nl, src_bytes):
                continue
            out.append(d)

    return out


def extract_all_added_callables(lang: str, path: str, before_bytes: bytes | None, after_bytes: bytes | None, added_lines: set[int]):
    """
    For Metric 2 (Section 4.4 of the SWE-Need paper): functions, methods or classes newly declared on added
    production lines of Delta* (regardless of export visibility).
    """
    if not after_bytes or not is_prod_source(path, lang):
        return set()
    before_quals = set()
    if before_bytes:
        bp = tsdefs.parse_file(lang, path, before_bytes)
        b_extra = _js_cjs_defs_and_exports(bp['root'], before_bytes)[1] if lang in ('typescript', 'javascript') else []
        for d in list(bp['defs']) + b_extra:
            if d.kind in ('function', 'method', 'class', 'struct'):
                before_quals.add((d.kind, d.qual))
    names = set()
    ap = tsdefs.parse_file(lang, path, after_bytes)
    rs_cfg_spans = _rust_cfg_test_spans(ap['root'], after_bytes) if lang == 'rust' else []
    a_extra = _js_cjs_defs_and_exports(ap['root'], after_bytes)[1] if lang in ('typescript', 'javascript') else []
    for d in list(ap['defs']) + a_extra:
        if any(s <= d.nl <= e for s, e in rs_cfg_spans):
            continue
        if d.kind in ('function', 'method', 'class', 'struct') and d.nl in added_lines:
            if (d.kind, d.qual) not in before_quals and d.name not in ('__init__', 'constructor', 'default'):
                names.add(d.name)
    return names


def extract_test_invoked_identifiers(test_files_after: list[tuple[str, bytes, set[int] | None]]) -> set[str]:
    """
    Extract identifiers invoked (or referenced on added test lines) in H,
    excluding test-local helper definitions (Section 4.4 of the SWE-Need paper).
    """
    local_defs = set()
    called = set()
    CALL_NODE_TYPES = {
        'call', 'call_expression', 'new_expression', 'struct_expression',
        'composite_literal', 'macro_invocation',
    }

    for path, src_bytes, added_lines in test_files_after:
        tlang = lang_of_path(path)
        if not src_bytes or tlang is None:
            continue
        parsed = tsdefs.parse_file(tlang, path, src_bytes)
        for d in parsed['defs']:
            if d.kind in ('function', 'method', 'class', 'struct'):
                local_defs.add(d.name)

        def walk(n):
            if n.type in CALL_NODE_TYPES:
                if added_lines is None or any(r in added_lines for r in range(n.start_point[0], n.end_point[0] + 1)):
                    fn = (
                        n.child_by_field_name('function')
                        or n.child_by_field_name('type')
                        or n.child_by_field_name('constructor')
                        or n.child_by_field_name('macro')
                        or n.child_by_field_name('name')
                    )
                    target = fn if fn is not None else n
                    txt = src_bytes[target.start_byte:target.end_byte].decode('utf-8', 'replace')
                    for tok in TOKEN_STR_RE.findall(txt):
                        called.add(tok)
            for c in n.children:
                walk(c)

        walk(parsed['root'])

    return called - local_defs


def evaluate_task(task: dict) -> dict:
    """
    Evaluate one benchmark task:
      task = {
        'id': str, 'repo': str, 'base_commit': str, 'lang': str,
        'statement': str, 'patch': str, 'test_patch': str,
        'mode': 'standard' | 'featurebench_carved',
      }
    """
    lang = task['lang']
    prod_diffs = parse_unified_diff(task['patch'])
    test_diffs = parse_unified_diff(task['test_patch'] or '')

    needed_paths = set()
    for fd in prod_diffs + test_diffs:
        if fd['old_path']:
            needed_paths.add(fd['old_path'])
        if fd['new_path']:
            needed_paths.add(fd['new_path'])

    if task['mode'] == 'featurebench_carved':
        base_tokens, r_files, solved_files, prod_added_map, test_files_after = _build_featurebench_state(
            task['repo'], task['base_commit'], prod_diffs, test_diffs, task.get('_fb_all_needed', needed_paths)
        )
    else:
        commit_tokens, commit_files = load_commit_snapshot(
            task['repo'], task['base_commit'], task.get('_commit_all_needed', needed_paths)
        )
        base_tokens = commit_tokens
        r_files = {}
        solved_files = {}
        prod_added_map = {}
        for fd in prod_diffs:
            old_p = fd['old_path']
            new_p = fd['new_path']
            if not new_p:
                continue
            before_b = None if fd['is_new'] else commit_files.get(old_p or new_p, b'')
            after_b, added_rows = apply_file_hunks(before_b, fd, reverse=False)
            r_files[new_p] = before_b
            solved_files[new_p] = after_b
            prod_added_map[new_p] = added_rows

        test_files_after = []
        for fd in test_diffs:
            old_p = fd['old_path']
            new_p = fd['new_path']
            if not new_p:
                continue
            before_b = None if fd['is_new'] else commit_files.get(old_p or new_p, b'')
            after_b, added_rows = apply_file_hunks(before_b, fd, reverse=False)
            if after_b:
                test_files_after.append((new_p, after_b, None if fd['is_new'] else added_rows))

    # Extract new public symbols in Delta* absent as whole tokens from R (inferring language per file)
    new_pub_symbols = {}  # identifier -> kind
    all_new_callables_absent_r = set()

    for path, after_b in solved_files.items():
        flang = lang_of_path(path)
        if not after_b or flang is None or not is_prod_source(path, flang):
            continue
        before_b = r_files.get(path)
        added_rows = prod_added_map.get(path, set())

        before_pub_quals = set()
        if before_b:
            for d in extract_public_defs(flang, path, before_b):
                before_pub_quals.add((d.kind, d.qual))

        for d in extract_public_defs(flang, path, after_b):
            if d.nl in added_rows and (d.kind, d.qual) not in before_pub_quals:
                if d.name not in base_tokens:
                    new_pub_symbols.setdefault(d.name, d.kind)

        for cname in extract_all_added_callables(flang, path, before_b, after_b, added_rows):
            if cname not in base_tokens:
                all_new_callables_absent_r.add(cname)

    q_text = clean_statement(task['statement'], task.get('bench', ''))
    q_tokens = set(TOKEN_STR_RE.findall(q_text))
    named_syms = sorted(s for s in new_pub_symbols if s in q_tokens)

    invoked_in_h = extract_test_invoked_identifiers(test_files_after)
    h_new_calls = sorted(all_new_callables_absent_r & invoked_in_h)

    return {
        'id': task['id'],
        'repo': task['repo'],
        'lang': lang,
        'n_new_pub': len(new_pub_symbols),
        'n_named': len(named_syms),
        'new_pub': sorted(new_pub_symbols.keys()),
        'named': named_syms,
        'existing_entry_only': (len(h_new_calls) == 0),
        'h_new_calls': h_new_calls,
    }


_FB_TAR_LOCK = collections.defaultdict(lambda: __import__('threading').Lock())
_FB_COMMIT_INDEX = {}  # (repo, commit) -> (token_file_counts: Counter, needed_blobs: dict[str, bytes])


def _get_fb_commit_index(repo: str, commit: str, all_needed: set[str]):
    key = (repo, commit)
    with _FB_TAR_LOCK[key]:
        if key in _FB_COMMIT_INDEX and all_needed.issubset(_FB_COMMIT_INDEX[key][1].keys()):
            return _FB_COMMIT_INDEX[key]

        tar_dir = os.environ.get('SWENEED_FB_TAR_DIR', os.path.join(CACHE_DIR, 'fb_tars'))
        os.makedirs(tar_dir, exist_ok=True)
        local_tar = os.path.join(tar_dir, f"{repo.replace('/', '__')}__{commit[:12]}.tar.gz")

        counts = collections.Counter()
        blobs = {}

        def _scan_tf(tf):
            for member in tf:
                if not member.isfile():
                    continue
                parts = member.name.split('/', 1)
                if len(parts) < 2:
                    continue
                rel = parts[1]
                want_blob = rel in all_needed
                want_tok = _should_tokenize_file(rel, member.size)
                if not want_blob and not want_tok:
                    continue
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                data = fobj.read()
                if want_blob:
                    blobs[rel] = data
                if want_tok and b'\x00' not in data[:4096]:
                    ftoks = {m.group(0).decode('ascii', 'ignore') for m in TOKEN_BYTES_RE.finditer(data)}
                    ftoks.discard('')
                    for t in ftoks:
                        counts[t] += 1

        if os.path.exists(local_tar):
            with tarfile.open(local_tar, mode='r:gz') as tf:
                _scan_tf(tf)
        else:
            with open_commit_stream(repo, commit) as resp:
                with tarfile.open(mode='r|gz', fileobj=resp) as tf:
                    _scan_tf(tf)

        for p in all_needed:
            blobs.setdefault(p, b'')
        _FB_COMMIT_INDEX[key] = (counts, blobs)
        return counts, blobs


def _tokens_of_bytes(data: bytes | None) -> set[str]:
    if not data or b'\x00' in data[:4096]:
        return set()
    s = {m.group(0).decode('ascii', 'ignore') for m in TOKEN_BYTES_RE.finditer(data)}
    s.discard('')
    return s


def _build_featurebench_state(repo: str, commit: str, prod_diffs: list, test_diffs: list, all_needed: set[str]):
    """
    Exact state builder for FeatureBench carved tasks in O(|touched files|) per task
    after indexing each of the 24 commits once!
    """
    counts, blobs = _get_fb_commit_index(repo, commit, all_needed)

    prod_map = {fd['old_path'] or fd['new_path']: fd for fd in prod_diffs if (fd['old_path'] or fd['new_path'])}
    test_map = {fd['old_path'] or fd['new_path']: fd for fd in test_diffs if (fd['old_path'] or fd['new_path'])}
    touched = set(prod_map.keys()) | set(test_map.keys())

    r_files = {}
    solved_files = {}
    prod_added_map = {}
    test_files_after = []
    delta_counts = collections.Counter()

    for rel in touched:
        commit_b = blobs.get(rel, b'')
        counted_in_index = _should_tokenize_file(rel, len(commit_b))
        old_toks = _tokens_of_bytes(commit_b) if counted_in_index else set()

        if rel in prod_map and rel not in test_map:
            fd = prod_map[rel]
            masked_b, _ = apply_file_hunks(commit_b, fd, reverse=False)
            _, added_in_delta = apply_file_hunks(masked_b, fd, reverse=True)
            r_files[rel] = masked_b
            solved_files[rel] = commit_b
            prod_added_map[rel] = added_in_delta
            r_blob = masked_b
        else:
            inter_b = commit_b
            if rel in prod_map:
                inter_b, _ = apply_file_hunks(inter_b, prod_map[rel], reverse=False)
            fd = test_map[rel]
            masked_b, _ = apply_file_hunks(inter_b if inter_b is not None else b'', fd, reverse=False)
            _, added_in_h = apply_file_hunks(masked_b, fd, reverse=True)
            test_files_after.append((rel, commit_b, None if masked_b is None else added_in_h))
            r_blob = masked_b

        new_toks = _tokens_of_bytes(r_blob) if (r_blob and _should_tokenize_file(rel, len(r_blob))) else set()
        for t in old_toks - new_toks:
            delta_counts[t] -= 1
        for t in new_toks - old_toks:
            delta_counts[t] += 1

    class _MaskedTokenSet:
        def __contains__(self, tok: str) -> bool:
            return (counts.get(tok, 0) + delta_counts.get(tok, 0)) > 0

    return _MaskedTokenSet(), r_files, solved_files, prod_added_map, test_files_after


def clean_statement(stmt: str, bench: str) -> str:
    if bench == 'deepswe':
        stmt = re.sub(
            r'IMPORTANT:\s*Please work on this in a new branch from main and commit everything when you are done\.\s*$',
            '',
            stmt.strip(),
        )
    return stmt


def load_benchmarks(names: list[str], smoke: bool = False) -> dict[str, list[dict]]:
    out = {}
    if 'featurebench' in names:
        tasks = []
        fb_path = os.environ.get('FEATUREBENCH_JSONL_GZ', os.path.join(HERE, 'data', 'featurebench_full.jsonl.gz'))
        with gzip.open(fb_path, 'rt', encoding='utf-8') as f:
            for line in f:
                r = json.loads(line)
                patch = r['patch']
                if not patch or not patch.strip():
                    continue  # lv2 from-scratch tasks without base repository R
                tasks.append({
                    'bench': 'featurebench',
                    'id': r['instance_id'],
                    'repo': r['repo'],
                    'base_commit': r['base_commit'],
                    'lang': 'python',
                    'statement': r['problem_statement'],
                    'patch': patch,
                    'test_patch': r.get('test_patch') or '',
                    'mode': 'featurebench_carved',
                })
        out['featurebench'] = tasks[:3] if smoke else tasks

    if 'feabench' in names:
        p = os.environ.get('FEABENCH_LITE_JSON', os.path.join(HERE, 'data', 'feabench_lite.json'))
        rows = json.load(open(p))
        tasks = []
        for r in rows:
            tasks.append({
                'bench': 'feabench',
                'id': r['instance_id'],
                'repo': r['repo'],
                'base_commit': r['base_commit'],
                'lang': 'python',
                'statement': r['problem_statement'],
                'patch': r['patch'],
                'test_patch': r.get('test_patch') or '',
                'mode': 'standard',
            })
        out['feabench'] = tasks[:3] if smoke else tasks

    if 'feabench_raw' in names:
        p = os.environ.get('FEABENCH_LITE_STD_JSON', os.path.join(HERE, 'data', 'feabench_lite_standard.json'))
        rows = json.load(open(p))
        tasks = []
        for r in rows:
            tasks.append({
                'bench': 'feabench_raw',
                'id': r['instance_id'],
                'repo': r['repo'],
                'base_commit': r['base_commit'],
                'lang': 'python',
                'statement': r['problem_statement'],
                'patch': r['patch'],
                'test_patch': r.get('test_patch') or '',
                'mode': 'standard',
            })
        out['feabench_raw'] = tasks[:3] if smoke else tasks

    if 'deepswe' in names:
        ds_root = os.environ.get('DEEPSWE_TASKS_DIR', os.path.join(HERE, 'data', 'deepswe', 'tasks'))
        rows = json.load(open(os.environ.get('DEEPSWE_ROWS_JSON', os.path.join(HERE, 'data', 'deepswe', 'rows.json'))))
        tasks = []
        for r in rows:
            tid = r['t']
            repo = r['repo'].split('github.com/')[-1].rstrip('/').removesuffix('.git')
            tdir = os.path.join(ds_root, tid)
            toml_txt = open(os.path.join(tdir, 'task.toml')).read()
            m = re.search(r'base_commit_hash\s*=\s*"([0-9a-f]+)"', toml_txt)
            base_sha = m.group(1)
            tasks.append({
                'bench': 'deepswe',
                'id': tid,
                'repo': repo,
                'base_commit': base_sha,
                'lang': r['lang'],
                'statement': open(os.path.join(tdir, 'instruction.md')).read(),
                'patch': open(os.path.join(tdir, 'solution', 'solution.patch'), errors='replace').read(),
                'test_patch': open(os.path.join(tdir, 'tests', 'test.patch'), errors='replace').read(),
                'mode': 'standard',
            })
        out['deepswe'] = tasks[:3] if smoke else tasks

    if 'featbench' in names:
        def _gh_files_to_diff(fobjs):
            if isinstance(fobjs, str):
                return fobjs
            chunks = []
            for fo in (fobjs or []):
                fn = fo.get('filename', '')
                st = fo.get('status', 'modified')
                pt = fo.get('patch') or ''
                if not fn or not pt:
                    continue
                old_h = '/dev/null' if st == 'added' else f'a/{fn}'
                new_h = '/dev/null' if st == 'removed' else f'b/{fn}'
                mode = 'new file mode 100644\n' if st == 'added' else ('deleted file mode 100644\n' if st == 'removed' else '')
                chunks.append(f'diff --git a/{fn} b/{fn}\n{mode}--- {old_h}\n+++ {new_h}\n{pt}\n')
            return ''.join(chunks)

        p = os.environ.get('FEATBENCH_V1_JSON', os.path.join(HERE, 'data', 'featbench_v1_0.json'))
        rows = json.load(open(p))
        tasks = []
        for r in rows:
            tasks.append({
                'bench': 'featbench',
                'id': r['instance_id'],
                'repo': r['repo'],
                'base_commit': r['base_commit'],
                'lang': 'python',
                'statement': r['problem_statement'],
                'patch': _gh_files_to_diff(r['patch']),
                'test_patch': _gh_files_to_diff(r.get('test_patch')),
                'mode': 'standard',
            })
        out['featbench'] = tasks[:3] if smoke else tasks

    if 'swebench_pro' in names:
        lmap = {'python': 'python', 'go': 'go', 'js': 'javascript', 'ts': 'typescript', 'rust': 'rust'}
        tasks = []
        sp_path = os.environ.get('SWEBENCH_PRO_JSONL_GZ', os.path.join(HERE, 'data', 'swebench_pro_test.jsonl.gz'))
        with gzip.open(sp_path, 'rt', encoding='utf-8') as f:
            for line in f:
                r = json.loads(line)
                lg = lmap.get(r.get('repo_language', ''))
                if not lg:
                    continue
                stmt = '\n\n'.join(x for x in (r.get('problem_statement'), r.get('requirements'), r.get('interface')) if x)
                tasks.append({
                    'bench': 'swebench_pro',
                    'id': r['instance_id'],
                    'repo': r['repo'],
                    'base_commit': r['base_commit'],
                    'lang': lg,
                    'statement': stmt,
                    'patch': r['patch'],
                    'test_patch': r.get('test_patch') or '',
                    'mode': 'standard',
                })
        out['swebench_pro'] = tasks[:3] if smoke else tasks

    return out


def bootstrap_pooled_ci(results: list[dict], n_boot: int = 2000, seed: int = 42):
    rng = random.Random(seed)
    n = len(results)
    if n == 0:
        return (None, None)
    vals = []
    for _ in range(n_boot):
        samp = [results[rng.randrange(n)] for _ in range(n)]
        denom = sum(x['n_new_pub'] for x in samp)
        if denom > 0:
            vals.append(sum(x['n_named'] for x in samp) / denom)
    if not vals:
        return (None, None)
    vals.sort()
    return (round(vals[int(0.025 * len(vals))] * 100, 1), round(vals[int(0.975 * len(vals))] * 100, 1))


def summarise(bench: str, results: list[dict]) -> dict:
    tot_tasks = len(results)
    tasks_with_new = [r for r in results if r['n_new_pub'] > 0]
    denom = sum(r['n_new_pub'] for r in results)
    numer = sum(r['n_named'] for r in results)
    pooled = round(100.0 * numer / denom, 1) if denom else None
    per_task_mean = (
        round(100.0 * sum(r['n_named'] / r['n_new_pub'] for r in tasks_with_new) / len(tasks_with_new), 1)
        if tasks_with_new else None
    )
    tasks_naming_any = sum(1 for r in tasks_with_new if r['n_named'] > 0)
    entry_only = sum(1 for r in results if r['existing_entry_only'])
    ci_lo, ci_hi = bootstrap_pooled_ci(results)
    return {
        'benchmark': bench,
        'tasks_evaluated': tot_tasks,
        'tasks_with_new_pub': len(tasks_with_new),
        'total_new_pub_symbols': denom,
        'total_named_symbols': numer,
        'pooled_interface_naming_pct': pooled,
        'pooled_95ci_pct': [ci_lo, ci_hi],
        'per_task_mean_naming_pct': per_task_mean,
        'tasks_naming_at_least_one_pct': round(100.0 * tasks_naming_any / len(tasks_with_new), 1) if tasks_with_new else None,
        'existing_entry_only_tasks': entry_only,
        'existing_entry_only_pct': round(100.0 * entry_only / tot_tasks, 1) if tot_tasks else None,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bench', nargs='+', default=['featurebench', 'feabench', 'deepswe'])
    ap.add_argument('--workers', type=int, default=8)
    ap.add_argument('--smoke', action='store_true')
    ap.add_argument('--out', default=os.path.join(HERE, 'interface_naming_results.json'))
    args = ap.parse_args()

    benches = load_benchmarks(args.bench, smoke=args.smoke)
    all_summaries = {}
    all_details = {}

    for bname, tasks in benches.items():
        t0 = time.time()
        # Pre-aggregate all needed paths per (repo, commit) across tasks in this benchmark
        commit_needed = collections.defaultdict(set)
        for t in tasks:
            for fd in parse_unified_diff(t['patch']) + parse_unified_diff(t.get('test_patch') or ''):
                if fd['old_path']:
                    commit_needed[(t['repo'], t['base_commit'])].add(fd['old_path'])
                if fd['new_path']:
                    commit_needed[(t['repo'], t['base_commit'])].add(fd['new_path'])
        for t in tasks:
            all_n = commit_needed[(t['repo'], t['base_commit'])]
            t['_fb_all_needed'] = all_n
            t['_commit_all_needed'] = all_n

        print(f'[{bname}] starting {len(tasks)} tasks ({len(commit_needed)} unique commits) with {args.workers} workers...', flush=True)
        res, errs = [], []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            fut_map = {ex.submit(evaluate_task, t): t for t in tasks}
            for idx, fut in enumerate(concurrent.futures.as_completed(fut_map), 1):
                t = fut_map[fut]
                try:
                    r = fut.result()
                    res.append(r)
                except Exception as e:
                    errs.append({'id': t['id'], 'repo': t['repo'], 'error': str(e)})
                    print(f'  ERROR {t["id"]}: {e}', flush=True)
                if idx % 20 == 0 or idx == len(tasks):
                    print(f'  [{bname}] {idx}/{len(tasks)} done ({time.time() - t0:.1f}s)', flush=True)

        res.sort(key=lambda x: x['id'])
        s = summarise(bname, res)
        s['errors'] = len(errs)
        all_summaries[bname] = s
        all_details[bname] = {'summary': s, 'errors': errs, 'tasks': res}
        print('SUMMARY:', json.dumps(s, indent=2), flush=True)
        if args.smoke:
            for r in res:
                print('  TASK:', json.dumps(r), flush=True)

    if not args.smoke:
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump({'summaries': all_summaries, 'details': all_details}, f, indent=2)
        print('Saved results to', args.out, flush=True)


if __name__ == '__main__':
    main()
