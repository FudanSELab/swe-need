"""Per-repo build/check/test profiles.  One dict per repo; `lang` selects base image + adapters.

Fields
  lang      ts|go|py|rs|js
  workdir   cwd inside /src for check/test
  install   shell lines run at image build (network ON, via proxy)
  warm      optional lines run after install (compile caches)
  check     list of (step_name, cmd): build_check steps (all run, any non-zero => not ok)
  test      test command; $PG_SEL is replaced by host-built selection args
  adapter   report parser name (see adapters.py)
  select    selection style (see adapters.select_args)
"""

import os

_CN = os.environ.get("PG_MIRROR_REGION", "").lower() == "cn"
_APT_MIRROR = os.environ.get("PG_APT_MIRROR", "mirrors.tuna.tsinghua.edu.cn" if _CN else "")
_NPM_REG = os.environ.get("PG_NPM_REGISTRY", "https://registry.npmmirror.com" if _CN else "https://registry.npmjs.org")
_GOPROXY = os.environ.get("PG_GOPROXY", "https://goproxy.cn,direct" if _CN else "https://proxy.golang.org,direct")
_PIP_INDEX = os.environ.get("PG_PIP_INDEX_URL", "https://mirrors.aliyun.com/pypi/simple/" if _CN else "https://pypi.org/simple/")
_CARGO_MIRROR = os.environ.get("PG_CARGO_MIRROR", "sparse+https://rsproxy.cn/index/" if _CN else "")

BASES = {
    "node": ("node:20-bookworm-slim", "base-node"),
    "go": ("golang:1.24-bookworm", "base-go"),
    "rs": ("rust:1-slim-bookworm", "base-rs"),
    "py": ("python:3.12-slim", "base-py"),
    "py311": ("python:3.11.13-slim-bookworm", "base-py311"),   # variants for requires-python (auto profiles)
    "py313": ("python:3.13-slim", "base-py313"),
    # Node variants for repos whose package manager or .nvmrc/engines need another Node version
    "node18": ("node:20-bookworm-slim", "base-node18"),
    "node22": ("node:20-bookworm-slim", "base-node22"),
    "node24": ("node:20-bookworm-slim", "base-node24"),
}
# lang -> base key
LANG_BASE = {"ts": "node", "js": "node", "go": "go", "rs": "rs", "py": "py"}
LANG_SETUP = {"py311": "py", "py313": "py", "node18": "node", "node22": "node", "node24": "node"}   # variant base -> setup/env of the family

# extra base-image setup per base key (run once, network ON)
_APT_SED = ("sed -i 's#deb.debian.org#%s#g' /etc/apt/sources.list.d/debian.sources; " % _APT_MIRROR) if _APT_MIRROR else ""
APT = ("(unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY; " + _APT_SED +
       "apt-get update && apt-get install -y --no-install-recommends %s && rm -rf /var/lib/apt/lists/*)")
BASE_SETUP = {
    "node": APT % "git ca-certificates python3 make g++" + " && npm i -g pnpm@10 && npm cache clean --force",
    "go": APT % "git ca-certificates",
    "rs": APT % "git ca-certificates pkg-config libssl-dev make" + " && tar zxf /tmp/nextest.tgz -C /usr/local/cargo/bin && rm /tmp/nextest.tgz",   # nextest.tgz staged by env.py base (host curl via proxy)
    "py": APT % "git build-essential" + " && pip install --no-cache-dir pytest pyflakes",
}

BASE_SETUP["py311"] = BASE_SETUP["py313"] = BASE_SETUP["py"]
for _k in ("node18", "node22", "node24"):   # node.tar.xz staged by env.py base; extracted over /usr/local before pnpm is installed
    BASE_SETUP[_k] = (APT % "git ca-certificates python3 make g++") + " && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack && tar -xzf /tmp/node.tar.gz -C /usr/local --strip-components=1 && rm /tmp/node.tar.gz && node --version && npm i -g pnpm@10 && npm cache clean --force"

PROFILES = {
    "open-circle/valibot": dict(
        lang="ts", workdir="/src/library",
        install="cd /src && pnpm install --frozen-lockfile --filter valibot... && pnpm store prune",
        check=[("tsc", "pnpm exec tsc --noEmit")],
        test="pnpm exec vitest run --typecheck --reporter=json --outputFile=/out/report.json $PG_SEL",
        adapter="jest_json", select="files"),
    "gvergnaud/ts-pattern": dict(
        lang="ts", workdir="/src",
        install="cd /src && npm ci --no-audit --no-fund",
        check=[("tsc", "npx tsc --noEmit -p tsconfig.json")],
        test="npx jest --maxWorkers=3 --json --outputFile=/out/report.json $PG_SEL",   # >3 ts-jest workers get OOM-killed (SIGKILL) -> random suite errors
        adapter="jest_json", select="files"),
    "expr-lang/expr": dict(
        lang="go", workdir="/src",
        install="cd /src && go mod download",
        warm="cd /src && go test -count=1 -run XXX_NONE ./... >/dev/null 2>&1 || true",
        check=[("build", "go build $(go list -f '{{if .GoFiles}}{{.ImportPath}}{{end}}' ./... | grep -v /test/examples$)"), ("vet", "go vet ./...")],
        test="go test -count=1 -json $PG_SEL > /out/report.jsonl",
        adapter="go_json", select="go"),
    "simonw/sqlite-utils": dict(
        lang="py", workdir="/src", pkgs=["sqlite_utils"],
        install="cd /src && pip install --no-cache-dir -e . && (pip install --no-cache-dir --group dev || pip install --no-cache-dir hypothesis cogapp black flake8 mypy)",
        check="py",
        test="python -m pytest -p no:cacheprovider -o junit_family=xunit1 --junitxml=/out/report.xml -q $PG_SEL",
        adapter="pytest_junit", select="pytest"),
    "encode/httpx": dict(
        lang="py", workdir="/src", pkgs=["httpx"],
        install="cd /src && pip install --no-cache-dir -r requirements.txt",
        check="py",
        test="python -m pytest -p no:cacheprovider -o junit_family=xunit1 --junitxml=/out/report.xml -q $PG_SEL",
        adapter="pytest_junit", select="pytest"),
    "pest-parser/pest": dict(
        lang="rs", workdir="/src",
        # pest commits an unlocked workspace; bootstrap/ uses the crates.io pest_generator ("known-good"), so resolving
        # today's latest breaks old commits -> pin the registry pest_generator to the workspace's own version.
        install=("cd /src && cargo generate-lockfile >/dev/null 2>&1; V=$(sed -n 's/^version = \"\\(.*\\)\"/\\1/p' pest/Cargo.toml | head -1); "
                 "REG=$(awk '/^name = \"pest_generator\"/{getline v; print v}' Cargo.lock | sed 's/version = \"\\(.*\\)\"/\\1/' | grep -vx \"$V\" | head -1); "
                 "[ -n \"$REG\" ] && cargo update -p pest_generator@$REG --precise $V; cargo fetch"),
        warm="cd /src && (cargo build --package pest_bootstrap >/dev/null 2>&1 || true); cargo nextest run --workspace --no-run >/dev/null 2>&1 || true; cargo check --workspace --all-targets >/dev/null 2>&1 || true",
        check=[("cargo-check", "cargo check --workspace --all-targets --offline")],
        test="cargo nextest run --workspace --no-fail-fast --offline --config-file /opt/pg/nextest.toml $PG_SEL",
        adapter="nextest_junit", select="nextest"),
    "sharkdp/fd": dict(
        lang="rs", workdir="/src",
        install="cd /src && cargo fetch",
        warm="cd /src && cargo nextest run --no-run >/dev/null 2>&1 || true; cargo check --all-targets >/dev/null 2>&1 || true",
        check=[("cargo-check", "cargo check --all-targets --offline")],
        test="cargo nextest run --no-fail-fast --offline --config-file /opt/pg/nextest.toml $PG_SEL",
        adapter="nextest_junit", select="nextest"),
    "yjs/yjs": dict(
        lang="js", workdir="/src",
        install="cd /src && npm ci --no-audit --no-fund",
        check=[("rollup", "npx rollup -c"), ("syntax+import", "node /opt/pg/jsimport.mjs src")],
        test="npx rollup -c && node /opt/pg/yjs_runner.mjs /out/report.json $PG_SEL",   # tests import the package itself -> dist must be rebuilt from the worktree
        adapter="lib0_json", select="files"),
}

NEXTEST_TOML = '[profile.default]\nfail-fast = false\n[profile.default.junit]\npath = "/out/report.xml"\n'

# ENV set in base images (upstream defaults; set PG_MIRROR_REGION=cn or per-tool overrides for regional mirrors)
BASE_ENV = {
    "node": "npm_config_registry=%s npm_config_fetch_retries=6" % _NPM_REG,
    "go": "GOPROXY=%s GOSUMDB=off GOFLAGS=-buildvcs=false" % _GOPROXY,
    "rs": "CARGO_NET_RETRY=10 CARGO_REGISTRIES_CRATES_IO_PROTOCOL=sparse",
    "py": "PIP_INDEX_URL=%s PIP_RETRIES=10 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore PYTHONDONTWRITEBYTECODE=1 SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0 PDM_BUILD_SCM_VERSION=0.0.0" % _PIP_INDEX,   # sources come from git archive (no .git): vcs version plugins (hatch-vcs, setuptools-scm, pdm) need a pretend version
}
BASE_ENV["py311"] = BASE_ENV["py313"] = BASE_ENV["py"]
BASE_ENV["node18"] = BASE_ENV["node22"] = BASE_ENV["node24"] = BASE_ENV["node"]
# Written to /usr/local/cargo/config.toml in the rs base when PG_CARGO_MIRROR or PG_MIRROR_REGION=cn is set
CARGO_CONFIG = ("""[source.crates-io]
replace-with = 'pg-mirror'
[source.pg-mirror]
registry = '%s'
""" % _CARGO_MIRROR) if _CARGO_MIRROR else ""
