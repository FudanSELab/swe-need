# polyglot env layer

Offline build / test / partial-patch evaluation for TS, JS, Go, Python, Rust repos (python>=3.8, stdlib only).

## CLI (`env.py`)
| command | what |
|---|---|
| `base <node\|go\|rs\|py\|all>` | build `polyglot/base-<k>` (toolchain + package-manager + mirrors) |
| `build <owner/repo> <commit> [--merge M] [--lang L]` | image `polyglot/<owner>-<repo>:<sha7>`: source at `/src`, deps installed at build time (network ON), runs offline. Repos without a hand-written profile get an inferred one (see Auto profiles) |
| `profile <repo> <commit> [--merge M]` | print the (hand or inferred) profile JSON without building |
| `worktree <repo> <commit> <dir>` | clean checkout via `git archive` from the bare cache `cache/<owner>__<repo>.git` |
| `partial <repo> <base> <merge> <dir> [--fraction .5]` | base + all test-file hunks of base..merge + every k-th production hunk |
| `check <image> <worktree> [--baseline result.json]` | build_check |
| `test <image> <worktree> [--select ID...] [--repeat N] [--scoped] [--extra=ARGS] [--env K=V...]` | per-test results; `--repeat 2` reports flaky; `--scoped` runs only the PR-touched dirs/packages (auto profiles, slow suites); `--extra=-short` overrides `profile.test_extra` (use `=`, the value starts with `-`) |
| `eval <image> <worktree> [--baseline ..]` | check + test; `outcome` = `build_failed` / `tests_failed` / `ok` |
| `build_targets.py [substr]`, `demo.py <substr> [pr]`, `summarize.py` | batch build / measurement driver / table |
| `autoprofile.py <repo> <commit> [--merge M]` | inference only (stdlib, no docker) |
| `auto_validate.py <repo> <base> <merge> [--scoped]` | build + check + 2x test at base, offline probe, check + test at merge -> `results_auto/*.json` (refuses when free disk < `PG_MIN_FREE_GB`=45) |

Each run is `docker run --rm --network none --label polyglot=1`, worktree mounted read-only at `/mnt/wt`, synced onto `/src`
(changed files copied with fresh mtime so cargo/tsc caches stay valid; deleted files removed), artifacts in `runs/pgout*/`.
Limits: `--cpus 8 --memory 16g --pids-limit 4096` (`PG_CPUS`, `PG_MEM`).

## Schemas
`test` -> `runs/<out>/result.json`
```
{"kind":"test","image":..,"rc":int,"runtime_s":[..per repeat..],"timed_out":bool,
 "report_error":null|"no report.xml","counts":{"passed":n,"failed":n,"skipped":n,"error":n},
 "flaky":[ids],"tests":{"<test_id>":"passed|failed|skipped|error"},"log":path,"out_dir":path,
 "test_build_error":bool}        # true when a suite/package could not run (compile/import error) or no report was produced
```
`error` = the test could not run (go build-failed package `<pkg>.[package]`, jest/vitest suite failure `<file>::<suite>`, yjs module import error).
`check` -> `{"kind":"check","ok":bool,"steps":[{"name","rc","log"}],"diagnostics":[{"step","file","line","code","msg"}],
 "new_diagnostics":[..],"ok_vs_baseline":bool}` (the last two only with `--baseline`; use it when the base commit itself has diagnostics).
`eval` -> `{"outcome","check_ok","n_diagnostics","counts","check":{..},"test":{..}}`; outcome is `build_failed` when the check has (new) diagnostics or no test could run.

Test ids: vitest/jest `relpath::full name`; pytest `file::Class::name[param]`; go `importpath.TestName/sub`; nextest `binary-id::test path`; yjs `tests/x.tests.js::testName`.
`--select` takes these ids (files/packages/names are derived from them; results are filtered back to the selection).

## Per-language recipe (profiles.py)
| lang | base image | deps | build_check | tests |
|---|---|---|---|---|
| TS valibot | node:20 + pnpm10 | `pnpm install --frozen-lockfile --filter valibot...` | `tsc --noEmit` (library/) | `vitest run --typecheck --reporter=json` |
| TS ts-pattern | node:20 | `npm ci` | `tsc --noEmit` | `jest --json` (ts-jest) |
| Go expr | golang:1.24 | `go mod download` + compile cache | `go build` (pkgs with non-test files, minus test/examples) + `go vet ./...` | `go test -json ./...` |
| Py sqlite-utils, httpx | python:3.12-slim | `pip install -e .` + dev deps | `compileall`, import every module (`pyimport.py`), pyflakes undefined names | `pytest --junitxml` (xunit1) |
| Rust pest, fd | rust:1-slim + cargo-nextest | `cargo fetch` + warm `nextest --no-run` | `cargo check --all-targets --offline` | `cargo nextest run` (junit) |
| JS yjs | node:20 | `npm ci` | `rollup -c` + import of every `src/*.js` | `rollup -c` then `docker/yjs_runner.mjs` (lib0 `run()` per test) |

## Network and mirror configuration
By default, `profiles.py` and `env.py` use standard upstream registries (`registry.npmjs.org`, `proxy.golang.org`, `pypi.org`, `crates.io`). Set `PG_MIRROR_REGION=cn` (or override `PG_APT_MIRROR`, `PG_NPM_REGISTRY`, `PG_GOPROXY`, `PG_PIP_INDEX_URL`, `PG_CARGO_MIRROR`, `PG_NODE_DIST_URL`) when building images behind a proxy or regional mirror.
The nextest binary comes from GitHub via host `curl` (cached in `assets/nextest.tgz`; pass `PG_ASSET_PROXY` if needed).

## Known limits
- pyright is not used (needs a node download); undefined names come from pyflakes.
- yjs `skipped` is not distinguished (lib0 treats a skip as success).
- If a merge commit changes dependency manifests, build an image for the merge commit (`demo.py` does this automatically).

## Auto profiles (no hand-written profile needed)
`autoprofile.infer(repo, commit, gitdir, merge)` reads manifests straight from the bare git cache (`git show`/`ls-tree`, no checkout) and returns the same dict as `profiles.PROFILES[repo]`.
A hand-written entry in `profiles.py` always wins (override). Extra fields: `base_key` (python 3.11/3.13 base variants), `apt`, `env` (build + run ENV, e.g. `GOTOOLCHAIN=auto`),
`full_sel` / `scoped_sel`, `test_extra` (`$PG_EXTRA` in the test command), `test_env` (per-run container env), `offline_excluded`, and `decisions` (why each choice was made).
The profile is stored as image label `pg.profile` (+ `pg.auto=1`) and as editable `profiles_auto/<slug>-<sha7>.json` (the file wins over the label; old images without a label still resolve through `profiles.py`).
| lang | inference |
|---|---|
| Go | `go.mod` at the shallowest path; `go`/`toolchain` lines (newer than base go1.24 -> `GOTOOLCHAIN=auto` + `GOSUMDB=sum.golang.google.cn`, toolchain cached in the module cache); `go mod download` (skipped with `vendor/`); check = `go build ./...` + `go vet ./...`; test = `go test -count=1 -json`; `-short` when >=5 `testing.Short()` guards; `SSH_KNOWN_HOSTS=/dev/null` when tests mention known_hosts; scoped = packages of changed `.go` files |
| Python | `requires-python`/poetry/setup.cfg/setup.py -> 3.12 > 3.11 > 3.13 base; extras (all but docs/lint-like), PEP 735 groups and poetry groups expanded to explicit specs (base pip < 25.1 has no `--group`; lint/docs specs dropped), requirements files (a `dev*` file alone, variant files old/pypy/min/none dropped), `pip install -e .[extras]` with fallbacks; check = compileall + import every module + pyflakes undefined names; pytest junitxml, `-m "not network ..."` for markers declared/used; scoped = tests dirs/files related to changed modules |
| Node/TS | pnpm/yarn/npm from the lockfile; scripts disabled unless lifecycle scripts or native deps; workspace picked from PR-changed paths (else the member with most tests and a runner); runner vitest/jest/mocha/`node --test` (parsers `jest_json`, `mocha_json`, junit); check = `tsc --noEmit` or `jsimport.mjs src`; custom `scripts.test` wrappers are reported as unsupported (use a hand profile, e.g. yjs) |
| Rust | workspace/package, `Cargo.lock` (generated when absent), pinned `rust-toolchain` via rsproxy.cn, apt libs from `Cargo.lock` crate names (`cmake`, `libcurl4-openssl-dev`, ...); check = `cargo check --workspace --all-targets --offline`; nextest JUnit; scoped = `-p <touched crates>` |
Offline probe (`auto_validate.py`): failures at base whose text matches network patterns (`adapters.NET_RE`) are written to `offline_excluded` and reported as `skipped`; `result.offline_excluded`/`results_auto/*.json` list them so nothing is hidden. Restrictions by mechanism (markers, `-short`, env) come first.
Repos are cached as shallow bare clones holding only base+merge (`git fetch --depth 1 origin <base> <merge>`): full histories of opa/boa are multi-GB.
