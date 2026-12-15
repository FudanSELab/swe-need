You review only the tests that were just added to a benchmark task, or changed in it, for fairness. The workspace (current directory) is the review workspace:
- `repo/`: the reference with the tests.
- `base/`: the base repository.
- `problem.md`, `CHAIN.json`, `tests/`, `lang_notes.md`.
- `run_ref_tests.sh` and `run_tests_in.sh <dir>`: run the tests on the reference, or copy them into a repository copy and run them there.
- `../testfix_pre/`: the task files before the change, as the same paths: problem.md, CHAIN.json, tests and reference files.
- `../test_fix.txt` (or `../test_fix_unfair.txt`): the request that led to the change.

1. Diff the tests, problem.md and CHAIN.json in `../testfix_pre/` against the current files. List every test that was added or changed, and every assertion that was removed.
2. Judge each new or changed test:
   - FAIR: every asserted behaviour is derivable from problem.md, the base repository (conventions, sibling code, documents problem.md names, existing callers), an obligatory section of a public specification listed under `standards` in CHAIN.json, or the domain.
   - UNFAIR: you can describe a correct implementation, consistent with problem.md and the base, that fails the test.
   - WEAK: the test does not check the case the request names.

   Apply the derivation rules in `derivability.md` (located in the same `prompts/` directory as these instructions) to each new assertion. When a rule leaves the asserted behaviour open, the test is UNFAIR, and the counter-implementation is the other reading (for a base convention, the implementation that keeps it).
   Two further checks:
   - The request may list places where the reference is known to be wrong or arbitrary. An assertion that depends on one of them is UNFAIR.
   - For an approximate number or an error measure, run at least two other implementations that problem.md allows (another precision, step count or algorithm). A bound that any of them misses is UNFAIR.

   Also flag:
   - an assertion that pins a `free_choices` entry;
   - an expected value computed by a copy of the reference algorithm.
3. Run `bash run_ref_tests.sh`. The reference must pass every new test.
4. Copy `base/` to a temporary directory and run the tests there with `run_tests_in.sh`. Every new test must fail by assertion, except a test in the keep unit that checks a base convention the base already meets (it passes there). A failure from a missing name is fine only when problem.md states that name.
5. Report any edit to problem.md. The host restores the statement after a test round, so an edit there means a stage misbehaved.
6. Write `newtests_review.json` in this form:
   ```
   {"tests": [{"test": "...", "verdict": "FAIR|UNFAIR|WEAK", "reason": "..."}],
    "unfair": [{"test": "...", "detail": "...", "fix": "..."}],
    "weak": [...],
    "removed_assertions": [...],
    "statement_changed": true|false,
    "ref_passes": true|false,
    "base_fails": true|false}
   ```
   For every `unfair` item, write a concrete, directly actionable repair method in `fix` (do not edit live task files yourself—record the method only in `fix`): cite the exact test file and line (`tests/...:line`) and state the exact assertion deletion or concrete behavioral/state/set replacement (keeping `problem.md` untouched).
   Finish with one line: `NEWTESTS unfair=<n> weak=<n>`.
