<div align="center">

# SWE-Need

### Beyond Blueprint Implementation: Benchmarking Coding Agents with Need-Level Task Statements and Tests

**Xiyue Shang, Chen Xu, Junhao Zeng, Mingxin Jiang, Kai Yu, Yijian Wu, Chong Wang, Xin Peng**  
*CodeWisdom · College of Computer Science and Artificial Intelligence, Fudan University*

[![Dataset](https://img.shields.io/badge/%F0%9F%A4%97%20Hugging%20Face-SWE--Need--Bench-FFD21E?style=flat-square)](https://huggingface.co/datasets/swe-need/swe-need-bench)
[![Docker Images (GHCR)](https://img.shields.io/badge/GHCR-101%20Task%20Images-2496ED?style=flat-square&logo=docker&logoColor=white)](https://github.com/orgs/FudanSELab/packages/container/package/swe-need-bench)
[![License: MIT](https://img.shields.io/badge/License-MIT-0E419C?style=flat-square)](LICENSE)
[![Languages](https://img.shields.io/badge/Languages-Python%20%7C%20TS%20%7C%20JS%20%7C%20Go%20%7C%20Rust-00B298?style=flat-square)](#-benchmark-summary--key-results)

**English** | [**简体中文**](README_zh.md)

</div>

---

**SWE-Need** is an automated pipeline that turns merged pull requests into repository-level coding tasks with **need-level task statements and hidden tests** across **Python, TypeScript, JavaScript, Go, and Rust**.

- **Entry-Point Anchored Verification**: Hidden tests exercise every required behaviour through entry points already present in the base repository (public APIs, CLIs) wherever reachable, leaving newly added functions beneath them as free design choices.
- **Need-Level Statements**: Task statements are drafted in an isolated workspace blind to the reference patch and hidden tests, keeping only behaviours that cannot be derived from the base repository or common knowledge (**68.8%** of tested feature behaviours remain unstated, derivable obligations; only **10.6%** of new public interfaces are named).
- **Automated Gates & Two-Way Calibration**: Static AST isolation, DAG prefix builds, sub-task ablation, mutation testing (**76.5%** pooled kill rate), independent review, shortcut resistance checks, and two-way solver calibration ensure tests stay both fair and strong—validated by a three-engineer independent human audit (**96.0%** derivable and fair, **0%** unfair).

<div align="center">
  <img src="assets/hero.png" alt="SWE-Need vs Patch-Coupled Benchmarks on TomWright/dasel #289" width="96%"/>
</div>

---

## Key Highlights

- **Pipeline & Prompts (this repository)**: Complete multi-language mining, static SCIP/call-graph analysis, offline Docker environment builders, isolated two-session authoring, mechanical verification gates, two-way calibration state machine, and **all 11 full prompt specifications** (`prompts/`).
- **Benchmark Dataset ([`swe-need/swe-need-bench`](https://huggingface.co/datasets/swe-need/swe-need-bench))**: **101 tasks** across **54 open-source repositories** in five languages, containing **2,870** mutation-checked hidden tests, verified reference patches, and structured requirement derivation metadata (`CHAIN.json`).
- **Pre-Built Docker Images ([`ghcr.io/fudanselab/swe-need-bench`](https://github.com/orgs/FudanSELab/packages/container/package/swe-need-bench))**: All **101** offline evaluation environments published on GHCR and tagged by `instance_id` (e.g., `docker pull ghcr.io/fudanselab/swe-need-bench:dasel289w`), referenced directly in each dataset row's `docker_image` column.

---

## Benchmark Summary & Key Results

### SWE-Need-Bench Composition (101 Tasks, 54 Repositories)

| Language | Repos | Tasks | Mean Sub-tasks | Mean Behaviours | Pooled Exposure | Mean Ref. Lines | Mutation Kill Rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| Python | 14 | 27 | 4.7 | 21.3 | 30.6% | 441.4 | 76.4% |
| TypeScript | 16 | 24 | 5.0 | 21.9 | 28.3% | 593.3 | 77.0% |
| JavaScript | 7 | 11 | 5.3 | 22.3 | 38.8% | 521.1 | 85.3% |
| Go | 11 | 29 | 4.8 | 23.5 | 34.0% | 432.9 | 72.2% |
| Rust | 6 | 10 | 4.7 | 18.8 | 20.7% | 400.3 | 74.8% |
| **Overall** | **54** | **101** | **4.9** | **21.9** | **31.2%** | **479.7** | **76.5%** |

### Agent Evaluation (`pass@1` on 101 Tasks)

| Model | Harness | Overall | Python | TS | JS | Go | Rust | Mean Tokens (In/Out) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **GPT-6.3-astra** | Codex | **54.5%** | **59.3%** | **41.7%** | 18.2% | **65.5%** | **80.0%** | 3.3M / 16k |
| **GPT-6.2-sol** | Codex | 52.5% | 55.6% | 33.3% | 36.4% | **65.5%** | 70.0% | 3.0M / 25k |
| **Claude-Opus-5.5** | Claude Code | 44.6% | 51.9% | 29.2% | 36.4% | 55.2% | 40.0% | 2.1M / 33k |
| **Gemini-4-Neon** | Antigravity CLI | 42.6% | 29.6% | 33.3% | **63.6%** | 51.7% | 50.0% | 10.6M / 163k |
| **Claude-Sonnet-5.5** | Claude Code | 38.6% | 51.9% | 12.5% | 45.5% | 41.4% | 50.0% | 1.6M / 27k |
| **Qwen4-Max** | Claude Code | 18.8% | 22.2% | 4.2% | 18.2% | 27.6% | 20.0% | 7.6M / 68k |
| **DeepSeek-V4.1-Flash-1017**<sup>†</sup> | Claude Code | 15.8% | 18.5% | 4.2% | 27.3% | 17.2% | 20.0% | 8.7M / 65k |

<sup>†</sup> Also serves as the fixed calibration solver during benchmark construction. Excluding it strengthens the RQ2 unstated-vs-stated miss asymmetry across the other six agents (`20.4%` vs `15.5%`; `76.0%` of missed behaviours vs `70.7%` base rate).

- **Complementarity & Headroom**: Jointly, the seven agents resolve **80/101 tasks (79.2%)**, leaving **21 tasks** unsolved by all seven. Failing runs still pass **79.5%–87.9%** of hidden tests on average (**77.1%** pass ≥ 80% of hidden tests).
- **Unstated Obligations Drive Failures**: Across 436 graded failing runs, agents miss unstated obligations more often than stated ones (**19.9%** vs **15.6%**, accounting for **75.7%** of missed feature behaviours against a **70.9%** base rate), and **53.4%** of failing runs satisfy every explicitly stated requirement while failing solely on unstated obligations.
- **Controlled Disclosure Ablation (30-Task Stratified Subset)**: Appending unstated obligations to the statements under identical `(R, E, H)` lifts **GPT-6.2-sol** by **+23.3 pp** (`50.0% → 73.3%`, McNemar *p* = 0.016) and **Claude-Opus-5.5** by **+36.7 pp** (`36.7% → 73.3%`, *p* = 0.003), resolving **26/30 (86.7%)** jointly.
- **Human Audit Validation (3 Independent Software Engineers)**: Majority vote confirms **96/100 (96.0%)** sampled unstated obligations as derivable and fair (**0%** unfair, Gwet's AC₁ = 0.952) and **26/30 (86.7%)** blinded `unstated-only` failing runs as legitimate agent misses (**0%** majority unfair, AC₁ = 0.793).

<div align="center">
  <img src="assets/outcome_failure_modes.png" alt="Task outcomes and failure-mode composition across seven agents" width="84%"/>
</div>

### Cross-Benchmark Interface Disclosure (Static AST Comparison)

| Benchmark | Construction | Tasks | New-Symbol Tasks | Interface Naming Rate ↓ | Existing-Entry-Only ↑ |
|---|---|---:|---:|---:|---:|
| FEA-Bench Lite | Automated PR | 197 | 56.3% | 100.0% | 52.8% |
| FeatureBench L1 | Code carving | 166 | 35.5%<sup>‡</sup> | 21.3%<sup>‡</sup> | 86.7%<sup>‡</sup> |
| FeatBench v1.0 | Filtered PR | 156 | 0.6% | 100.0% (1/1) | 98.7% |
| DeepSWE | Hand-authored | 113 | 82.3% | 42.6% | 49.6% |
| **SWE-Need-Bench (ours)** | **SWE-Need** | **101** | **81.2%** | **10.6%** | **78.2%** |

<sup>‡</sup> All 166 FeatureBench L1 statements embed explicit path-and-signature blocks; retrospective carving leaves 92.2% of carved symbols mentioned in unmasked files of the base repository.

<div align="center">
  <img src="assets/cross_benchmark.png" alt="Cross-benchmark interface disclosure comparison" width="76%"/>
</div>

---

## Core Prompt Specifications (`prompts/`)

The methodological core of **SWE-Need** lives in `prompts/`, encoding the derivability classification (`statement` / `repo` / `domain`), isolated statement drafting, shortcut resistance, and two-way calibration contracts:

| Prompt File | Stage | Role |
|---|---|---|
| [`prompts/author.md`](prompts/author.md) | Authoring (Session 1) | Constructs the sub-task DAG (`CHAIN.json`), classifies each behaviour's derivation basis, and writes entry-point-anchored hidden tests |
| [`prompts/statement.md`](prompts/statement.md) | Statement Writing (Session 2) | Drafts `problem.md` in an isolated workspace with no access to hidden tests or the reference patch |
| [`prompts/statement_style.md`](prompts/statement_style.md) | Statement Writing | Style and non-leakage rules for natural, requirement-only problem statements |
| [`prompts/derivability.md`](prompts/derivability.md) | Shared Rubric | Five-rule operational rubric separating `statement:`, `repo:`, and `domain:` obligations |
| [`prompts/checks.md`](prompts/checks.md) | Verification | Reference guide to mechanical host gates (DAG shape, prefix builds, ablation, mutation, static fairness) |
| [`prompts/lang_notes.md`](prompts/lang_notes.md) | Language Specifics | Per-language build, test, and entry-point rules for Python, TypeScript, JavaScript, Go, and Rust |
| [`prompts/review.md`](prompts/review.md) | Independent Review | Audits test derivability, prunes derivable clauses, flags uncovered behaviours, and constructs adversarial shortcut patches |
| [`prompts/REVIEWER_BRIEF.md`](prompts/REVIEWER_BRIEF.md) | Independent Review | Concise reviewer contract and JSON verdict schema |
| [`prompts/fairness.md`](prompts/fairness.md) | Two-Way Calibration | Audits calibration solver failures to separate legitimate misses from unfair or over-specified assertions |
| [`prompts/falsepass.md`](prompts/falsepass.md) | Two-Way Calibration | Screens passing solver patches differentially against the reference to catch weak tests |
| [`prompts/newtests_review.md`](prompts/newtests_review.md) | Two-Way Calibration | Audits newly added strengthening tests to verify they stay fair under the locked statement |

---

## Architecture Overview

<div align="center">
  <img src="assets/overview.png" alt="Overview of the SWE-Need three-stage pipeline" width="96%"/>
</div>

Following the three-stage **SWE-Need** pipeline (see [`docs/PIPELINE.md`](docs/PIPELINE.md) for full details):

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
| `prompts/` | All 11 author, statement-writer, and reviewer prompt specifications |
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

## Citation

If you find **SWE-Need** or **SWE-Need-Bench** useful in your research, please cite:

```bibtex
@misc{shang2026sweneed,
  title={Beyond Blueprint Implementation: Benchmarking Coding Agents with Need-Level Task Statements and Tests},
  author={Shang, Xiyue and Xu, Chen and Zeng, Junhao and Jiang, Mingxin and Yu, Kai and Wu, Yijian and Wang, Chong and Peng, Xin},
  year={2026},
  howpublished={CodeWisdom, Fudan University},
  url={https://github.com/FudanSELab/swe-need}
}
```

## License

Code and prompt specifications in this repository are released under the [MIT License](LICENSE). The companion benchmark dataset ([`swe-need/swe-need-bench`](https://huggingface.co/datasets/swe-need/swe-need-bench)) is released under [CC-BY-4.0](https://creativecommons.org/licenses/by/4.0/).
