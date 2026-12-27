"""Auto profile inference: repo@commit (bare git cache) -> profile dict, same schema as profiles.PROFILES plus
  base_key   optional base-image key (e.g. py311, see profiles.BASES)
  apt        extra apt packages installed at image build
  full_sel / scoped_sel   $PG_SEL used by `test` without --select / with --scoped (slow suites: PR-touched dirs only)
  test_extra extra test args (offline restrictions: markers, -skip regex ...), inserted before $PG_SEL
  decisions  list of strings: why each choice was made (also stored as an image label + profiles_auto/<slug>-<sha7>.json)
CLI: autoprofile.py <repo> <commit> [--merge M] [--lang L]  -> prints profile JSON.  python>=3.8, stdlib only."""
import fnmatch, json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import minitoml

PY_AVAILABLE = ["3.12", "3.11", "3.13"]          # base images that exist on the server (docker pull is unreliable)
DOC_EXTRAS = re.compile(r"^(docs?|documentation|lint(ing)?|typing|types?|mypy|bench(marks?)?|build|release|publish|format(ting)?|style|pre-?commit|examples?)$", re.I)
OFFLINE_MARKERS = ("network", "internet", "online", "external", "remote", "requires_network", "requires_internet", "needs_network", "web", "slow_network")
TEST_DIR_RE = re.compile(r"(^|/)(tests?|__tests__|spec|testdata|fixtures)(/|$)|(^|/)test_[^/]*$|_test\.(go|py|rs)$|\.(test|spec)\.[cm]?[jt]sx?$|(^|/)conftest\.py$")
APT_BY_CRATE = {"openssl-sys": "libssl-dev", "libz-sys": "zlib1g-dev", "alsa-sys": "libasound2-dev", "libudev-sys": "libudev-dev",
                "x11": "libx11-dev", "xcb": "libxcb1-dev", "glib-sys": "libglib2.0-dev", "gobject-sys": "libglib2.0-dev", "gtk-sys": "libgtk-3-dev",
                "cairo-sys-rs": "libcairo2-dev", "pango-sys": "libpango1.0-dev", "freetype-sys": "libfreetype6-dev", "servo-fontconfig-sys": "libfontconfig1-dev",
                "yeslogic-fontconfig-sys": "libfontconfig1-dev", "expat-sys": "libexpat1-dev", "clang-sys": "libclang-dev", "bindgen": "libclang-dev",
                "curl-sys": "libcurl4-openssl-dev", "prost-build": "protobuf-compiler", "tonic-build": "protobuf-compiler", "protobuf-src": "cmake",
                "cmake": "cmake", "wayland-sys": "libwayland-dev", "libsqlite3-sys": "", "libdbus-sys": "libdbus-1-dev", "pq-sys": "libpq-dev",
                "mysqlclient-sys": "default-libmysqlclient-dev", "lzma-sys": "", "bzip2-sys": "", "zstd-sys": "", "libgit2-sys": "", "ring": "",
                "libfuzzer-sys": "g++", "cxx-build": "g++", "cpp_build": "g++"}   # crates whose build script runs c++
NATIVE_NODE = ("esbuild", "sharp", "sqlite3", "better-sqlite3", "bcrypt", "canvas", "node-sass", "puppeteer", "playwright", "cypress", "@swc/core", "node-gyp", "re2", "fsevents")


class Git:
    def __init__(self, gd, commit):
        self.gd, self.commit = gd, commit
        self._ls = None

    def run(self, *a):
        r = subprocess.run(["git", "--git-dir", self.gd] + list(a), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, errors="replace")
        return r.stdout if r.returncode == 0 else ""

    def ls(self):
        if self._ls is None:
            self._ls = [l for l in self.run("ls-tree", "-r", "--name-only", self.commit).splitlines() if l]
        return self._ls

    def has(self, p):
        return p in set(self.ls())

    def show(self, p):
        return self.run("show", "%s:%s" % (self.commit, p))

    def toml(self, p):
        return minitoml.loads(self.show(p)) if self.has(p) else {}

    def json(self, p):
        try:
            return json.loads(self.show(p))
        except ValueError:
            return {}

    def changed(self, merge):
        return [l for l in self.run("diff", "--name-only", self.commit, merge).splitlines() if l] if merge else []

    def grep(self, pattern, *paths):
        return self.run("grep", "-hoE", pattern, self.commit, "--", *paths)


def ver_ok(spec, ver):
    """python-version spec (PEP 440 / poetry) vs (major, minor)."""
    if not spec:
        return True
    for alt in spec.split("||"):
        ok = True
        for cl in alt.split(","):
            cl = cl.strip()
            m = re.match(r"^(>=|<=|==|!=|~=|>|<|\^|~)?\s*(\d+)(?:\.(\d+|\*))?(?:\.(\d+|\*))?", cl)
            if not m:
                continue
            op, a, b = m.group(1) or "==", int(m.group(2)), m.group(3)
            lo = (a, int(b) if b and b != "*" else 0)
            if op == ">=" or op == ">":
                ok &= ver >= lo
            elif op == "<=":
                ok &= ver <= (a, int(b)) if b and b != "*" else ver[0] <= a
            elif op == "<":
                ok &= ver < lo
            elif op == "==":
                ok &= (ver[0] == a) if (not b or b == "*") else ver == lo
            elif op == "!=":
                ok &= ver != lo
            elif op in ("^", "~=") and not (op == "~=" and m.group(4)):
                ok &= lo <= ver < (a + 1, 0)
            elif op == "~=" or op == "~":
                ok &= lo <= ver < (a, lo[1] + 1)
        if ok:
            return True
    return False


def q(s):
    return "'" + s.replace("'", "'\\''") + "'"


# ============================================================== Python
def poetry_spec(name, c):
    if isinstance(c, list):
        c = c[0]
    extras, marker = "", ""
    if isinstance(c, dict):
        if "path" in c or "git" in c or "url" in c:
            return None
        extras = "[%s]" % ",".join(c["extras"]) if c.get("extras") else ""
        marker = "; " + c["markers"] if c.get("markers") else ""
        c = c.get("version", "*")
    c = str(c).strip()
    if c in ("*", ""):
        v = ""
    elif c.startswith("^"):
        m = re.match(r"\^(\d+)(?:\.(\d+))?(?:\.(\d+))?", c)
        a, b, cc = int(m.group(1)), m.group(2), m.group(3)
        if a > 0:
            up = "%d" % (a + 1)
        elif b is not None and int(b) > 0:
            up = "0.%d" % (int(b) + 1)
        else:
            up = "0.0.%d" % (int(cc or 0) + 1)
        v = ">=%s,<%s" % (c[1:], up)
    elif c.startswith("~") and not c.startswith("~="):
        m = re.match(r"~(\d+)(?:\.(\d+))?", c)
        v = ">=%s,<%s" % (c[1:], "%d.%d" % (int(m.group(1)), int(m.group(2))+1) if m.group(2) else "%d" % (int(m.group(1)) + 1))
    elif c[0].isdigit():
        v = "==" + c
    else:
        v = c
    return "%s%s%s%s" % (name, extras, v, marker)


def expand_group(groups, name, seen=None):
    seen = seen or set()
    if name in seen:
        return []
    seen.add(name)
    out = []
    for it in groups.get(name, []):
        if isinstance(it, str):
            out.append(it)
        elif isinstance(it, dict) and "include-group" in it:
            out += expand_group(groups, it["include-group"], seen)
    return out


def cfg_section(text, sect):
    m = re.search(r"^\[%s\]\s*\n(.*?)(?=^\[|\Z)" % re.escape(sect), text, re.S | re.M)
    return m.group(1) if m else ""


def lock_constraints(g):
    """pinned versions from poetry.lock / uv.lock / pdm.lock / Pipfile.lock -> ('name==ver' lines, source file)."""
    out = []
    for lf in ("poetry.lock", "uv.lock", "pdm.lock"):
        if not g.has(lf):
            continue
        for p in (g.toml(lf).get("package") or []):
            src = p.get("source")
            if isinstance(src, dict) and (set(src) & {"editable", "virtual", "directory", "git", "path", "url"} or src.get("type") in ("git", "directory", "file", "url")):
                continue
            if p.get("name") and p.get("version"):
                out.append("%s==%s" % (p["name"], p["version"]))
        if out:   # a lock may pin several versions of one package (per python marker): keep the highest
            best = {}
            for line in out:
                n, v = line.split("==", 1)
                k = re.sub(r"[-_.]+", "-", n).lower()
                key = tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.+-]", v))
                if k not in best or key > best[k][0]:
                    best[k] = (key, line)
            return [b[1] for b in best.values()], lf
    if g.has("Pipfile.lock"):
        d = g.json("Pipfile.lock")
        for sect in ("default", "develop"):
            for n, v in (d.get(sect) or {}).items():
                if isinstance(v, dict) and str(v.get("version", "")).startswith("=="):
                    out.append("%s%s" % (n, v["version"]))
        if out:
            return out, "Pipfile.lock"
    return [], None


def infer_py(g, repo, merge, lang_hint=None):
    D = []
    files = g.ls()
    pp = g.toml("pyproject.toml")
    proj = pp.get("project", {}) or {}
    poetry = (pp.get("tool", {}) or {}).get("poetry", {}) or {}
    setupcfg = g.show("setup.cfg") if g.has("setup.cfg") else ""
    setuppy = g.show("setup.py") if g.has("setup.py") else ""
    # --- python version
    spec = proj.get("requires-python") or ""
    if not spec and poetry:
        pv = (poetry.get("dependencies") or {}).get("python")
        spec = pv if isinstance(pv, str) else ""
    if not spec:
        m = re.search(r"python_requires\s*=\s*([^\n]+)", setupcfg)
        spec = m.group(1).strip() if m else ""
    if not spec:
        m = re.search(r"python_requires\s*=\s*['\"]([^'\"]+)['\"]", setuppy)
        spec = m.group(1) if m else ""
    chosen = None
    forced = os.environ.get("PG_PY", "").strip()   # optional Python version override (e.g. 3.11)
    if forced in PY_AVAILABLE and ver_ok(spec, tuple(int(x) for x in forced.split("."))):
        chosen = forced; D.append("PG_PY=%s forces the python version (requires-python %r allows it)" % (forced, spec))
    elif forced:
        D.append("PG_PY=%s ignored (not in %s or requires-python %r rejects it)" % (forced, PY_AVAILABLE, spec))
    for v in ([] if chosen else PY_AVAILABLE):
        if ver_ok(spec, tuple(int(x) for x in v.split("."))):
            chosen = v; break
    if not chosen:
        chosen = "3.12"; D.append("requires-python %r matches no available base (%s); using 3.12" % (spec, PY_AVAILABLE))
    else:
        D.append("python %s (requires-python %r; available bases %s)" % (chosen, spec, PY_AVAILABLE))
    base_key = None if chosen == "3.12" else "py" + chosen.replace(".", "")
    backend = (pp.get("build-system", {}) or {}).get("build-backend", "")
    # --- extras
    extras = set((proj.get("optional-dependencies") or {}).keys()) | set((poetry.get("extras") or {}).keys())
    ex = cfg_section(setupcfg, "options.extras_require")
    extras |= set(re.findall(r"^(\w[\w.-]*)\s*=", ex, re.M))
    opted_out = set(os.environ.get("PG_PY_EXCLUDE_EXTRAS", "").split(",")) & extras
    pick = sorted(e for e in extras - opted_out if not DOC_EXTRAS.match(e))
    if opted_out:
        D.append("extras excluded by PG_PY_EXCLUDE_EXTRAS: %s" % sorted(opted_out))
    if pick:
        D.append("extras installed: %s (skipped doc/lint-like: %s)" % (pick, sorted(extras - opted_out - set(pick))))
    # --- dependency groups (PEP 735 / poetry) -> explicit specs (pip in base image < 25.1 lacks --group)
    specs = []
    groups = pp.get("dependency-groups") or {}
    for gname in ("test", "tests", "testing", "dev", "develop"):
        if gname in groups:
            specs += expand_group(groups, gname)
            D.append("dependency-group %s expanded to explicit specs" % gname)
    pg = (poetry.get("group") or {})
    for gname in ("test", "tests", "dev", "testing"):
        deps = ((pg.get(gname) or {}).get("dependencies")) or {}
        for n, c in deps.items():
            s = poetry_spec(n, c)
            if s and n.lower() != "python":
                specs.append(s)
        if deps:
            D.append("poetry group %s converted to pip specs" % gname)
    for n, c in (poetry.get("dev-dependencies") or {}).items():
        s = poetry_spec(n, c)
        if s:
            specs.append(s)
    tool = pp.get("tool", {}) or {}
    pdm_dev = ((tool.get("pdm") or {}).get("dev-dependencies")) or {}   # pdm: {group: [specs]}
    for gname in ("test", "tests", "testing", "dev"):
        if isinstance(pdm_dev.get(gname), list):
            specs += [x for x in pdm_dev[gname] if isinstance(x, str) and not x.startswith("-e")]
            D.append("pdm dev-dependencies group %s converted to pip specs" % gname)
    uv_dev = (tool.get("uv") or {}).get("dev-dependencies")             # uv (pre PEP 735): [specs]
    if isinstance(uv_dev, list):
        specs += [x for x in uv_dev if isinstance(x, str)]
        D.append("tool.uv dev-dependencies converted to pip specs")
    LINT = re.compile(r"^(black|flake8\S*|mypy\S*|ty|ruff|isort|pylint|pyright|types-\S+|\S+-stubs|data-science-types|pre-commit|codespell|bandit|cogapp|sphinx\S*|furo|myst\S*|mkdocs\S*|griffe\S*|mkdocstrings\S*)$", re.I)
    specs = [x for x in dict.fromkeys(specs) if not LINT.match(re.split(r"[\[<>=!~; ]", x, 1)[0])]
    # --- requirements files
    reqs = []
    for f in files:
        b = os.path.basename(f)
        if re.match(r"^(.*requirements.*\.(txt|in)|requirements/.*\.txt)$", f) and f.count("/") <= 1 and b.endswith(".txt"):
            if re.search(r"(doc|lint|style|format|release|build|publish|mypy|type|ci|bench)", f, re.I) and not re.search(r"test", f, re.I):
                continue
            reqs.append(f)
    reqs = sorted(reqs)
    VARIANT = re.compile(r"(pypy|old|none|min|legacy|py2|py3[0-9]\b)", re.I)
    dev = [r for r in reqs if re.search(r"(^|/|[-_])dev([-_.]|requirements)", r + ".")]
    # celery/kombu's requirements/dev.txt holds three git zipballs; used alone it dropped test.txt
    # (hypothesis) and every extra. A dev file stands alone only when it is a full environment: >= 10 requirement lines or a -r include
    def _full_env(r):
        ls = [l.strip() for l in (g.show(r) or "").splitlines() if l.strip() and not l.strip().startswith("#")]
        return len(ls) >= 10 or any(l.startswith(("-r", "--requirement")) for l in ls)
    dev = [r for r in dev if _full_env(r)]
    if dev:   # a (pip-compile) dev file is the full development environment -> install only it
        D.append("dev requirements file %s used alone; ignoring other requirements files %s" % (dev[:1], [r for r in reqs if r not in dev[:1]]))
        reqs = dev[:1]
    else:
        keep = [r for r in reqs if not VARIANT.search(os.path.basename(r))]
        if len(keep) != len(reqs):
            D.append("dropped variant requirements files (old/pypy/min/none): %s" % [r for r in reqs if r not in keep])
        reqs = keep
    if reqs:
        D.append("requirements files: %s" % reqs)
    installable = bool(pp.get("project") or poetry or g.has("setup.py") or g.has("setup.cfg"))
    inst = ["cd /src"]
    if reqs:
        inst.append("pip install --no-cache-dir " + " ".join("-r " + q(r) for r in reqs))
    if installable:
        sets = []
        if pick:
            sets.append(".[%s]" % ",".join(pick))
        tests = [e for e in pick if e in ("test", "tests", "testing", "dev", "develop")]
        if tests and tests != pick:
            sets.append(".[%s]" % ",".join(tests))
        sets.append(".")
        inst.append("(" + " || ".join("pip install --no-cache-dir -e %s" % q(s) for s in sets) + ")")
    if specs:
        inst.append("pip install --no-cache-dir " + " ".join(q(s) for s in specs))
    # optional extras kept as requirements/extras/*.txt (read by setup.py) are invisible to the extras scan above;
    # install each best-effort, and the requirement files the PR adds or changes as they stand at the merge commit (gcpubsub.txt)
    xf = sorted(f for f in files if re.match(r"^requirements/extras/[^/]+\.txt$", f))
    if xf:
        inst.append("for f in %s; do pip install --no-cache-dir -r \"$f\" || echo \"pg: optional extras $f not installed\"; done" % " ".join(q(f) for f in xf))
        D.append("optional extras files installed best-effort: %s" % [os.path.basename(f) for f in xf])
    mspecs = []
    for p in g.changed(merge):   # only files the PR adds: re-pinned existing files (adaptix dev.txt) would move the base environment
        if p not in set(files) and re.match(r"^(requirements/.*\.txt|.*requirements[^/]*\.txt)$", p) and not re.search(r"(doc|lint|release|pkgutils|type|mypy)", p, re.I):
            try: txt = g.run("show", "%s:%s" % (merge, p))
            except Exception: txt = ""
            mspecs += [l.split("#")[0].strip() for l in (txt or "").splitlines() if l.strip() and not l.strip().startswith(("#", "-", "git+", "http"))]
    mspecs = [x for x in dict.fromkeys(mspecs) if x and not LINT.match(re.split(r"[\[<>=!~; ]", x, 1)[0])]
    if mspecs:
        inst.append("(pip install --no-cache-dir %s || echo 'pg: merge requirement specs not installed')" % " ".join(q(x) for x in mspecs))
        D.append("requirement specs the PR adds (merge commit), best-effort: %s" % mspecs[:12])
    if not installable:
        D.append("no installable project metadata: tests run with PYTHONPATH=/src")
    if backend.startswith("maturin") or backend.startswith("setuptools_rust"):
        D.append("WARNING: native (rust) extension build backend %s: needs cargo in image" % backend)
    # --- packages for check
    names = []
    names += [p.get("include") for p in (poetry.get("packages") or []) if isinstance(p, dict) and p.get("include")]
    whr = (((pp.get("tool", {}) or {}).get("setuptools", {}) or {}).get("packages", {}) or {})
    tops = sorted({f.split("/")[0] for f in files if f.endswith("/__init__.py") and f.count("/") == 1})
    srcs = sorted({f.split("/")[1] for f in files if f.startswith("src/") and f.endswith("/__init__.py") and f.count("/") == 2})
    pname = (proj.get("name") or poetry.get("name") or "").replace("-", "_").lower()
    cand = srcs or tops
    cand = [c for c in cand if not re.match(r"^(tests?|docs?|examples?|benchmarks?|scripts?|tools|build|dist|\.?venv)$", c)]
    pkgs = [c for c in cand if c.lower() == pname] or cand or [n for n in names if n and "/" not in n]
    pkgs = pkgs[:6]
    D.append("check packages: %s" % pkgs)
    # --- pytest + offline markers
    marker_text = "\n".join([g.show("pytest.ini"), g.show("tox.ini"), cfg_section(setupcfg, "tool:pytest"), json.dumps(((pp.get("tool", {}) or {}).get("pytest", {}) or {}))])
    declared = set(re.findall(r"['\"]?(\w+)\s*:", " ".join(re.findall(r"markers\s*=\s*(.*?)(?:\n\S|\Z)", marker_text, re.S)))) | set(re.findall(r"^\s*(\w+)\s*:", marker_text, re.M))
    used = set(re.findall(r"mark\.(\w+)", g.grep(r"pytest\.mark\.(%s)\b" % "|".join(OFFLINE_MARKERS), "*.py")))
    off = sorted(m for m in OFFLINE_MARKERS if m in used or m in declared)
    extra = ""
    if off:
        extra = "-m %s" % q("not " + " and not ".join(off))
        D.append("offline restriction: deselect markers %s" % off)
    test = "python -m pytest -p no:cacheprovider -o junit_family=xunit1 --junitxml=/out/report.xml -q $PG_EXTRA $PG_SEL"
    cons, cfile = lock_constraints(g)
    penv = {}
    if cons and not reqs:
        penv["PIP_CONSTRAINT"] = "/opt/pg/constraints.txt"
        D.append("%d versions pinned from %s via PIP_CONSTRAINT (unpinned resolution picks today's releases and breaks old commits)" % (len(cons), cfile))
    prof = dict(constraints="\n".join(cons) if penv else "", env=penv, lang="py", workdir="/src", pkgs=pkgs, install=" && ".join(inst), check="py" if pkgs else
                [("compileall", "python -m compileall -q -x '/(\\.git|docs?|node_modules)/' .")], test=test, adapter="pytest_junit", select="pytest",
                base_key=base_key, python=chosen, test_extra=extra, decisions=D)
    if not installable:
        prof["env"] = dict(prof["env"], PYTHONPATH="/src")
    # scoped selection: dirs/files of tests touching the PR (existing at base)
    ch = g.changed(merge)
    fs = set(files)
    sel = []
    for p in ch:
        if not p.endswith(".py"):
            continue
        cands = []
        if TEST_DIR_RE.search(p):
            cands.append(p)
        else:
            stem = os.path.basename(p)[:-3]
            cands += [f for f in files if os.path.basename(f) in ("test_%s.py" % stem, "%s_test.py" % stem) or re.search(r"(^|/)tests?/(.*/)?%s(/|\.py$)" % re.escape(stem), f)]
        for c in cands:
            if c.endswith("/__init__.py") or os.path.basename(c) == "conftest.py":
                c = os.path.dirname(c)
            while c and c not in fs and "/" in c:
                c = c.rsplit("/", 1)[0]
            if c in fs or (c and any(f.startswith(c + "/") for f in files)):
                sel.append(c)
    sel = sorted(set(sel))
    sel = [s for s in sel if not any(o != s and s.startswith(o + "/") for o in sel)]
    if sel:
        prof["scoped_sel"] = " ".join(q(s) for s in sel)
        D.append("scoped selection (slow suites): %s" % sel)
    return prof


# ============================================================== Go
def infer_go(g, repo, merge, lang_hint=None):
    D = []
    files = g.ls()
    mods = sorted((f for f in files if f.endswith("go.mod")), key=lambda f: f.count("/"))
    if not mods:
        raise SystemExit("no go.mod")
    root = mods[0]
    wd = os.path.dirname(root)
    txt = g.show(root)
    gv = re.search(r"^go\s+(\S+)", txt, re.M)
    tc = re.search(r"^toolchain\s+(\S+)", txt, re.M)
    D.append("go.mod at %s: go %s, toolchain %s (base image go1.24; newer versions auto-download at build and are kept in the module cache)" % (root, gv.group(1) if gv else "?", tc.group(1) if tc else "-"))
    if len(mods) > 1:
        D.append("nested modules %s are not covered by ./... of the root module" % mods[1:5])
    if g.has("go.work"):
        D.append("go.work present")
    prefix = "/src/" + wd if wd else "/src"
    vendor = any(f.startswith((wd + "/" if wd else "") + "vendor/modules.txt") for f in files)
    inst = "cd %s && %s" % (prefix, "go env GOVERSION" if vendor else "go mod download && go env GOVERSION")
    # //go:embed of build artifacts that are not committed (e.g. a zip built by make) -> placeholders so ./... compiles
    miss = []
    treeset = set(files)
    for ln in g.run("grep", "-nE", r"^//go:embed\s", g.commit, "--", "*.go").splitlines():
        m = re.match(r"^[^:]+:(.+?):\d+://go:embed\s+(.*)$", ln)
        if not m:
            continue
        d = os.path.dirname(m.group(1))
        for pat in m.group(2).split():
            pat = pat.replace("all:", "").strip('"`')
            if any(c in pat for c in "*?["):
                continue
            rel = os.path.normpath(os.path.join(d, pat))
            if rel not in treeset and not any(f.startswith(rel + "/") for f in files):
                miss.append(rel)
    if miss:
        inst += " && " + " && ".join("mkdir -p %s && : > %s" % (q(os.path.dirname("/src/" + p) or "/src"), q("/src/" + p)) for p in sorted(set(miss)))
        D.append("//go:embed targets missing from git (build artifacts): %s -> empty placeholder files at image build" % sorted(set(miss)))
    warm = "cd %s && (go build ./... ; go vet ./... ; go test -count=1 -run XXX_NONE ./...) >/dev/null 2>&1 || true" % prefix
    # build tags / network hints
    tags = set(re.findall(r"^//go:build\s+(\w+)", g.grep(r"^//go:build\s+\w+", "*_test.go"), re.M))
    extra = ""
    net_tests = g.grep(r"func (Test\w*(Network|Internet|Online|Remote|Integration|Live)\w*)\(", "*_test.go")
    D.append("test build tags seen in *_test.go: %s" % sorted(tags)[:8])
    nshort = len(g.grep(r"testing\.Short\(\)", "*_test.go").splitlines())
    if nshort >= 5:
        extra = "-short"
        D.append("offline restriction: -short (%d testing.Short() guards in tests; network/long tests skip themselves)" % nshort)
    tenv = {}
    if g.grep(r"known_hosts|SSH_KNOWN_HOSTS", "*.go"):
        tenv["SSH_KNOWN_HOSTS"] = "/dev/null"
        D.append("offline restriction: SSH_KNOWN_HOSTS=/dev/null (ssh transport tests start a local server but need some known_hosts file)")
    check = [("build", "go build ./..."), ("vet", "go vet ./...")]
    go_env = {"GOTOOLCHAIN": "auto"}
    if os.environ.get("PG_MIRROR_REGION", "").lower() == "cn":
        go_env["GOSUMDB"] = "sum.golang.google.cn"
    prof = dict(test_env=tenv, lang="go", env=go_env, workdir=prefix, install=inst, warm=warm, check=check,
                test="go test -count=1 -json $PG_EXTRA $PG_SEL > /out/report.jsonl", adapter="go_json", select="go", full_sel="./...", test_extra=extra, decisions=D)
    pk = sorted({"./" + os.path.dirname(p)[len(wd) + 1 if wd else 0:] if os.path.dirname(p) != wd else "." for p in g.changed(merge) if p.endswith(".go") and p.startswith(wd)})
    pk = [p.replace("./.", ".") if p.startswith("./.") and p != "." else p for p in pk]
    if pk:
        prof["scoped_sel"] = " ".join(q(p) for p in pk)
        D.append("scoped selection (slow suites): packages %s" % pk)
    return prof


# ============================================================== Rust
def infer_rs(g, repo, merge, lang_hint=None):
    D = []
    files = g.ls()
    cargo = g.toml("Cargo.toml")
    ws = cargo.get("workspace") or {}
    lock = g.has("Cargo.lock")
    chan = None
    for tf in ("rust-toolchain.toml", "rust-toolchain"):
        if g.has(tf):
            t = g.show(tf)
            m = re.search(r'channel\s*=\s*"([^"]+)"', t) or re.match(r"^\s*([\w.\-]+)\s*$", t)
            chan = m.group(1) if m else None
    msrv = (cargo.get("package") or {}).get("rust-version") or ((ws.get("package") or {}).get("rust-version"))
    D.append("cargo %s; Cargo.lock %s; rust-toolchain %s; rust-version %s (base rust:1 = latest stable)" % ("workspace" if ws else "package", "committed" if lock else "ABSENT -> generate-lockfile at build", chan, msrv))
    lk = g.show("Cargo.lock") if lock else ""
    crates = set(re.findall(r'^name = "([^"]+)"', lk, re.M))
    apt = sorted({v for c, v in APT_BY_CRATE.items() if c in crates and v and v not in ("libssl-dev",)})
    if apt:
        D.append("system libs from Cargo.lock crates: %s (pkg-config, libssl-dev, make already in base)" % apt)
    inst = "cd /src"
    if chan and chan not in ("stable", "nightly", "beta"):
        if os.environ.get("PG_MIRROR_REGION", "").lower() == "cn":
            inst += " && RUSTUP_DIST_SERVER=https://rsproxy.cn RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup rustup toolchain install %s --profile minimal" % chan
        else:
            inst += " && rustup toolchain install %s --profile minimal" % chan
        D.append("pinned toolchain %s installed" % chan)
    inst += " && " + ("" if lock else "cargo generate-lockfile && ") + "cargo fetch"
    # git submodules are not in the archive: crates whose tests read a submodule are excluded (wasmi: crates/wast/tests/spec)
    excl = []
    if g.has(".gitmodules"):
        for sp in re.findall(r"^\s*path\s*=\s*(\S+)", g.show(".gitmodules"), re.M):
            if re.search(r"(^|/)(benches|examples)(/|$)", sp): continue      # not built by check --lib --bins --tests or nextest
            d = os.path.dirname(sp)
            while d:
                if g.has(d + "/Cargo.toml"):
                    nm = (g.toml(d + "/Cargo.toml").get("package") or {}).get("name")
                    if nm and nm not in excl: excl.append(nm)
                    break
                d = os.path.dirname(d)
    if excl:
        D.append("crates excluded because their tests read git submodules absent from the archive: %s" % excl)
    ex = "".join(" --exclude " + n for n in excl)
    warm = "cd /src && (cargo check --workspace%s --lib --bins --tests >/dev/null 2>&1; cargo nextest run --workspace%s --no-run >/dev/null 2>&1) || true" % (ex, ex)
    prof = dict(lang="rs", workdir="/src", install=inst, warm=warm, check=[("cargo-check", "cargo check --workspace%s --lib --bins --tests --offline" % ex)],   # benches/examples may read unshipped data (oxvg)
                test="cargo nextest run --workspace%s --no-fail-fast --offline --config-file /opt/pg/nextest.toml $PG_SEL" % ex, adapter="nextest_junit", select="nextest",
                apt=" ".join(apt), decisions=D)
    # scoped: crates touched by the PR
    names = set()
    for p in g.changed(merge):
        d = os.path.dirname(p)
        while True:
            c = (d + "/" if d else "") + "Cargo.toml"
            if g.has(c):
                nm = (g.toml(c).get("package") or {}).get("name")
                if nm:
                    names.add(nm)
                break
            if not d:
                break
            d = os.path.dirname(d)
    if names:
        prof["scoped_sel"] = " ".join("-p " + n for n in sorted(names))
        D.append("scoped selection (slow suites): crates %s" % sorted(names))
    return prof


# ============================================================== Node / TS
def glob_pkgs(g, patterns):
    out = []
    pats = [p.strip("'\" ").rstrip("/") for p in patterns if not p.strip().startswith("!")]
    for f in g.ls():
        if f.endswith("/package.json") and "node_modules" not in f:
            d = f[:-len("/package.json")]
            if any(fnmatch.fnmatch(d, p.replace("**", "*")) or d == p for p in pats):
                out.append(d)
    return out


def test_scripts(scripts):
    """List the test script and its locally named package-manager scripts."""
    pending, seen, commands = ["test"], set(), []
    refs = re.compile(r"\b(?:npm\s+run(?:-script)?\s+|(?:pnpm|yarn)\s+(?:run\s+)?)([\w][\w:.-]*)")
    while pending:
        name = pending.pop()
        if name in seen or not isinstance(scripts.get(name), str):
            continue
        seen.add(name)
        cmd = scripts[name]
        commands.append(cmd)
        pending.extend(reversed(refs.findall(cmd)))
    return commands


def has_runner(pkg):
    d = dict(pkg.get("dependencies") or {}); d.update(pkg.get("devDependencies") or {})
    return any(k in d for k in ("vitest", "jest", "mocha", "borp")) or bool(
        re.search(r"vitest|jest|mocha|borp|--test", "\n".join(test_scripts(pkg.get("scripts") or {}))))


def node_base(g, root, D):
    """Node major the repository needs -> base key (None = node 20). packageManager pnpm 11+ needs Node 22, pnpm <= 7 fails on
 Node 20 (ERR_INVALID_THIS); otherwise .nvmrc/.node-version, then the lower bound of engines.node."""
    want, why = None, ""
    mise_node = mise_tool_version(g, "node")
    if mise_node:
        want, why = int(mise_node.split(".", 1)[0]), "mise node %s" % mise_node
    m = re.match(r"pnpm@(\d+)", str(root.get("packageManager") or ""))
    if m and int(m.group(1)) >= 11 and (want is None or want < 22): want, why = 22, "packageManager %s" % root["packageManager"]
    elif m and int(m.group(1)) <= 7 and want is None: want, why = 18, "packageManager %s" % root["packageManager"]
    if want is None:
        for f in (".nvmrc", ".node-version"):
            if g.has(f):
                mm = re.search(r"(\d+)", g.show(f))
                if mm: want, why = int(mm.group(1)), "%s %s" % (f, g.show(f).strip()[:20]); break
    if want is None:
        en = str((root.get("engines") or {}).get("node") or "")
        mm = re.search(r"(\d+)", en)
        if mm and int(mm.group(1)) >= 21: want, why = int(mm.group(1)), "engines.node %s" % en
    if want is None: return None
    key = None if 19 <= want <= 20 else "node18" if want <= 18 else "node22" if want <= 22 else "node24"
    D.append("node base: %s (%s)" % (key or "node 20", why))
    return key


def mise_tool_version(g, *names):
    tools = "|".join(re.escape(name) for name in names)
    for file in ("mise.toml", ".mise.toml"):
        text = g.show(file) if g.has(file) else ""
        match = re.search(r"(?m)^\s*(?:[\"']?(?:%s)[\"']?)\s*=\s*[\"'](\d+(?:\.\d+){0,2})[\"']" % tools, text)
        if match:
            return match[1]
    return None


def runner_build(g, members, runner, pm, berry=False):
    """the test runner is a workspace package of the repository itself whose bin loads build output
 git does not hold (vitest.mjs -> dist/cli.js), and the install runs with --ignore-scripts on a git-archive tree, so `npx vitest` died
 with ERR_MODULE_NOT_FOUND .../dist/cli.js. The image builds that package and the workspace packages it depends on after the install
 (offline-safe; ~3 min for vitest). The runner is built from the base; benchmark tests import the source they test, and run.sh keeps
 the untracked dist/ when it syncs a variant tree. -> (package name, shell command) or None"""
    if runner not in ("vitest", "jest", "mocha"):
        return None
    files = g.ls()
    for m in members:
        pj = g.json(m + "/package.json")
        if pj.get("name") != runner or not (pj.get("scripts") or {}).get("build"):
            continue
        if any(f.startswith(m + "/dist/") for f in files):
            return None
        bins = pj.get("bin") or {}
        bins = [bins] if isinstance(bins, str) else list(bins.values()) if isinstance(bins, dict) else []
        texts = [g.show(m + "/package.json")] + [g.show(os.path.normpath(os.path.join(m, b))) for b in bins]
        if not any(re.search(r"(^|[./\"'])dist/", t, re.M) for t in texts):
            return None
        if pm == "pnpm":
            cmd = "pnpm --filter %s... run build" % q(runner)
        elif berry:
            cmd = "yarn workspaces foreach -Rpt --from %s run build" % q(runner)
        else:
            cmd = "npm run build -w %s" % q(m)
        return runner, "(cd /src && %s || echo 'pg: building the workspace test runner %s failed')" % (cmd, runner)
    return None


def infer_node(g, repo, merge, lang_hint=None):
    D = []
    files = g.ls()
    root = g.json("package.json")
    # a pnpm workspace without a committed lockfile is still pnpm (packageManager, pnpm-workspace.yaml); npm rejects workspace:*
    pmf = str(root.get("packageManager") or "")
    if not pmf:
        pin = mise_tool_version(g, "pnpm", "github:pnpm/pnpm")
        if pin:
            pmf = "pnpm@" + pin
            root["packageManager"] = pmf
    pm = ("pnpm" if g.has("pnpm-lock.yaml") or pmf.startswith("pnpm@") or g.has("pnpm-workspace.yaml") else
          "yarn" if g.has("yarn.lock") or pmf.startswith("yarn@") else "npm")
    berry = pm == "yarn" and "__metadata:" in g.show("yarn.lock")[:4000]
    haslock = g.has("pnpm-lock.yaml") or g.has("yarn.lock") or g.has("package-lock.json") or g.has("npm-shrinkwrap.json")
    D.append("package manager %s%s (lockfile %s)" % (pm, " berry" if berry else "", "present" if haslock else "ABSENT"))
    # workspaces
    wsp = []
    if g.has("pnpm-workspace.yaml"):
        wsp = re.findall(r"^\s*-\s*['\"]?([^'\"\n#]+)", g.show("pnpm-workspace.yaml"), re.M)
    w = root.get("workspaces")
    if isinstance(w, dict):
        w = w.get("packages")
    if isinstance(w, list):
        wsp += w
    members = glob_pkgs(g, wsp) if wsp else []
    target, tname = "", None
    if members:
        cnt = {}
        for p in g.changed(merge):
            for m in members:
                if p.startswith(m + "/"):
                    cnt[m] = cnt.get(m, 0) + 1
        D.append("workspace members %d; PR touches %s" % (len(members), cnt or "none known"))
        if cnt:
            runnable = [m for m in cnt if has_runner(g.json(m + "/package.json"))]
            target = max(runnable or list(cnt), key=cnt.get)
            tname = g.json(target + "/package.json").get("name")
            D.append("workspace selected by changed paths: %s (%s)" % (target, tname))
        elif not has_runner(root):
            ranked = sorted(members, key=lambda m: -sum(1 for f in files if f.startswith(m + "/") and TEST_DIR_RE.search(f)))
            for m in ranked:
                if has_runner(g.json(m + "/package.json")):
                    target, tname = m, g.json(m + "/package.json").get("name")
                    D.append("root has no test runner; workspace with most tests and a runner: %s (%s)" % (target, tname)); break
    pkg = g.json(target + "/package.json") if target else root
    deps = {}
    for src in (root, pkg):
        deps.update(src.get("dependencies") or {}); deps.update(src.get("devDependencies") or {})
    scripts = dict(root.get("scripts") or {}); scripts.update(pkg.get("scripts") or {})
    # install
    life = [scripts.get(k, "") for k in ("preinstall", "install", "postinstall", "prepare")]
    needs_scripts = any(x and not re.search(r"husky|simple-git-hooks|lefthook|is-ci|npx only-allow", x) for x in life) or any(n in deps for n in NATIVE_NODE if n not in ("esbuild", "fsevents"))
    ign = "" if needs_scripts else " --ignore-scripts"
    D.append("install scripts %s (lifecycle=%s)" % ("ENABLED" if needs_scripts else "disabled", [x for x in life if x]))
    if pm == "pnpm":
        flt = " --filter %s..." % q(tname) if tname else ""
        declared = re.match(r"pnpm@(\d+(?:\.\d+){0,2})(?:\+|$)", pmf)
        setup = ""
        if declared:
            pattern = "^" + re.escape(declared[1]) + ("$" if declared[1].count(".") == 2 else r"\.")
            setup = "(pnpm --version 2>/dev/null | grep -Eq %s || npm install -g %s) && " % (q(pattern), q("pnpm@" + declared[1]))
            D.append("pnpm version from the repository configuration: %s" % declared[1])
        inst = "cd /src && %spnpm install %s%s%s && pnpm store prune" % (setup, "--frozen-lockfile" if haslock else "", ign, flt)
    elif pm == "yarn":
        if berry:
            inst = "cd /src && corepack enable && yarn install --immutable%s" % (" --mode=skip-build" if not needs_scripts else "")
        else:
            inst = ("cd /src && (yarn --version 2>/dev/null | grep -Fxq 1.22.22 || npm i -g --force yarn@1.22.22)"
                    " && yarn install --frozen-lockfile --ignore-engines%s" % ign)
    else:
        inst = "cd /src && %s --no-audit --no-fund%s" % ("npm ci" if haslock else "npm install", ign)
    # git dependencies written as ssh URLs cannot be fetched in the build; the same repositories over https can
    inst = inst.replace("cd /src && ", "cd /src && git config --global url.https://github.com/.insteadOf ssh://git@github.com/ && "
                        "git config --global --add url.https://github.com/.insteadOf git@github.com: && ", 1)
    ts = g.has((target + "/" if target else "") + "tsconfig.json") or "typescript" in deps
    wd = "/src/" + target if target else "/src"
    # runner
    runner = None
    commands = test_scripts(scripts)
    st = "\n".join(commands)
    for r, key in (("vitest", "vitest"), ("jest", "jest"), ("mocha", "mocha")):
        if key in deps or re.search(r"\b%s\b" % key, st):
            runner = r; break
    if not runner and ("borp" in deps or re.search(r"\bborp\b", st + " " + scripts.get("unit", ""))):
        runner = "borp"     # borp wraps node:test; its file globs come from .borp.yaml (fastify)
    node_script = next((cmd for cmd in commands if re.search(r"\b(?:node|tsx)\b[^;&|\n]*\s--test\b", cmd)), "")
    if not runner and (node_script or "node:test" in st):
        runner = "node"
    if not runner and any(re.match(r"^(ts-)?jest$|^@swc/jest$", d) for d in deps):
        runner = "jest"
    D.append("test runner: %s (scripts.test=%r)" % (runner, st[:80]))
    rb = runner_build(g, members, runner, pm, berry)
    if rb:
        if pm == "pnpm" and tname and rb[0] != tname:   # the runner's own build dependencies (rollup, ...) come with its filter
            inst = inst.replace(" && pnpm store prune", " --filter %s... && pnpm store prune" % q(rb[0]), 1)
        inst += " && " + rb[1]
        D.append("test runner %s is a workspace package whose bin loads unbuilt dist/: built after the install (%s)" % rb)
    if runner == "vitest":
        test, ad = "npx --no-install vitest run --reporter=json --outputFile=/out/report.json $PG_SEL", "jest_json"
    elif runner == "jest":
        test, ad = "npx --no-install jest --maxWorkers=3 --json --outputFile=/out/report.json $PG_SEL", "jest_json"
    elif runner == "mocha":
        test, ad = "npx --no-install mocha --reporter json $PG_SEL > /out/report.json", "mocha_json"
        # default scope = the paths the repository's own test script hands to mocha (`npm run test:src` -> `mocha test/unit-tests`);
        # without it mocha runs every suite under test/, including ones that import build output (mathjs)
        paths = []
        for cmd in commands:
            for m in re.finditer(r"\bmocha\b((?:\s+[^&|;]+?)?)(?=\s*(?:&&|\|\||;|$))", cmd):
                paths += [t for t in m.group(1).split() if not t.startswith("-")]
        if paths:
            full_sel = " ".join(paths)
            D.append("mocha scope from the test script: %s" % full_sel)
    elif runner == "borp":
        by = g.show(".borp.yaml") if g.has(".borp.yaml") else (g.show(".borp.yml") if g.has(".borp.yml") else "")
        globs = re.findall(r"^\s*-\s*['\"]?([^'\"\s]+)['\"]?\s*$", by.split("files:", 1)[1], re.M) if "files:" in by else []
        globs = globs or ["test/**/*.test.js", "test/**/*.test.mjs"]
        D.append("borp file globs: %s" % globs)
        # node 20 takes no globs: expand "dir/**/name" with find
        finds = []
        for x in globs:
            d, _, nm = x.partition("/**/")
            finds.append("find %s -name '%s' -not -path '*/node_modules/*'" % (d, nm) if nm else "ls %s" % x)
        test = ("if [ -n \"$PG_SEL\" ]; then set -- $PG_SEL; else set -- $( (%s) 2>/dev/null | sort -u); fi; "
                "node --test --test-concurrency=1 --test-reporter=/opt/pg/nodetest_reporter.mjs --test-reporter-destination=/out/report.jsonl \"$@\"") % "; ".join(finds)
        ad = "node_jsonl"      # serial: suites that listen on fixed ports collide when files run in parallel (fastify :3000)
    elif runner == "node":
        binary = "npx --no-install tsx" if re.match(r"\s*(?:npx\s+(?:--no-install\s+)?)?tsx\s+--test\b", node_script) else "node"
        flags = []
        for module in re.findall(r"--import(?:=|\s+)([./@\w-]+)", node_script):
            flags += ["--import", q(module)]
        flags += re.findall(r"--(?:experimental-transform-types|test-force-exit|test-timeout=\d+)\b", node_script)
        test = " ".join([binary, "--test", *flags, "--test-reporter=junit",
                         "--test-reporter-destination=/out/report.xml", "$PG_SEL"])
        ad = "nextest_junit"
    else:
        test, ad = "echo 'no test runner detected' >&2; exit 98", "jest_json"
        D.append("WARNING: no supported test runner detected (unusable without a hand profile)")
    check = []
    if ts and g.has((target + "/" if target else "") + "tsconfig.json"):
        check.append(("tsc", "npx --no-install tsc --noEmit -p tsconfig.json"))
    elif g.has("src") or any(f.startswith("src/") for f in files):
        check.append(("syntax+import", "node /opt/pg/jsimport.mjs src"))
    prof = dict(lang="ts" if ts else "js", workdir=wd, install=inst, check=check, test=test, adapter=ad, select="files", decisions=D, pm=pm)
    if rb:
        prof["runner_build"] = rb[1]
        prof["runner_pkg"] = rb[0]
    nb = node_base(g, root, D)
    if not nb and runner == "node" and "--experimental-transform-types" in st:
        nb = "node24"
        D.append("node24 base selected for --experimental-transform-types")
    if nb: prof["base_key"] = nb
    if runner == "mocha" and locals().get("full_sel"):
        prof["full_sel"] = full_sel
    if target:
        prof["workspace"] = target
    # a build step some suites need (tests import dist): record only
    if scripts.get("build") and not scripts.get("pretest") and runner in ("mocha", "node", "borp"):
        D.append("note: scripts.build exists (%s); suites importing dist/ need it run first" % scripts["build"][:60])
    return prof


# ============================================================== dispatch
def detect_lang(g, hint=None):
    fs = g.ls()
    cnt = {"go": 0, "rs": 0, "py": 0, "node": 0}
    for f in fs:
        if "/node_modules/" in f or "/vendor/" in f:
            continue
        e = os.path.splitext(f)[1]
        k = "go" if e == ".go" else "rs" if e == ".rs" else "py" if e == ".py" else "node" if e in (".ts", ".tsx", ".js", ".mjs") else None
        if k:
            cnt[k] += 1
    manifest = {"go": g.has("go.mod"), "rs": g.has("Cargo.toml"), "node": g.has("package.json") or g.has("pnpm-workspace.yaml"),
                "py": any(g.has(f) for f in ("pyproject.toml", "setup.py", "setup.cfg")) or any(re.match(r"requirements.*\.txt$", f) for f in fs)}
    hint = {"python": "py", "rust": "rs", "typescript": "node", "ts": "node", "js": "node", "javascript": "node"}.get(hint, hint)
    if hint in manifest and manifest[hint]:
        return hint
    c = [(cnt[k], k) for k in manifest if manifest[k]]
    return max(c)[1] if c else None


def infer(repo, commit, gd, merge=None, lang=None):
    g = Git(gd, commit)
    k = detect_lang(g, lang)
    if not k:
        raise SystemExit("cannot detect language of %s@%s" % (repo, commit))
    fn = {"go": infer_go, "rs": infer_rs, "py": infer_py, "node": infer_node}[k]
    prof = fn(g, repo, merge)
    prof["auto"] = True
    prof["decisions"].insert(0, "language %s inferred from manifest + file counts" % k)
    return prof


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("repo"); ap.add_argument("commit"); ap.add_argument("--merge"); ap.add_argument("--lang"); ap.add_argument("--git-dir")
    a = ap.parse_args()
    gd = a.git_dir or os.path.join(os.environ.get("PG_HOME", HERE), "cache", a.repo.replace("/", "__") + ".git")
    print(json.dumps(infer(a.repo, a.commit, gd, a.merge, a.lang), indent=1))
