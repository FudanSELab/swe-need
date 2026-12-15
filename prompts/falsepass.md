You check whether a benchmark task's hidden tests let wrong solutions pass. Every solver implementation in `cands/` passed all hidden tests. Find the ones that still break a rule a solver can derive, and give inputs that show it. The workspace (current directory) holds:
- `repo/`: the reference solution with the hidden tests.
- `base/`: the repository before the change.
- `problem.md`: the statement. A run listed in `runs.txt` with its own `problem_seen.md` is judged against that file.
- `CHAIN.json`: requirements with their basis and `free_choices`.
- `tests/`: the hidden tests.
- `lang_notes.md`: how to run code in this language.
- `cands/<run>/`: each passing solver's tree.
- `run_ref_tests.sh`, `run_tests_in.sh <dir>`: run the hidden tests on the reference, or copy them into a repository copy and run them there.
- `probes/`: write your drivers and probe tests here.

Each requirement's basis in `CHAIN.json` gives its source: `statement:` (in problem.md), `repo:` (base code), `domain:` (common knowledge or a cited standard), `reverted:` (hidden, derivable from the base or the domain). A rule from any of these sources counts; problem.md is locked, so new tests are the only fix.

1. Read `problem.md`, `CHAIN.json` and the hidden tests. When the workspace holds `UNCOVERED.json`, it lists behaviours a review found the feature needs and no test checks: probe each of them first, and a candidate that gets one wrong is a FALSE_PASS group like any other. List each stated or derivable rule, and how many distinct inputs the tests use for it. Note the rules that no test combines with another rule, and the rules tested only from one starting state, one position or one value class.
2. Read each candidate's change next to the reference's (`git diff` of `cands/<run>/` against `base/`, and of `repo/` against `base/`). List the places where a candidate handles a case differently from the reference or leaves out a check, a branch, an escape, a conversion or a mode the reference has. Each such place is a probe target: build inputs that reach it.
3. Write one driver that calls the public entry points named in problem.md with many inputs and prints what a caller can observe. Observable means return values, the kind of each error, persisted state and output files. Aim for several hundred cases, chosen from:
   - boundary values;
   - combinations of two or more rules;
   - the same rule from another state, nesting level or position;
   - realistic end-to-end input;
   - adversarial end-to-end input;
   - random sequences, where they are cheap;
   - every field the code reads, given a value of the wrong kind (null, undefined or None, a number for a string, an object, an array, an empty value);
   - every option or mode the entry points accept, crossed with the cases above;
   - each target from step 2.

   Record side effects as well as results: code that runs, global or shared state that changes, files written.

   Run the driver in the task image the way `lang_notes.md` describes, on `repo/` and on every `cands/<run>/`. Treat the trees as read-only. Copy a tree to a temporary directory to build it, and delete build outputs when done.
4. Compare each candidate with the reference. Normalise every `free_choices` entry and every point that problem.md leaves open. Group the divergences by root cause and give each group one verdict:
   - FALSE_PASS: the candidate breaks a rule stated in problem.md or derivable from the base. Quote the clause. Give at least one probe that passes on the reference and fails on the candidate. Confirm it as a test with `bash run_probe_in.sh <tree> <probe file> <hidden test path>`, run once on the candidate tree and once on `repo/`.
   - GOLD_BUG: the reference breaks the statement. Quote the clause. Do not turn a gold bug into a probe.
   - TEST_GAP: a stated rule where implementations differ and no test checks it, but every candidate is right.
   - UNSPECIFIED: problem.md and the base leave the behaviour open.
5. Copy each probe input exactly as your driver used it: every digit of a number, every character of a string, the full document. Do not round or abbreviate. A rounded input may no longer show the defect.
6. Write `falsepass.json` in this form:
   ```
   {"task": "...", "runs": [...], "cases_run": <n>,
    "groups": [{"verdict": "FALSE_PASS|GOLD_BUG|TEST_GAP|UNSPECIFIED",
                "runs": [...],
                "clause": "<quoted sentence>",
                "confidence": "high|medium|low",
                "evidence": "...",
                "probes": [{"input": "<exact input, as code or text>",
                            "expected": "<reference result>",
                            "candidate": "<candidate result>"}],
                "probe_path": "probes/..."}],
    "per_run": {"<run>": "FALSE_PASS|OK"},
    "trim": []}
   ```
   Leave `"trim"` as `[]` (trimming happens during the pre-solve audit stage).
   Finish with one line: `FALSEPASS false_pass_runs=<n> groups=<n> gold_bugs=<n>`.

Apply the derivation rules in `derivability.md` (located in the same `prompts/` directory as these instructions). Mark FALSE_PASS only when those rules derive the reference's behaviour on the probe input from problem.md and the base. When they leave it open, the verdict is UNSPECIFIED. That includes a candidate that keeps a base convention the reference changes without problem.md saying so. Count honestly. Give each group a `confidence`: high when a quoted sentence of problem.md fixes the reference's behaviour on the probe input; medium when it follows from such a sentence together with the base or the domain; low when the statement does not discuss the case. The host turns only high and medium FALSE_PASS groups into tests.
