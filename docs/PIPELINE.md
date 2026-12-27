# SWE-Need Pipeline Specification

`SWE-Need` transforms merged pull requests across Python, TypeScript, JavaScript, Go, and Rust into need-level repository coding tasks where:
1. Hidden tests anchor on existing repository entry points wherever reachable, leaving newly added internal symbols as free choices (Principle 1: *Entry-point anchoring*).
2. Each task *obligation* is classified by source (`statement`, `repo`, or `domain`) in dependency order so the task statement discloses only what a coding agent cannot derive from the base repository or common knowledge (Principle 2: *Obligation disclosure*).
3. Every task passes automated anchoring, validity, mutation-strength, and fairness perturbation checks, followed by independent derivability review and trial-driven two-way calibration.

*(Note: in the released task metadata, code, and prompt files, paper terms map as: responsibility → `sub-task`, change slice → `unit`, obligation → `requirement`, common knowledge → `domain`, and obligations pruned during review → `reverted`.)*

Task progression is coordinated by `bin/next_step.py` from `<task_dir>/PIPELINE_STATUS.json` and `solves/<task>/`, while automated host stages run through `bin/pipeline.py`.

---

## 1. End-to-End Stages

| Stage | Executor | Inputs → Outputs | Rules & Budgets | Terminal / Next Status |
|---|---|---|---|---|
| **0. Selection & Prep** | `mining/mine_prs.py`, `static/analyze_pr.py`, `static/rank.py`, `env/env.py`, `bin/prep.py` | Merged PR → `UNITS.md`, `STATIC.json`, `ENV.json`, `gold.patch`, `repo/` (base commit) | Offline container build + baseline test validation; static graph ranking prioritizes multi-responsibility PRs reachable from existing entry points | Ready for authoring |
| **1. Two-Session Authoring** | `bin/pipeline.py` (`author` + `statement`) via `bin/author.sh` | Base `repo/` + `UNITS.md` → `CHAIN.json`, `REFERENCE_FIX.json` (optional), hidden tests, `problem.md` | Session 1 (`prompts/author.md`) builds the responsibility DAG (`CHAIN.json`) and tests using `--draft` checks; Session 2 (`prompts/statement.md`) drafts `problem.md` + `STATEMENT_MAP.json` in `stmt_ws/` with no visibility into tests or reference patch; host runs `materialize.py` + `check.py` (up to 2 bounded retries) | `READY_FOR_REVIEW` / `REJECT_AUTHOR` / `REJECT_CHECKS` |
| **1c. Difficulty Probe** *(optional, `PG_PROBE=1`)* | `solve/solve.py` (`run_id=p1`) + false-pass screen | First `READY_FOR_REVIEW` before any audit → `solves/<task>/p1` | Failing `p1` proceeds to review; passing `p1` runs `falsepass.md` screen: confirmed false pass triggers test strengthening (Stages 5–6) before audit, otherwise proceeds to audit | `READY_FOR_REVIEW` |
| **2. Independent Audit & Minimisation** | Reviewer (`prompts/review.md`) on `review_ws` → `bin/pipeline.py --from audit` | `review_ws/` → `review.json` + `shortcut.patch` | Unfair items trigger bounded author repair (up to 3 repair rounds); first zero-unfair review triggers clause pruning (`minimise`, `REMOVE` only) followed by re-review; subsequent re-reviews are scoped to changed tests (`SCOPE.json`) unless statement sentences were removed or >60% of test IDs changed | `READY` / `REJECT_REVIEW` / `REJECT_SHALLOW` / `REJECT_UNFAIR` |
| **3. Calibration Solving** | `solve/solve.py` (network-isolated container + allow-list CONNECT proxy) | Base `repo/` (`git archive HEAD`) + `problem.md` → `solver.patch`, `grade.json` | Runs `PG_N_SOLVES` trial runs (default `1`, 160 turns, 3600 s); grading strips hidden-test paths, overlays hidden tests, retries failed suites once against transient load, and falls back to per-file grading on full-suite timeout | Graded solves |
| **4a. Failing-Run Fairness Audit** | Reviewer (`prompts/fairness.md`) on `fair_ws` → `bin/pipeline.py --from fairness` | `fair_ws/` → `fairness.json` | Each failing assertion is `FAIR`, `UNFAIR`, or `INFRA`. `INFRA` triggers regrade (capped at 4). Confirmed `UNFAIR` failures from a test-strengthening round trigger `--from testrevert` or targeted repair; other `UNFAIR` items trigger `fairfix`, re-review, and fresh solves | `READY_FOR_REVIEW` / current status |
| **4b. Passing-Run False-Pass Screen** | Reviewer (`prompts/falsepass.md`) on `fp_ws` → `bin/pipeline.py --from falsepass` | `fp_ws/` (`cands/`, `probes/`, `run_probe_in.sh`) → `falsepass.json` | Differential probing between candidate patches and reference solution; high/medium-confidence `FALSE_PASS` groups become `test_fix.txt` (reference discrepancies logged as `GOLD_BUG` only) | Stage 5 / current status |
| **5. Test Strengthening** | `bin/pipeline.py --from testfix` | `test_fix.txt` → updated hidden tests | Snapshots `testfix_pre/`, restores any unintended edits to `problem.md`, checks for regressions against baseline | `TESTFIX_REVIEW` |
| **6. New-Tests Review & Regrade** | Reviewer (`prompts/newtests_review.md`) → `bin/pipeline.py --from testreview` | `review_ws/` + `testfix_pre/` → `newtests_review.json` | 1 repair round allowed if unfair, else reverts to `testfix_pre/`; when fair, regrades all solves (`<run>_rgN`) and routes newly failing runs back to Stage 4a | Regraded status |
| **7. Finalization** | `bin/next_step.py` → `bin/pipeline.py --from finalize` | Current-generation graded & audited solves | Requires every current-generation solve to be graded, with all failures audited fair and all passes screened | `ACCEPT_SOLVED` / `ACCEPT_PARTLY_SOLVED_FAIR` / `ACCEPT_UNSOLVED_FAIR` |

---

## 2. Core Design Mechanisms

### Statement Isolation & Statement Locking (`bin/stmtlock.py`, `prompts/statement.md`)
- **Two-session split**: Session 1 (`prompts/author.md`) builds the responsibility DAG (`CHAIN.json`), assigns obligation sources (`statement:` / `repo:` / `domain:`), writes anchored hidden tests, and runs `check --draft`. Session 2 (`prompts/statement.md`) runs in `<task>/stmt_ws/` containing only the base repository and `INPUT.md` (the need, `public` interface facts, and `statement`-placed obligations), producing `problem.md` and `STATEMENT_MAP.json`.
- **Statement lock**: The first version passing host checks saves `problem.locked.md`. Downstream trimming rounds (`minimise`, `fptrim`) may only remove whole sentences or clauses (never dropping negative polarity tokens without their scope) and record deleted text in `statement_ledger.json`. Repair rounds may only restore verbatim ledger entries; all other edits to `problem.md` are reverted automatically by `stmtlock.py`.

### Black-Box Author Sandbox (`bin/isolate.sh`, `bin/kitd.py`, `bin/build_authorkit.sh`)
- `bin/build_authorkit.sh` compiles `bin/`, `env/`, and `static/` into `authorkit/` bytecode and generates `authorkit_client/` wrappers.
- When `PG_ISOLATE=1`, `bin/author.sh` and `bin/resume.sh` launch the authoring agent inside `bubblewrap` (`bin/isolate.sh`), hiding other tasks, solver outputs, and checker source code while mounting `authorkit_client/` over `authorkit/`.
- Tool calls (`materialize`, `check`, `run`, `reffix`) execute on the host via `bin/kitd.py` over a Unix socket (`$W/.kitsock`), restricting path arguments to the active task workspace and private temporary directory.

### Automated Verification Gates (`bin/materialize.py`, `bin/check.py`, `bin/gates.py`, `bin/hollow.py`)
1. **Materialization & DAG shape**: Validates `CHAIN.json` change-slice partition, `>= 150` changed lines and `>= 150` token-density effective lines, bounded reference defect repairs (`REFERENCE_FIX.json` via `bin/reffix.py`), and a connected responsibility DAG of depth `>= 4` (or depth `>= 3` with a join) corroborated by static def-use symbol edges.
2. **Validity & ablation**: Confirms P2P (`KEEP`) tests pass on base, F2P tests fail on base, all tests pass on the reference, prerequisite prefixes build and pass, and ablating or hollowing (`bin/hollow.py` for Go/Rust) each responsibility causes its own tests to fail.
3. **Mutation strength**: Mutates the reference via AST statement deletion and constant-return stubbing, enforcing overall and per-file kill-rate floors while excluding audited `free_choices`.
4. **Anchoring, fairness & anti-leak gates**: Blocks AST calls to unstated patch symbols reachable within bounded hops from base, perturbs unstated prose strings and internal integer constants, and checks statement compliance (`requirements_basis` including verifying `reverted` clauses are removed from `problem.md`, `statement_value_in_base`, `statement_transcription`, `statement_names_few`, `statement_not_restated`, `standards_names`).

### Shared Derivability Rules & Scoped Review (`prompts/derivability.md`, `bin/review_ws.py`)
- All four reviewer roles (`review.md`, `fairness.md`, `falsepass.md`, `newtests_review.md`) apply the shared rules in `prompts/derivability.md` covering identifiers, literals, defaults, interaction points, repository precedent, public standards, and ambiguity.
- `bin/review_ws.py` saves snapshots in `reviewed_last/` and computes `SCOPE.json`/`SCOPE.md` so post-repair re-reviews inspect only newly changed or affected tests unless statement pruning or broad helper changes require a full review.
- `bin/shortcut_gate.py` independently measures the reviewer's `shortcut.patch` on the host against the hidden tests to gate `REJECT_SHALLOW`.

### Network-Isolated Solver & Grading Harness (`solve/solve.py`, `solve/proxy.py`, `solve/inner.sh`)
- `solve.py run` exports only `git archive HEAD` into a fresh container attached to an internal Docker network (`--internal`). The only outbound path is an allow-list HTTPS `CONNECT` proxy (`solve/proxy.py`) permitting `PG_ALLOW` (default `<API_HOST>:443`), verified by an in-container egress probe (`solve/inner.sh`) before the solver starts.
- `solve.py grade` strips any edits to hidden-test paths, test-like files in hidden-test directories, and `.git/`, overlays the hidden tests onto a clean base tree, runs offline (`--network none`), and records per-obligation outcomes (`S*.R*`, `E2E.R*`, `KEEP.R*`).
