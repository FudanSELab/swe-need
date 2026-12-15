# SWE-Need

Official pipeline and prompt specifications for **Beyond Blueprint Implementation: Benchmarking Coding Agents with Need-Level Task Statements and Tests**.

- **Pipeline & Prompts**: [github.com/FudanSELab/swe-need](https://github.com/FudanSELab/swe-need)
- **Benchmark Dataset (SWE-Need-Bench, 101 tasks)**: [huggingface.co/datasets/swe-need/swe-need-bench](https://huggingface.co/datasets/swe-need/swe-need-bench)

**SWE-Need** is an automated pipeline for turning merged pull requests into repository-level coding tasks across **Python, TypeScript, JavaScript, Go, and Rust**. Its task statements disclose only requirements that cannot be derived from the base repository or common knowledge, its hidden test suites verify every behaviour through existing repository entry points wherever reachable, and its task fairness and test strength are calibrated through automated verification gates, independent review, and two-way solver audits.

---

## Core Prompt Specifications (`prompts/`)

The methodological core of **SWE-Need** lives in `prompts/`, which encodes the derivability classification (`statement` / `repo` / `domain`), isolated statement writing, shortcut resistance, and two-way calibration rules:

| Prompt File | Stage | Role |
|---|---|---|
| `prompts/author.md` | Authoring (Session 1) | Constructs the sub-task DAG (`CHAIN.json`), classifies each behaviour's derivation basis, and writes entry-point-anchored hidden tests |
| `prompts/statement.md` | Statement Writing (Session 2) | Drafts `problem.md` in an isolated workspace with no access to hidden tests or the reference patch |
| `prompts/statement_style.md` | Statement Writing | Style and non-leakage rules for natural, requirement-only problem statements |
| `prompts/derivability.md` | Shared Rubric | Formal criteria separating `statement:`, `repo:`, and `domain:` obligations |
| `prompts/checks.md` | Verification | Reference guide to mechanical host gates (DAG shape, prefix builds, ablation, mutation, static fairness) |
| `prompts/lang_notes.md` | Language Specifics | Per-language build, test, and entry-point rules for Python, TypeScript, JavaScript, Go, and Rust |
| `prompts/review.md` | Independent Review | Audits test derivability, prunes derivable clauses, flags uncovered behaviours, and constructs adversarial shortcut patches |
| `prompts/REVIEWER_BRIEF.md` | Independent Review | Concise reviewer contract and JSON verdict schema |
| `prompts/fairness.md` | Two-Way Calibration | Audits calibration solver failures to separate legitimate misses from unfair or over-specified assertions |
| `prompts/falsepass.md` | Two-Way Calibration | Screens passing solver patches differentially against the reference to catch weak tests |
| `prompts/newtests_review.md` | Two-Way Calibration | Audits newly added strengthening tests to verify they stay fair under the locked statement |

---

## Architecture Overview

Following the three-stage SWE-Need pipeline:

1. **Candidate Mining, Environment & Static Analysis (`mining/`, `env/`, `static/`)**
   - Mines merged feature PRs, builds offline Docker test environments (with per-repo profiles or automatic inference in `env/autoprofile.py`), partitions production diffs into symbol-linked code units, runs SCIP indexers (`scip-python`, `scip-typescript`, `scip-go`, `rust-analyzer`), builds def-use and call-graph reachability chains, and ranks multi-step PRs.
2. **Isolated Two-Session Authoring & Automated Gates (`bin/`, `prompts/`)**
   - Session 1 (`prompts/author.md`) constructs a prerequisite sub-task DAG (`CHAIN.json`), assigns each behaviour a derivation basis (`statement:`, `repo:`, or `domain:`), writes entry-point-anchored F2P/P2P tests, and validates in draft mode.
   - Session 2 (`prompts/statement.md`) writes `problem.md` in an isolated workspace without access to tests or the reference patch; `bin/stmtlock.py` locks the statement against post-hoc implementation leakage.
   - Host gates (`bin/materialize.py`, `bin/check.py`, `bin/gates.py`, `bin/hollow.py`) verify DAG shape, prefix builds, sub-task ablation/hollowing, mutation kill rates, and static fairness/anti-leak rules.
   - Authors run inside a `bubblewrap` sandbox (`bin/isolate.sh`) talking to a host-side verification daemon (`bin/kitd.py`) over `authorkit_client/`.
3. **Independent Review & Two-Way Calibration (`bin/next_step.py`, `bin/pipeline.py`, `solve/`, `prompts/`)**
   - Independent review (`prompts/review.md`, `prompts/derivability.md`, `bin/shortcut_gate.py`) audits assertion derivability, tests for trivial shortcuts, prunes redundant clauses, and flags uncovered behaviours.
   - Network-isolated solver execution and grading (`solve/solve.py`, `solve/proxy.py`) collect calibration runs, routing failing runs to fairness audits (`prompts/fairness.md`) and passing runs to differential false-pass screening (`prompts/falsepass.md`) and test strengthening (`prompts/newtests_review.md`).

---

## Directory Layout

| Directory / File | Role |
|---|---|
| `mining/` | GitHub GraphQL PR miner (`mine_prs.py`) |
| `static/` | Diff unit partitioning (`units.py`), tree-sitter + SCIP indexers (`indexers.py`, `scipread.py`, `tsdefs.py`, `refkind.py`), dependency & call-graph analysis (`analyze_pr.py`, `rank.py`, `full_pool.py`) |
| `env/` | Offline Docker image builder, per-language adapters, and auto-profiler (`env.py`, `profiles.py`, `autoprofile.py`, `adapters.py`, `auto_validate.py`, `runner_layer.py`, `docker/`) |
| `bin/` | Task prep (`prep.py`), verification gates (`materialize.py`, `check.py`, `gates.py`, `hollow.py`, `stmtlock.py`, `tpvocab.py`), pipeline state machine & runner (`pipeline.py`, `next_step.py`, `pgrun.sh`), sandbox & black-box kit (`isolate.sh`, `kitd.py`, `kitc.py`, `build_authorkit.sh`), review/calibration workspace builders (`review_ws.py`, `falsepass_ws.py`, `shortcut_gate.py`), and sample fixtures (`bin/fixtures/`) |
| `solve/` | Network-isolated solver container + allow-list HTTPS CONNECT proxy and offline grader (`solve.py`, `solve_inputs.py`, `proxy.py`, `inner.sh`, `run.sh`, `solve_watchdog.sh`) |
| `prompts/` | Author, statement-writer, and reviewer prompt specifications (`author.md`, `statement.md`, `derivability.md`, `review.md`, `fairness.md`, `falsepass.md`, `newtests_review.md`, `checks.md`, `statement_style.md`, `lang_notes.md`, `REVIEWER_BRIEF.md`) |
| `docs/` | Detailed pipeline specification (`docs/PIPELINE.md`) |
| `scripts/` | Environment & dependency check script (`scripts/setup_check.sh`) |

---

## Prerequisites

- **OS & Runtime**: Linux with Python 3.12+, `git`, `rsync`, and Docker Engine.
- **Python packages**: Install `requirements.txt` (`tree-sitter` and language grammars for Python, TypeScript, JavaScript, Go, Rust, plus `protobuf`).
- **Agent CLI**: Claude Code CLI (`claude` on `PATH` or configured via `PG_CLAUDE_BIN`) and an Anthropic-compatible API endpoint/key (`ANTHROPIC_AUTH_TOKEN` or `PG_API_KEY_FILE`).
- **Author Sandbox** *(recommended)*: `bubblewrap` (`bwrap`) with unprivileged user namespaces enabled (`bin/isolate.sh --probe`; set `PG_ISOLATE=0` to run without `bwrap`).
- **Static Analysis & Language Tooling** *(optional depending on stage/language)*:
  - GitHub CLI (`gh`) for `mining/mine_prs.py` and `bin/fetch_pr_md.sh`.
  - SCIP indexers (`scip`, `scip-go`, `scip-typescript`, `scip-python`, `rust-analyzer`) for `static/analyze_pr.py`.
  - Go toolchain + `goimports` for Go compilation/stubbing verification (`bin/hollow.py`).

---

## Quickstart

### 1. Install Dependencies & Check Setup
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export PG_PYTHON="$(pwd)/.venv/bin/python"

cp .env.example .env
# Edit .env or export ANTHROPIC_AUTH_TOKEN / PG_API_BASE_URL / PG_AUTHOR_MODEL
./scripts/setup_check.sh --build-kit
```

### 2. Build Base Docker Images
```bash
"$PG_PYTHON" env/env.py base all
```
For environments requiring regional package mirrors, set `PG_MIRROR_REGION=cn` or individual mirror variables (`PG_APT_MIRROR`, `PG_NPM_REGISTRY`, `PG_GOPROXY`, `PG_PIP_INDEX_URL`, `PG_CARGO_MIRROR`, `PG_NODE_DIST_URL`) before building.

### 3. Mine & Rank Candidate PRs (Stage 0)
```bash
"$PG_PYTHON" mining/mine_prs.py static/cands_pool.json owner/repo:python owner/repo2:go
"$PG_PYTHON" static/analyze_pr.py owner/repo 123
"$PG_PYTHON" static/rank.py
```

### 4. Prepare a Task Workspace
```bash
./bin/fetch_pr_md.sh owner/repo 123
"$PG_PYTHON" env/env.py build owner/repo <base_commit> --merge <merge_commit>
./bin/pgrun.sh prep.py owner/repo 123 tasks/<task_id> --pr-md tmp/prmd/owner_repo__123.md
```

### 5. Author, Verify, Review, and Calibrate a Task
Start authoring and automated verification:
```bash
./bin/pgrun.sh pipeline.py tasks/<task_id> <lang>
```
Drive subsequent review, solver calibration, fairness/false-pass audits, and finalization via the state machine:
```bash
./bin/pgrun.sh next_step.py tasks/<task_id>
```
`next_step.py` emits the next action (`SERVER <cmd>`, `REVIEW <kind>`, `WAIT`, `DONE`, or `STOP`). For `REVIEW` actions, run the printed `review_ws.py` / `falsepass_ws.py` preparation command, execute the review prompt with the reviewer workspace and brief, and apply the resulting JSON via `pipeline.py --from <audit|fairness|falsepass|testreview>`.

### 6. Standalone Solver Run & Patch Grading
Run a solver inside the egress-controlled container:
```bash
./solve/run.sh run tasks/<task_id> --run-id r1
```
Grade any candidate diff offline against the task's hidden tests:
```bash
./solve/run.sh grade tasks/<task_id> --run-id eval1 --patch path/to/model.patch
```

---

## Key Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PG_ROOT` | Auto-detected repo root | Root directory of the pipeline checkout |
| `PG_PYTHON` | `python3` on `PATH` | Python interpreter with `requirements.txt` installed |
| `PG_CLAUDE_BIN` | `claude` on `PATH` | Path to the Claude Code CLI binary |
| `PG_API_BASE_URL` | `https://api.anthropic.com` | Anthropic-compatible base URL for authoring sessions |
| `PG_AUTHOR_MODEL` | — *(required)* | Model name passed to `claude` during authoring |
| `PG_SOLVER_MODEL` | — *(required)* | Model name passed to `claude` in `solve/solve.py` |
| `PG_SOLVER_API_BASE_URL` | Falls back to `PG_API_BASE_URL` | API base URL used by calibration solver containers |
| `PG_ALLOW` | `<API_HOST>:443` | Allow-list `host:port` list for `solve/proxy.py` |
| `ANTHROPIC_AUTH_TOKEN` | — | API token (alternative to `PG_API_KEY_FILE`) |
| `PG_API_KEY_FILE` | `$PG_ROOT/.credentials/api_key` | Mode-600 file containing the API token |
| `PG_ISOLATE` | `1` | Enable (`1`) or disable (`0`) `bubblewrap` isolation for authoring |
| `PG_N_SOLVES` | `1` | Number of calibration solves per task generation |
| `PG_PROBE` | `0` | Enable (`1`) pre-audit difficulty probe `p1` |
| `PG_CPUS` / `PG_MEM` | `8` / `16g` (`3` in `pgrun.sh`) | Container CPU and memory limits |
| `PG_CHECK_JOBS` | `3` (in `pgrun.sh`) | Concurrent verification containers per `check.py` run |
| `PG_IMGSTORE` | `$PG_ROOT/images` | Optional directory of compressed `.tar.gz` task images |
| `PG_MIRROR_REGION` | Unset (upstream defaults) | Set to `cn` to enable regional apt/npm/pip/Go/Cargo mirrors |

---

## License

Code and prompt specifications in this repository are released under the [MIT License](LICENSE).
