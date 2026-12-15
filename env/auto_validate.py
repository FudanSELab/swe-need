#!/usr/bin/env python3
"""Validate an auto profile end-to-end for repo@base (+ merge): build image, check + 2x test at base, eval at merge.
usage: auto_validate.py <repo> <base> <merge> [--scoped] [--keep-image] [--lang L]   (runs on the server, python>=3.8)
Writes results_auto/<slug>-<sha7>.json; refuses to build when free disk < PG_MIN_FREE_GB (default 45)."""
import argparse, json, os, shutil, subprocess, sys, time, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adapters as A

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("PG_HOME", HERE)
ENV = [sys.executable, os.path.join(HERE, "env.py")]
DEPS = ("go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
        "pyproject.toml", "setup.py", "setup.cfg", "poetry.lock", "uv.lock")


def free_gb():
    s = os.statvfs("/")
    return s.f_bavail * s.f_frsize / 1e9


def run(args, timeout=None):
    r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
    return r.returncode, r.stdout


def jenv(*a, timeout=None):
    rc, out = run(ENV + list(a), timeout)
    i = out.find("{")
    try:
        return json.loads(out[i:])
    except ValueError:
        return {"error": out[-1500:], "rc": rc}


def slim(t):
    return {k: t.get(k) for k in ("counts", "runtime_s", "flaky", "timed_out", "report_error", "test_build_error", "rc", "infra_retries", "out_dir")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo"); ap.add_argument("base"); ap.add_argument("merge")
    ap.add_argument("--scoped", action="store_true"); ap.add_argument("--keep-image", action="store_true"); ap.add_argument("--lang")
    ap.add_argument("--timeout", type=int, default=3600)
    a = ap.parse_args()
    if free_gb() < float(os.environ.get("PG_MIN_FREE_GB", "45")):
        sys.exit("free disk %.1f GB < threshold; stop" % free_gb())
    gd = os.path.join(HOME, "cache", a.repo.replace("/", "__") + ".git")
    base = subprocess.check_output(["git", "--git-dir", gd, "rev-parse", a.base], universal_newlines=True).strip()
    merge = subprocess.check_output(["git", "--git-dir", gd, "rev-parse", a.merge], universal_newlines=True).strip()
    res = {"repo": a.repo, "base": base, "merge": merge, "scoped": a.scoped, "started": time.strftime("%F %T")}
    outp = os.path.join(HOME, "results_auto"); os.makedirs(outp, exist_ok=True)
    fn = os.path.join(outp, "%s-%s.json" % (a.repo.replace("/", "-").lower(), base[:7]))

    def save():
        json.dump(res, open(fn, "w"), indent=1)

    b = jenv("build", a.repo, base, "--merge", merge, *(["--lang", a.lang] if a.lang else []))
    res["build"] = b; save()
    if b.get("rc") != 0:
        print(json.dumps(res)[:2000]); return 1
    image = b["image"]
    prof = jenv("profile", a.repo, base, "--merge", merge, *(["--lang", a.lang] if a.lang else []))
    res["profile"] = {k: prof.get(k) for k in ("lang", "workdir", "install", "check", "test", "full_sel", "scoped_sel", "test_extra", "base_key", "decisions")}
    wtd = tempfile.mkdtemp(prefix="wt_auto_", dir=HOME)   # per process: parallel runs shared wt_auto and clobbered each other (LESSONS 62)
    wb, wm = os.path.join(wtd, "base"), os.path.join(wtd, "merge")
    run(ENV + ["worktree", a.repo, base, wb]); run(ENV + ["worktree", a.repo, merge, wm])
    sc = ["--scoped"] if a.scoped else []
    # base: check, then 2 test runs
    c = jenv("check", image, wb, "--json")
    res["base_check"] = {"ok": c.get("ok"), "n_diag": len(c.get("diagnostics", [])), "diag_head": c.get("diagnostics", [])[:5], "runtime_s": c.get("runtime_s"), "timed_out": c.get("timed_out"), "out_dir": c.get("out_dir")}
    save()
    t = jenv("test", image, wb, "--repeat", "2", "--timeout", str(a.timeout), "--json", *sc)
    res["base_test"] = slim(t)
    res["base_test"]["failed_head"] = [k for k, v in (t.get("tests") or {}).items() if v in ("failed", "error")][:15]
    # offline probe: failures at base whose text points at the network are recorded as profile.offline_excluded (reported, not hidden)
    jf = os.path.join(HOME, "profiles_auto", image.split("/", 1)[1].replace(":", "-") + ".json")
    tb = t.get("tests") or {}
    nf = [k for k, v in tb.items() if v in ("failed", "error")]
    if nf and os.path.exists(jf):
        net = A.network_failures(t["out_dir"], res["profile"] and prof["adapter"], tb)
        pj = json.load(open(jf)); pj["offline_excluded"] = net; json.dump(pj, open(jf, "w"), indent=1, sort_keys=True)
        res["offline"] = {"base_failed": len(nf), "network_excluded": len(net), "residual_failed": [k for k in nf if k not in set(net)][:20], "excluded_head": net[:10]}
    save()
    # merge commit: dependency manifests changed -> separate image
    _, ch = run(["git", "--git-dir", gd, "diff", "--name-only", base, merge])
    dep_changed = [f for f in ch.split() if os.path.basename(f) in DEPS]
    res["dep_files_changed"] = dep_changed
    mimage = image
    if dep_changed:
        mb = jenv("build", a.repo, merge, "--merge", merge, *(["--lang", a.lang] if a.lang else []))
        res["merge_build"] = {k: mb.get(k) for k in ("image", "rc", "build_s", "size_mb")}
        if mb.get("rc") == 0:
            mimage = mb["image"]
    res["merge_image"] = mimage
    mc = jenv("check", mimage, wm, "--json")
    res["merge_check"] = {"ok": mc.get("ok"), "n_diag": len(mc.get("diagnostics", [])), "diag_head": mc.get("diagnostics", [])[:5], "runtime_s": mc.get("runtime_s")}
    mt = jenv("test", mimage, wm, "--timeout", str(a.timeout), "--json", *sc)
    res["merge_test"] = slim(mt)
    bt, mtt = t.get("tests") or {}, mt.get("tests") or {}
    res["merge_test"]["failed_head"] = [k for k, v in mtt.items() if v in ("failed", "error")][:15]
    res["merge_vs_base"] = {"new_tests": len(set(mtt) - set(bt)), "removed_tests": len(set(bt) - set(mtt)),
                            "fail_to_pass": len([k for k in mtt if mtt[k] == "passed" and bt.get(k) in ("failed", "error")]),
                            "pass_to_fail": len([k for k in mtt if mtt[k] in ("failed", "error") and bt.get(k) == "passed"])}
    sz = jenv_size(image)
    res["image_size_mb"] = sz
    res["finished"] = time.strftime("%F %T"); save()
    shutil.rmtree(wtd, ignore_errors=True)
    if not a.keep_image:
        pass   # images are removed by the caller after review (keeps the profile label available for debugging)
    print(json.dumps({k: res[k] for k in ("repo", "image_size_mb", "base_check", "base_test", "merge_check", "merge_test", "merge_vs_base")})[:3000])
    return 0


def jenv_size(image):
    rc, out = run(["docker", "image", "inspect", "-f", "{{.Size}}", image])
    try:
        return round(int(out.strip()) / 1e6)
    except ValueError:
        return None


if __name__ == "__main__":
    sys.exit(main())
