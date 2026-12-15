"""Semantic layer: per-language SCIP indexers (run on the server).  Returns {repo-relative path: doc} + meta."""
import os, subprocess, time, shutil, json
from scipread import read_index

P = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENV = dict(os.environ)
_extra_path = [d for d in (f'{P}/tools/go/bin', f'{P}/tools/rust/inst/bin', f'{P}/tools/bin', f'{P}/tools/node/node_modules/.bin') if os.path.isdir(d)]
if _extra_path:
    ENV['PATH'] = ':'.join(_extra_path + [ENV.get('PATH', '')])
SCR = os.environ.get('POLY_SCRATCH')   # per-repo scratch (full-pool run): module/build caches live here and are deleted with the repo
if SCR:
    ENV.update(GOPATH=SCR + '/gopath', GOCACHE=SCR + '/gocache', CARGO_HOME=SCR + '/cargohome')
else:
    if os.path.isdir(f'{P}/gopath'): ENV['GOPATH'] = f'{P}/gopath'
    ENV.setdefault('GOCACHE', os.path.expanduser('~/.cache/go-build'))
    if os.path.isdir(f'{P}/cargohome'): ENV['CARGO_HOME'] = f'{P}/cargohome'
if os.path.isdir(f'{P}/rustup'): ENV['RUSTUP_HOME'] = f'{P}/rustup'
if os.path.isdir(f'{P}/tools/rust/inst/lib/rustlib/src/rust/library'):
    ENV['RUST_SRC_PATH'] = f'{P}/tools/rust/inst/lib/rustlib/src/rust/library'
ENV.setdefault('GOFLAGS', '-mod=mod')
ENV.setdefault('CARGO_TARGET_DIR', f'{P}/static/cargo_target')
ENV.setdefault('NODE_OPTIONS', '--max-old-space-size=8192')
for k in ('NO_PROXY', 'no_proxy'): ENV[k] = '127.0.0.1,localhost'


def run(cmd, cwd, timeout, log):
    t = time.time()
    try:
        r = subprocess.run(cmd, cwd=cwd, env=ENV, capture_output=True, text=True, timeout=timeout)
        rc, tail = r.returncode, (r.stdout[-800:] + r.stderr[-1500:])
    except subprocess.TimeoutExpired:
        rc, tail = 124, 'timeout'
    log('%s rc=%s %.0fs' % (' '.join(cmd[:3]), rc, time.time() - t))
    return rc, tail, time.time() - t


def nearest(wt, path, names):
    d = os.path.dirname(path)
    while True:
        for n in names:
            if os.path.exists(os.path.join(wt, d, n)): return d
        if not d: return None
        d = os.path.dirname(d)


def index_repo(lang, wt, code_paths, tmp, log):
    """code_paths: changed production code files (repo-relative).  -> (docs, meta)"""
    meta = {'runs': []}
    docs = {}
    ENV['CARGO_TARGET_DIR'] = os.path.join(tmp, 'target')
    def collect(out, prefix):
        try: d = read_index(out)
        except Exception as e:
            meta['runs'].append({'error': 'read ' + str(e)}); return
        for rel, doc in d.items():
            docs[os.path.normpath(os.path.join(prefix, rel))] = doc
    if lang in ('typescript', 'javascript'):
        roots = {}
        for p in code_paths:
            r = nearest(wt, p, ['tsconfig.json'])
            roots.setdefault(r, []).append(p)
        for k, (r, ps) in enumerate(sorted(roots.items(), key=lambda x: -len(x[1]))[:5]):
            out = os.path.join(tmp, 'ts%d.scip' % k)
            cmd = ['scip-typescript', 'index', '--output', out]
            cwd = os.path.join(wt, r) if r else wt
            if r is None:
                # no tsconfig anywhere above: infer one at the nearest package.json dir
                pj = nearest(wt, ps[0], ['package.json']) or ''
                cwd = os.path.join(wt, pj); cmd.append('--infer-tsconfig')
                r = pj
            # 11-25: a JavaScript file under a tsconfig without allowJs (mathjs: the root tsconfig covers only types/ and the TS type tests) is
            # not in that project, so the index held 2 documents and every caller chain was empty.  Index such files under a generated
            # tsconfig with allowJs over the top-level directories of the changed files (the worktree is temporary).
            saved = False      # False: tsconfig untouched; None: generated where none existed; bytes: the original to restore
            if any(x.endswith(('.js', '.cjs', '.mjs', '.jsx')) for x in ps):
                tc = os.path.join(wt, r or '', 'tsconfig.json')
                try: has_js = '"allowjs": true' in open(tc, errors='replace').read().lower().replace("'", '"').replace('":true', '": true')
                except OSError: has_js = False
                ts_here = os.path.isfile(tc) and any(x.endswith(('.ts', '.tsx', '.mts', '.cts')) for x in ps)   # a TS project keeps its own tsconfig
                if not has_js and not ts_here:     # (handlebars: --infer-tsconfig indexed 3 of 13 files as well)
                    tops = sorted({os.path.relpath(x, r or '.').split(os.sep)[0] for x in ps})
                    inc = [t + '/**/*' if os.path.isdir(os.path.join(wt, r or '', t)) else t for t in tops]
                    saved = open(tc, 'rb').read() if os.path.isfile(tc) else None
                    with open(tc, 'w') as f:
                        json.dump({'compilerOptions': {'allowJs': True, 'checkJs': False, 'noEmit': True, 'skipLibCheck': True}, 'include': inc}, f)
                    if '--infer-tsconfig' in cmd: cmd.remove('--infer-tsconfig')
                    meta.setdefault('js_tsconfig', []).append({'root': r, 'include': inc})
            rc, tail, sec = run(cmd, cwd, 900, log)
            if saved is None: os.remove(os.path.join(wt, r or '', 'tsconfig.json'))
            elif saved is not False:
                with open(os.path.join(wt, r or '', 'tsconfig.json'), 'wb') as f: f.write(saved)
            meta['runs'].append({'root': r, 'rc': rc, 'sec': round(sec), 'files': len(ps), 'tail': tail[-300:] if rc else ''})
            if os.path.exists(out): collect(out, r)
    elif lang == 'python':
        out = os.path.join(tmp, 'py.scip')
        rc, tail, sec = run(['scip-python', 'index', '--project-name', 'proj', '--output', out], wt, 900, log)
        meta['runs'].append({'root': '', 'rc': rc, 'sec': round(sec), 'tail': tail[-300:] if rc else ''})
        if os.path.exists(out): collect(out, '')
    elif lang == 'go':
        roots = {}
        for p in code_paths: roots.setdefault(nearest(wt, p, ['go.mod']) or '', []).append(p)
        for k, (r, ps) in enumerate(sorted(roots.items(), key=lambda x: -len(x[1]))[:3]):
            out = os.path.join(tmp, 'go%d.scip' % k)
            rc, tail, sec = run(['scip-go', '--output', out], os.path.join(wt, r), 900, log)
            meta['runs'].append({'root': r, 'rc': rc, 'sec': round(sec), 'tail': tail[-300:] if rc else ''})
            if os.path.exists(out): collect(out, r)
    elif lang == 'rust':
        roots = {}
        for p in code_paths: roots.setdefault(nearest(wt, p, ['Cargo.toml']) or '', []).append(p)
        top = '' if os.path.exists(os.path.join(wt, 'Cargo.toml')) else None
        rr = [top] if top is not None else list(roots)[:2]
        for k, r in enumerate(rr):
            out = os.path.join(tmp, 'rs%d.scip' % k)
            rc, tail, sec = run(['rust-analyzer', 'scip', '.', '--output', out], os.path.join(wt, r), 1500, log)
            meta['runs'].append({'root': r, 'rc': rc, 'sec': round(sec), 'tail': tail[-300:] if rc else ''})
            if os.path.exists(out): collect(out, r)
    meta['docs'] = len(docs)
    return docs, meta
