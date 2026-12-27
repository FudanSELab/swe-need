"""Raw report -> normalized {test_id: status}.  status in passed|failed|skipped|error.
`error` = the test (or its suite/package) could not run (compile/collection/import error)."""
import json, os, re, shlex
import xml.etree.ElementTree as ET


def _rel(p):
    p = p.replace("\\", "/")
    for pre in ("/src/",):
        if p.startswith(pre):
            return p[len(pre):]
    return p


# ---------------------------------------------------------------- parsers
def jest_json(out):
    f = os.path.join(out, "report.json")
    if not os.path.exists(f):
        return None, "no report.json"
    d = json.load(open(f))
    res = {}
    for tr in d.get("testResults", []):
        name = _rel(tr.get("name", ""))
        # vitest json uses workdir-relative? keep as given (strip /src/)
        ars = tr.get("assertionResults", [])
        if not ars and tr.get("status") == "failed":
            res["%s::<suite>" % name] = "error"
        for a in ars:
            st = a.get("status")
            st = {"passed": "passed", "failed": "failed", "pending": "skipped", "skipped": "skipped",
                  "todo": "skipped", "disabled": "skipped"}.get(st, "error")
            res["%s::%s" % (name, a.get("fullName") or a.get("title"))] = st
    return res, None


ADDR_RE = re.compile(r"0x[0-9a-f]{6,}")


def go_json(out, texts=None):
    f = os.path.join(out, "report.jsonl")
    if not os.path.exists(f):
        return None, "no report.jsonl"
    res, pkgout, pkgstat = {}, {}, {}
    for line in open(f, errors="replace"):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        pkg, t, act = e.get("Package", ""), e.get("Test"), e.get("Action")
        if t:
            t = ADDR_RE.sub("0xADDR", t)   # subtests named after pointers differ per run -> stable ids
        if act == "output" and not t:
            pkgout.setdefault(pkg, []).append(e.get("Output", ""))
        if act == "output" and t and texts is not None:
            texts["%s.%s" % (pkg, t)] = texts.get("%s.%s" % (pkg, t), "") + e.get("Output", "")
        if t:
            tid = "%s.%s" % (pkg, t)
            if act in ("pass", "fail", "skip"):
                res[tid] = {"pass": "passed", "fail": "failed", "skip": "skipped"}[act]
        elif act in ("pass", "fail", "skip"):
            pkgstat[pkg] = act
    # parent tests that fail only because a subtest failed stay "failed" (as go reports)
    for pkg, act in pkgstat.items():
        if act == "fail" and not any(k.startswith(pkg + ".") for k in res):
            res["%s.[package]" % pkg] = "error"
        elif act == "fail":
            txt = "".join(pkgout.get(pkg, []))
            if "build failed" in txt or "[setup failed]" in txt:
                res["%s.[package]" % pkg] = "error"
    return res, None


def _junit_cases(root):
    for tc in root.iter("testcase"):
        st = "passed"
        if tc.find("skipped") is not None:
            st = "skipped"
        if tc.find("failure") is not None:
            st = "failed"
        if tc.find("error") is not None:
            st = "error"
        yield tc, st


def pytest_junit(out, texts=None):
    f = os.path.join(out, "report.xml")
    if not os.path.exists(f):
        return None, "no report.xml"
    root = ET.parse(f).getroot()
    res = {}
    for tc, st in _junit_cases(root):
        cls, name, fl = tc.get("classname", ""), tc.get("name", ""), tc.get("file")
        if fl:
            mod = fl[:-3].replace("/", ".")
            rest = cls[len(mod) + 1:] if cls.startswith(mod + ".") else ""
            tid = fl + "::" + (rest.replace(".", "::") + "::" if rest else "") + name
        else:
            tid = "%s::%s" % (cls, name)
        if name in ("", ) or (tc.find("error") is not None and not name.startswith("test")):
            st = "error"
        tid = ADDR_RE.sub("0xADDR", tid)   # param ids containing object reprs differ per run
        n = 1
        while tid in res:                  # keep colliding normalized ids distinct and deterministic
            n += 1; tid = "%s#%d" % (tid.split("#")[0], n)
        res[tid] = st
        if texts is not None and st in ("failed", "error"):
            for el in list(tc.findall("failure")) + list(tc.findall("error")):
                texts[tid] = texts.get(tid, "") + (el.get("message") or "") + (el.text or "")
    return res, None


def nextest_junit(out, texts=None):
    f = os.path.join(out, "report.xml")
    if not os.path.exists(f):
        return None, "no report.xml"
    root = ET.parse(f).getroot()
    res = {}
    suites = [(ts.get("name"), list(_junit_cases(ts))) for ts in root.iter("testsuite")]
    # Node's built-in reporter puts ordinary tests directly under <testsuites>.
    suites.extend((_rel(tc.get("file") or tc.get("classname") or ""), list(_junit_cases(tc)))
                  for tc in root.findall("testcase"))
    for suite, cases in suites:
        for tc, st in cases:
            tid = "%s::%s" % (suite, tc.get("name"))
            res[tid] = st
            if texts is not None and st in ("failed", "error"):
                for el in list(tc.findall("failure")) + list(tc.findall("error")) + list(tc.findall("system-err")):
                    texts[tid] = texts.get(tid, "") + (el.get("message") or "") + (el.text or "")
    return res, None


def node_jsonl(out, texts=None):
    """report.jsonl from docker/nodetest_reporter.mjs: id = <file relative to /src>::<outer > ... > test name>"""
    f = os.path.join(out, "report.jsonl")
    if not os.path.exists(f):
        return None, "no report.jsonl"
    res = {}
    for line in open(f, errors="replace"):
        try: r = json.loads(line)
        except ValueError: continue
        tid = "%s::%s" % (_rel(r.get("file") or ""), r.get("name", ""))
        st = r.get("status", "failed")
        if r.get("suite") and st == "failed": st = "error"
        n = 1
        while tid in res:
            n += 1; tid = "%s#%d" % (tid.split("#")[0], n)
        res[tid] = st
        if texts is not None and st in ("failed", "error"):
            texts[tid] = r.get("error") or ""
    return res, None


def lib0_json(out):
    f = os.path.join(out, "report.json")
    if not os.path.exists(f):
        return None, "no report.json"
    return json.load(open(f)), None


def mocha_json(out):
    f = os.path.join(out, "report.json")
    if not os.path.exists(f):
        return None, "no report.json"
    with open(f, errors="replace") as report:
        text = report.read()
    try:
        d = json.loads(text)
    except ValueError:
        start = re.search(r'(?m)^\{\s*"stats"\s*:', text)
        if not start:
            return None, "no Mocha JSON reporter output"
        try:
            d = json.JSONDecoder().raw_decode(text[start.start():])[0]
        except ValueError:
            return None, "incomplete Mocha JSON reporter output"
    res = {}
    for key, st in (("passes", "passed"), ("pending", "skipped"), ("failures", "failed")):
        for t in d.get(key, []):
            res["%s::%s" % (_rel(t.get("file") or ""), t.get("fullTitle"))] = st
    return res, None


PARSERS = {"mocha_json": mocha_json, "jest_json": jest_json, "go_json": go_json, "pytest_junit": pytest_junit,
           "nextest_junit": nextest_junit, "lib0_json": lib0_json, "node_jsonl": node_jsonl}


# ---------------------------------------------------------------- selection
def select_args(style, ids):
    """ids -> (shell-quoted CLI args restricting execution, optional filter fn on ids)."""
    if not ids:
        return ""
    q = shlex.quote
    if style == "files":          # jest/vitest/lib0: run only the files named in ids
        fs = sorted({i.split("::")[0] for i in ids})
        return " ".join(q(f if not f.startswith("library/") else f[len("library/"):]) for f in fs)
    if style == "pytest":
        return " ".join(q(i) for i in ids)
    if style == "go":
        ms = [_GOID.match(i) for i in ids]
        ms = [m for m in ms if m]
        top = sorted({m.group(2) for m in ms})
        run = "-run " + q("^(%s)$" % "|".join(re.escape(t) for t in top)) if top else ""
        return run + " " + " ".join(q(p) for p in sorted({m.group(1) for m in ms}))
    if style == "nextest":
        exprs = " | ".join("test(=%s)" % i.split("::", 1)[1] for i in ids)
        return "-E " + q(exprs)
    raise ValueError(style)


_GOID = re.compile(r"^(.*?)\.((?:Test|Example|Fuzz)\w*)(/.*)?$")


def select_filter(ids):
    s = set(ids)
    return lambda tid: tid in s or any(tid.startswith(i + "/") for i in s)


NET_RE = re.compile(r"dial tcp|no such host|network is unreachable|connection refused|Temporary failure in name resolution|Name or service not known|"
                    r"i/o timeout|Could not resolve|ConnectError|ConnectionError|urlopen error|getaddrinfo|EAI_AGAIN|MaxRetryError|NameResolutionError|"
                    r"x509|TLS handshake|proxyconnect|ENOTFOUND|ECONNREFUSED|EAI_|failed to lookup address|dns error|Network is unreachable|"
                    r"error sending request|tcp connect error|github\.com|git-fixtures", re.I)


def network_failures(out, adapter, tests):
    """ids of failed tests whose failure text points at the network (go parents count when every failed descendant does)."""
    texts = {}
    PARSERS[adapter](out, texts) if adapter in ("go_json", "pytest_junit", "nextest_junit", "node_jsonl") else None
    failed = [k for k, v in tests.items() if v in ("failed", "error")]
    fs = set(failed)
    kids = {k: [x for x in failed if x.startswith(k + "/")] for k in failed} if adapter == "go_json" else {k: [] for k in failed}
    net = set()
    for k in failed:
        if not kids[k] and NET_RE.search(texts.get(k, "")):
            net.add(k)
    if adapter == "go_json":
        for k in sorted(failed, key=len, reverse=True):
            if kids[k] and all((x in net) for x in kids[k] if not kids[x]):
                net.add(k)
    return sorted(net)
