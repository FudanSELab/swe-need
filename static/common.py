"""Shared helpers of the polyglot static stage: path classification (production vs test/docs/generated/vendored)."""
import os, re

CODE_EXT = {
    'typescript': ('.ts', '.tsx', '.mts', '.cts'),
    'javascript': ('.js', '.jsx', '.mjs', '.cjs'),
    'python': ('.py',),
    'go': ('.go',),
    'rust': ('.rs',),
}
LANGS = {'ts': 'typescript', 'typescript': 'typescript', 'js': 'javascript', 'javascript': 'javascript',
         'py': 'python', 'python': 'python', 'go': 'go', 'rust': 'rust', 'rs': 'rust'}
ALL_CODE = tuple(e for v in CODE_EXT.values() for e in v)

_DOC_EXT = ('.md', '.mdx', '.rst', '.txt', '.adoc', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico', '.webp', '.pdf',
            '.snap', '.lock', '.sum', '.map', '.min.js', '.woff', '.woff2', '.ttf')
_LOCKS = {'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'cargo.lock', 'go.sum', 'poetry.lock', 'uv.lock',
          'license', 'licence', 'notice', 'changelog', 'changes', 'authors', 'codeowners', '.gitignore',
          '.prettierignore', '.npmignore', '.gitattributes', '.editorconfig'}
_DIRS_EXCL = {'test', 'tests', '__tests__', '__test__', 'testing', 'spec', 'specs', 'e2e', 'fixtures', 'testdata',
              'docs', 'doc', 'website', 'examples', 'example', 'benchmark', 'benchmarks', 'bench', 'benches',
              '.github', '.changeset', '.changesets', '.vscode', '.idea', '.husky', '.grit', '.agents', '.claude',
              'node_modules', 'vendor', 'third_party', 'dist', 'build', 'target', 'generated', '__generated__',
              '__snapshots__', 'playground', 'brand', 'patches', 'scripts_test'}


def is_test(path):
    p = path.lower(); parts = p.split('/'); base = parts[-1]
    if any(d in ('test', 'tests', '__tests__', '__test__', 'testing', 'spec', 'specs', 'e2e', 'fixtures', 'testdata', 'benches', '__snapshots__') for d in parts[:-1]):
        return True
    if re.search(r'(\.test\.|\.spec\.|\.bench\.|_test\.go$|_tests?\.rs$|_test\.py$|\.test$)', base) or base.startswith('test_') or base in ('conftest.py', 'tests.rs'):
        return True
    if re.search(r'\.(test|spec)-d\.ts$', base) or base.endswith('.snap'):
        return True
    return False


def excluded(path):
    """True when the path is no production file (docs, tests, generated, vendored, lockfiles, CI, changesets)."""
    p = path.lower(); parts = p.split('/'); base = parts[-1]
    if is_test(path): return True
    if any(d in _DIRS_EXCL for d in parts[:-1]): return True
    if base in _LOCKS or base.endswith(_DOC_EXT): return True
    if re.search(r'(\.pb\.go$|_generated\.|\.generated\.|\.gen\.go$|_string\.go$|\.d\.ts$|_pb2\.py$)', base): return True
    if base.startswith('changelog'): return True
    return False


def lang_of_path(path, default=None):
    e = os.path.splitext(path)[1].lower()
    for lg, exts in CODE_EXT.items():
        if e in exts: return lg
    return None


# 12-01 (task2579w, oxvg233w): non-code files the production build reads stay out of the units but ride along with the code that needs
# them (bin/pgcommon.py Task.support): lock files whose checksums the compiler checks, and data files the production code embeds
SUPPORT_LOCKS = {'go.sum', 'go.work.sum', 'cargo.lock'}
_REF_RS = re.compile(r'include_(?:str|bytes)!\s*\(\s*"((?:[^"\\]|\\.)+)"\s*\)')
_REF_GO = re.compile(r'^[ \t]*//go:embed[ \t]+(.+)$', re.M)
_REF_JS = re.compile(r'''(?:\bfrom|\bimport\s*\(|\brequire\s*\(|^[ \t]*import)\s*(['"])(\.\.?/[^'"\n]+)\1''', re.M)


def is_support_lock(path):
    return path.lower().split('/')[-1] in SUPPORT_LOCKS


def ref_targets(path, text):
    """[(pattern, 1-based line)]: repo-relative paths (Go: glob patterns or directories) that the source file `path` reads at build
    time -- Rust include_str!/include_bytes!, Go //go:embed, TS/JS imports of relative files (json, md, `?raw`)"""
    lg = lang_of_path(path); d = os.path.dirname(path); out = []
    def add(rel, pos):
        p = os.path.normpath(os.path.join(d, rel)).replace('\\', '/')
        if not p.startswith('..'): out.append((p, text.count('\n', 0, pos) + 1))
    if lg == 'rust':
        for m in _REF_RS.finditer(text): add(m.group(1), m.start(1))
    elif lg == 'go':
        for m in _REF_GO.finditer(text):
            for q in re.findall(r'"[^"]*"|`[^`]*`|\S+', m.group(1)):
                add(re.sub(r'^all:', '', q.strip('"`')), m.start(1))
    elif lg in ('typescript', 'javascript'):
        for m in _REF_JS.finditer(text):      # a file with a non-code extension (a module import names code, which units cover)
            t = m.group(2).split('?')[0]
            if os.path.splitext(t)[1] and not t.endswith(ALL_CODE): add(t, m.start(2))
    return out


def ref_match(pattern, path):
    """a //go:embed pattern names a file, a glob or a whole directory (the other references name files with an extension)"""
    import fnmatch
    return path == pattern or path.startswith(pattern.rstrip('/') + '/') or (any(c in pattern for c in '*?[') and fnmatch.fnmatchcase(path, pattern))
