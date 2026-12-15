#!/usr/bin/env python3
"""runner_layer.py <image> [--tag NEW] [--dry-run]

12-01 (vitest11101w, vitest11515w): an image built before autoprofile.runner_build lacks the built workspace test runner (vitest.mjs ->
dist/cli.js, ERR_MODULE_NOT_FOUND).  This adds one layer FROM the existing image that runs the runner build offline (--network none)
and tags it as the same image (or --tag NEW).  Labels (pg.profile), ENV and the installed node_modules are inherited, so profiles and
tasks need no change.  The repository and commit come from the image's PG_REPO / PG_COMMIT."""
import argparse, json, os, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import autoprofile as AP

HOME = os.environ.get("PG_HOME", HERE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image"); ap.add_argument("--tag"); ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    r = subprocess.run(["docker", "image", "inspect", "-f", "{{json .Config.Env}}", a.image], stdout=subprocess.PIPE, universal_newlines=True)
    if r.returncode: raise SystemExit("image %s not present locally" % a.image)
    env = dict(e.split("=", 1) for e in json.loads(r.stdout))
    repo, commit = env.get("PG_REPO"), env.get("PG_COMMIT")
    if not repo or not commit: raise SystemExit("image carries no PG_REPO/PG_COMMIT")
    gd = os.path.join(HOME, "cache", repo.replace("/", "__") + ".git")
    prof = AP.infer(repo, commit, gd)
    cmd = prof.get("runner_build")
    if not cmd:
        print(json.dumps({"image": a.image, "runner_build": None, "note": "test runner needs no build"})); return 0
    tag = a.tag or a.image
    df = "FROM %s\nRUN %s\n" % (a.image, cmd)
    if a.dry_run:
        print(df); return 0
    r = subprocess.run(["docker", "build", "--network", "none", "--label", "pg.runner_build=1", "-t", tag, "-"], input=df,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    runner = prof.get("runner_pkg")
    probe = subprocess.run(["docker", "run", "--rm", "--network", "none", tag, "bash", "-c", 'cd "$PG_WORKDIR" && npx --no-install %s --version' % (runner or "vitest")],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True) if r.returncode == 0 else None
    ok = bool(probe) and probe.returncode == 0
    print(json.dumps({"image": tag, "from": a.image, "rc": r.returncode, "runner_starts": ok, "runner_version": probe.stdout.strip()[-200:] if probe else "",
                      "tail": r.stdout[-800:] if not ok else ""}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
