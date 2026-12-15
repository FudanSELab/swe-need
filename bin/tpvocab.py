"""Third-party vocabulary (11-12, fastapi16403p RCA): names DEFINED in the installed sources of the third-party packages that the reference's added
code or the tests import.  Such a name (OpenTelemetry `add_span_processor`, `StatusCode.ERROR`) is public API of a dependency, so the name gates do not
treat it as a name only the reference introduces.  The caller still counts every name the reference itself declares as reference-only.

Sources are read from the task's docker image (the environment the solver works in), offline:
  python      site-packages module files, package root = highest directory with __init__.py above the imported module (namespace roots excluded)
  js / ts     node_modules/<package> (resolved from the workdir), .d.ts / .ts / .js / .mjs / .cjs, nested node_modules excluded
  go          `go list -f {{.Dir}}` of each imported non-standard, non-module package
  rust        cargo registry or vendor sources of each crate the code `use`s that Cargo.toml lists
Standard libraries are not packages here (stdlib names are core vocabulary elsewhere).  The result is cached per image and import set under
<ROOT>/tmp/tpvocab/."""
import hashlib, io, json, os, re, subprocess, tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(os.environ.get('PG_TMP') or os.path.join(ROOT, 'tmp'), 'tpvocab')   # authorkit sets PG_TMP
SPEC_OK = re.compile(r'^[@\w][\w.@/+-]*$')          # specifiers passed to the container shell: no quotes, spaces or metacharacters
MAX_BYTES = 120 * 1024 * 1024

NODE_BUILTINS = set('assert async_hooks buffer child_process cluster console constants crypto dgram diagnostics_channel dns domain events fs http http2 '
                    'https inspector module net os path perf_hooks process punycode querystring readline repl stream string_decoder sys timers tls '
                    'trace_events tty url util v8 vm wasi worker_threads zlib test'.split())


# ------------------------------------------------------------------------------------------------ imports
def py_imports(text):
    out = set()
    for m in re.finditer(r'(?m)^\s*from\s+([A-Za-z_][\w.]*)\s+import\b', text): out.add(m.group(1))
    for m in re.finditer(r'(?m)^\s*import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*)', text):
        out |= {x.strip() for x in m.group(1).split(',')}
    for m in re.finditer(r'''import_module\(\s*['"]([A-Za-z_][\w.]*)['"]''', text): out.add(m.group(1))
    return out


def js_imports(text):
    out = set()
    for m in re.finditer(r'''(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*\(\s*|^\s*import\s+)['"]([^'"\s]+)['"]''', text, re.M):
        s = m.group(1)
        if s.startswith(('.', '/', 'node:')): continue
        parts = s.split('/')
        pkg = '/'.join(parts[:2]) if s.startswith('@') else parts[0]
        if pkg in NODE_BUILTINS: continue
        out.add(pkg)
    return out


def go_imports(text, module):
    out = set()
    blocks = re.findall(r'(?ms)^import\s*\((.*?)\)', text) + re.findall(r'(?m)^import\s+((?:\w+\s+)?"[^"]+")', text)
    for b in blocks:
        for p in re.findall(r'"([^"]+)"', b):
            first = p.split('/')[0]
            if '.' not in first: continue                      # standard library
            if module and (p == module or p.startswith(module + '/')): continue
            out.add(p)
    return out


def rs_imports(text, deps):
    out = set()
    for m in re.finditer(r'\b(?:use\s+|extern\s+crate\s+)(?:::)?([A-Za-z_]\w*)', text): out.add(m.group(1))
    for m in re.finditer(r'\b([A-Za-z_]\w*)::', text): out.add(m.group(1))
    return {c for c in out if c in deps}


# ------------------------------------------------------------------------------------------------ names in sources
PY_KW = {'self', 'cls'}


def names_py(src):
    import ast
    out = set()
    try: tree = ast.parse(src)
    except Exception:                                          # syntax of another Python version: fall back to declarations by pattern
        out |= set(re.findall(r'(?m)^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)', src))
        out |= set(re.findall(r'(?m)^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=(?!=)', src))
        return out
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
            if isinstance(n, ast.ClassDef):                    # class attributes and enum members
                for b in n.body:
                    for t in (b.targets if isinstance(b, ast.Assign) else [b.target] if isinstance(b, ast.AnnAssign) else []):
                        if isinstance(t, ast.Name): out.add(t.id)
        elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name) and n.value.id == 'self':
            out.add(n.attr)
    for b in tree.body:                                        # module-level names
        for t in (b.targets if isinstance(b, ast.Assign) else [b.target] if isinstance(b, ast.AnnAssign) else []):
            if isinstance(t, ast.Name): out.add(t.id)
    return out - PY_KW


def names_js(src):
    out = set()
    out |= set(re.findall(r'\b(?:function\*?|class|interface|type|enum|namespace|const|let|var)\s+([A-Za-z_$][\w$]*)', src))
    out |= set(re.findall(r'(?m)^\s*(?:(?:export|declare|public|private|protected|static|readonly|abstract|async|override|get|set)\s+)*([A-Za-z_$][\w$]*)\??\s*(?:<[^>\n]*>)?\s*[(:]', src))
    for blk in re.findall(r'\bexport\s*(?:type\s*)?\{([^}]*)\}', src):
        out |= set(re.findall(r'([A-Za-z_$][\w$]*)', blk)) - {'as', 'type', 'default'}
    out |= set(re.findall(r'\bexports\.([A-Za-z_$][\w$]*)\s*=', src))
    out |= set(re.findall(r'\bthis\.([A-Za-z_$][\w$]*)\s*=(?!=)', src))
    return out - {'if', 'for', 'while', 'switch', 'return', 'function', 'catch', 'constructor', 'default'}


def names_go(src):
    out = set(re.findall(r'(?m)^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)', src))
    out |= set(re.findall(r'(?m)^(?:type|const|var)\s+([A-Za-z_]\w*)', src))
    for blk in re.findall(r'(?ms)^(?:type|const|var)\s*\((.*?)^\)', src): out |= set(re.findall(r'(?m)^\s*([A-Za-z_]\w*)', blk))
    for blk in re.findall(r'(?ms)\b(?:struct|interface)\s*\{(.*?)^\}', src):
        out |= set(re.findall(r'(?m)^\s*([A-Za-z_]\w*)\s*[\w*\[(.]', blk))
    return out


def names_rs(src):
    out = set(re.findall(r'\b(?:fn|struct|enum|trait|type|const|static|mod|macro_rules!)\s+([A-Za-z_]\w*)', src))
    for blk in re.findall(r'(?s)\b(?:struct|enum)\s+\w+[^{;]*\{(.*?)\n\}', src):
        out |= set(re.findall(r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_]\w*)\s*[:({,]', blk))
    return out


def params_py(src):
    """keyword parameter names of the public functions and methods (`MeterProvider(metric_readers=...)`)"""
    import ast
    out = set()
    try: tree = ast.parse(src)
    except Exception: return out
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and (not n.name.startswith('_') or n.name == '__init__'):
            out |= {a.arg for a in n.args.args + n.args.kwonlyargs if not a.arg.startswith('_')} - PY_KW
    return out


PARSERS = (('.d.ts', names_js), ('.ts', names_js), ('.js', names_js), ('.mjs', names_js), ('.cjs', names_js), ('.py', names_py), ('.go', names_go), ('.rs', names_rs))


# ------------------------------------------------------------------------------------------------ container side
def _script(lang, specs, workdir):
    q = ' '.join(specs)
    if lang == 'py':
        return r'''cd %s 2>/dev/null; PY=$(command -v python || command -v python3); $PY - %s <<'PYEOF' > /tmp/tpdirs
import importlib.util, os, sys
seen = set()
stdlib = getattr(sys, 'stdlib_module_names', set())
for mod in sys.argv[1:]:
    if mod.split('.')[0] in stdlib: continue
    try: spec = importlib.util.find_spec(mod)
    except Exception: continue
    if spec is None or not spec.origin or spec.origin in ('built-in', 'frozen'): continue
    if 'site-packages' not in spec.origin and 'dist-packages' not in spec.origin: continue
    d = os.path.dirname(spec.origin)
    if not os.path.exists(os.path.join(d, '__init__.py')): print(spec.origin); continue      # single-module distribution
    while os.path.exists(os.path.join(os.path.dirname(d), '__init__.py')): d = os.path.dirname(d)
    if d not in seen: seen.add(d); print(d)
PYEOF
[ -s /tmp/tpdirs ] || exit 0
find $(cat /tmp/tpdirs) -name '*.py' -size -2M 2>/dev/null | tar -cf - -T - 2>/dev/null''' % (workdir, q)
    if lang in ('ts', 'js'):
        return r'''cd %s 2>/dev/null; for p in %s; do node -e 'const p=process.argv[1];try{const f=require.resolve(p+"/package.json",{paths:[process.cwd()]});console.log(require("path").dirname(f))}catch(e){let d=process.cwd();while(true){const c=require("path").join(d,"node_modules",p);if(require("fs").existsSync(c)){console.log(c);break}const u=require("path").dirname(d);if(u===d)break;d=u}}' "$p"; done > /tmp/tpdirs
[ -s /tmp/tpdirs ] || exit 0
for d in $(cat /tmp/tpdirs); do d=$(readlink -f "$d"); find "$d" -path "$d/node_modules" -prune -o \( -name '*.d.ts' -o -name '*.ts' -o -name '*.js' -o -name '*.mjs' -o -name '*.cjs' \) -type f -size -2M -print; done 2>/dev/null | tar -cf - -T - 2>/dev/null''' % (workdir, q)
    if lang == 'go':
        return r'''cd %s 2>/dev/null; export GOFLAGS=-mod=mod GOPROXY=off; go list -f '{{.Dir}}' %s 2>/dev/null > /tmp/tpdirs
[ -s /tmp/tpdirs ] || exit 0
find $(cat /tmp/tpdirs) -maxdepth 1 -name '*.go' ! -name '*_test.go' -size -2M 2>/dev/null | tar -cf - -T - 2>/dev/null''' % (workdir, q)
    if lang == 'rs':
        return r'''cd %s 2>/dev/null; CH=${CARGO_HOME:-$HOME/.cargo}; : > /tmp/tpdirs
for c in %s; do for d in $CH/registry/src/*/$c-[0-9]* $(echo $CH/registry/src/*/$(echo $c | tr _ -)-[0-9]*) /src/vendor/$c /src/vendor/$(echo $c | tr _ -); do [ -d "$d" ] && echo "$d" >> /tmp/tpdirs; done; done
[ -s /tmp/tpdirs ] || exit 0
find $(sort -u /tmp/tpdirs) -name '*.rs' -size -2M 2>/dev/null | tar -cf - -T - 2>/dev/null''' % (workdir, q)
    return None


def _extract(blob, roots=None):
    out, params = set(), set()
    with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
        for m in tf.getmembers():
            if not m.isfile(): continue
            if not re.search(r'(^|/)(site-packages|dist-packages|node_modules|registry/src|pkg/mod|vendor)/', m.name): continue   # never the repository itself
            if roots is not None:
                parts = m.name.split('/')
                cut = next((i for i, x in enumerate(parts) if x in ('site-packages', 'dist-packages', 'node_modules', 'src', 'mod', 'vendor')), None)
                roots.add('/'.join(parts[:cut + 3]) if cut is not None else '/'.join(parts[:4]))
            fn = next((f for ext, f in PARSERS if m.name.endswith(ext)), None)
            if fn is None: continue
            try: src = tf.extractfile(m).read().decode('utf-8', 'replace')
            except Exception: continue
            out |= fn(src)
            if m.name.endswith('.py'): params |= params_py(src)
    return out, params


def vocab(image, lang, workdir, specs, timeout=300):
    """-> (set of names, set of keyword parameter names, info dict).  Empty sets when nothing is imported or the image cannot be read (the gates then
    stay as strict as before)."""
    specs = sorted(s for s in specs if SPEC_OK.match(s))
    info = {'packages': specs, 'image': image}
    if not specs or not image: return set(), set(), info
    img_id = None
    try:
        import sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'env')); import env as _E
        img_id = _E.image_id(image)
    except Exception:
        _E = None
    cdir = os.path.join(CACHE, re.sub(r'[^\w.-]', '_', image))
    key = hashlib.sha1(json.dumps([image, img_id, lang, workdir, specs]).encode()).hexdigest()[:16] if img_id else None
    legacy_key = hashlib.sha1(json.dumps([image, lang, workdir, specs]).encode()).hexdigest()[:16]
    for k in ([key, legacy_key] if key else [legacy_key]):
        cf_try = os.path.join(cdir, k + '.json')
        if os.path.exists(cf_try):
            d = json.load(open(cf_try))
            cached_id = (d.get('info') or {}).get('image_id')
            if not cached_id or not img_id or cached_id == img_id:
                info.update(d['info']); return set(d['names']), set(d.get('params', [])), info
    cf = os.path.join(cdir, (key or legacy_key) + '.json')
    if img_id: info['image_id'] = img_id
    sc = _script(lang, specs, workdir or '/src')
    if not sc: return set(), set(), info
    try:   # 12-02: load the image from the image store on demand
        import sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'env')); import env as _E; _E.ensure_image(image)
    except Exception:
        pass
    try:
        r = subprocess.run(['docker', 'run', '--rm', '-i', '--network', 'none', '--label', 'polyglot=1', '--entrypoint', 'sh', image, '-c', sc],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        info['error'] = 'timeout'; return set(), set(), info
    blob = r.stdout[:MAX_BYTES]
    roots = set()
    try: names, params = _extract(blob, roots) if blob else (set(), set())
    except Exception as e:
        info['error'] = 'tar: %s' % str(e)[:120]; return set(), set(), info
    info['bytes'] = len(r.stdout); info['n_names'] = len(names); info['n_params'] = len(params); info['roots'] = sorted(roots)[:60]
    try:
        os.makedirs(os.path.dirname(cf), exist_ok=True)
        tmp = cf + '.tmp%d' % os.getpid()
        json.dump({'info': info, 'names': sorted(names), 'params': sorted(params)}, open(tmp, 'w')); os.replace(tmp, cf)
    except OSError as e:
        info['cache_error'] = str(e)[:120]
    return names, params, info


def specs_of(g):
    """import specifiers of the third-party packages the reference's added code and the tests import"""
    lang, text = g.lang, g.add + '\n' + g.tall
    if lang == 'py':
        tops = {p.split('/')[0] for p in g.base_paths if p} | {p.split('/')[0][:-3] for p in g.base_paths if p.endswith('.py')}
        src_tops = {p.split('/')[1] for p in g.base_paths if p.startswith('src/') and p.count('/') >= 2}
        return {m for m in py_imports(text) if m.split('.')[0] not in tops and m.split('.')[0] not in src_tops}
    if lang in ('ts', 'js'):
        own = set()
        for p in g.base_paths:
            if p.endswith('package.json'):
                try: own.add(json.loads(g.task.base_read(p) or '{}').get('name', ''))
                except Exception: pass
        return {s for s in js_imports(text) if s not in own}
    if lang == 'go':
        gm = g.task.base_read('go.mod') or ''
        m = re.search(r'(?m)^module\s+(\S+)', gm)
        return go_imports(text, m.group(1) if m else '')
    if lang == 'rs':
        deps, own = set(), set()
        for p in g.base_paths:
            if p.endswith('Cargo.toml'):
                t = g.task.base_read(p) or ''
                for m in re.finditer(r'(?ms)^\[package\]\s*(.*?)(?=^\[|\Z)', t):
                    n = re.search(r'(?m)^name\s*=\s*"([^"]+)"', m.group(1))
                    if n: own.add(n.group(1).replace('-', '_'))
                for sec in re.findall(r'(?ms)^\[(?:[\w.-]*\.)?(?:dev-|build-)?dependencies\]\s*(.*?)(?=^\[|\Z)', t):
                    for k, rest in re.findall(r'(?m)^([A-Za-z_][\w-]*)\s*=(.*)$', sec):
                        if 'path' in rest or 'workspace' in rest and k.replace('-', '_') in own: own.add(k.replace('-', '_'))
                        deps.add(k.replace('-', '_'))
        return rs_imports(text, deps - own)          # the repository's own workspace crates are not third-party
    return set()
