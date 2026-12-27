# Language notes, one section per language (author.sh pastes the matching section at the end of author.md)

## go
- Layout: one external test package per test unit, each in its own directory so they compile independently: `benchmark/s1/s1_test.go` (`package s1_test`), ..., `benchmark/e2e/e2e_test.go`, `benchmark/keep/keep_test.go`; each imports the module's packages by import path. Run: `go test -json ./benchmark/...`.
- Titles: one top-level `func TestS1(t *testing.T)` per unit with subtests whose names start with the ids: `t.Run("[S1.R1] compiles a view with a header", func(t *testing.T) {...})`.
- Base: a test unit that calls a new API the base lacks does not compile on the base; that counts as failing only when every missing name is a new public function or type named in backticks in problem.md. The keep unit compiles and passes on the base.
- Signatures: a Go test compiles only against one exact signature, so every new function or method a test calls is a public entry problem.md must name: drive the behaviour from functions the base already has wherever a caller in the base reaches it (step 4, new_entries_needed), and call a new function only where none does; for each new entry the tests still call, problem.md gives its full signature (parameter types, including channel direction and pointer or value receivers, and every result), for example "`Encode(idx *idxfile.MemoryIndex) error`"; tests call methods directly instead of assigning them to typed variables or fields.
- Failures: inject a write failure with a writer whose every `Write` fails (the number and size of writes is the implementation's choice), and compare errors with `errors.Is` only against error values problem.md names; otherwise assert that an error is returned.
- Equivalents of the JavaScript constructs in the instructions: an absent result is checked as nil or empty (`len(x) == 0`) unless problem.md names which one in backticks; a fresh start is a new value built in each subtest (package-level state is reset only through what the package exposes); a time limit is `select` on the result channel and `time.After`; a method is called on its receiver by the name problem.md gives.
- Running: `{POLYGLOT}/run .. <dir>` runs the tests in the task's environment on a copy of the repository (`.` for the current tree, or a copy such as `cp -r . /tmp/x` with production code edited) and prints each test with its failure message and the production build verdict.

## rust
- Layout: integration tests, one crate per test unit: `tests/bench_s1.rs`, ..., `tests/bench_e2e.rs`, `tests/bench_keep.rs`, each using the crate's public API. Run: `cargo test --test bench_s1` (the host runs each crate, and declares the `bench_*` test targets itself when Cargo.toml sets `autotests = false`, so Cargo.toml stays as the base has it).
- Titles: `#[test] fn s1_r1_compiles_a_view_with_a_header()`; every test function name starts with its requirement id in lower case with underscores.
- Base: a crate that calls a new API the base lacks does not compile on the base; that counts as failing only when every missing name is a new public item named in backticks in problem.md. `bench_keep` compiles and passes on the base.
- Equivalents of the JavaScript constructs in the instructions: an absent result is `None` or an empty collection as problem.md says (check `is_none()` only when problem.md names `None` in backticks); a refusal is the returned `Err`/`None`, not a panic, unless problem.md says the function panics; every test builds its own values.
- Compile coupling: the host builds prefix and removal variants with automatic stubs; a function that stops compiling because a missing sub-task would have adapted it (match arms over a changed enum, struct literals, changed signatures) becomes `unimplemented!()` in that variant, so compile coupling alone is no reason to merge sub-tasks.
- Running: `{POLYGLOT}/run .. <dir>` runs the tests in the task's environment on a copy of the repository (`.` for the current tree, or a copy such as `cp -r . /tmp/x` with production code edited) and prints each test with its failure message and the production build verdict.

## python
- Layout: `tests/benchmark/test_s1.py`, ..., `test_e2e.py`, `test_keep.py`, run with pytest.
- Titles: `def test_S1_R1_compiles_a_view_with_a_header():`; every test function name starts with its requirement id with the dot written as an underscore.
- Loading: import new names inside the test (`mod = importlib.import_module("pkg.mod")`; `fn = getattr(mod, "name", None)`; `assert fn is not None`) so the base fails by assertion, not by a collection error.
- Equivalents of the JavaScript constructs in the instructions: `== null` is `is None` only when problem.md names `None` in backticks (otherwise accept `None` and an empty value alike when the statement leaves it open); a fresh start reloads module-level state (`importlib.reload`) or builds new objects per test; a time limit wraps awaited solver code in `asyncio.wait_for`; a method is looked up on the class and on an instance alike (`getattr`) and called by the name problem.md gives.
- Running: `{POLYGLOT}/run .. <dir>` runs the tests in the task's environment on a copy of the repository (`.` for the current tree, or a copy such as `cp -r . /tmp/x` with production code edited) and prints each test with its failure message and the production build verdict.

## typescript
- Layout: `tests/benchmark/s1.test.ts`, ..., `e2e.test.ts`, `keep.test.ts`, using the repository's own test runner (vitest or jest, as its config shows).
- Titles: test titles start with the ids in brackets: `test('[S1.R1] compiles a view with a header', ...)`.
- Loading: import modules through a namespace import read as optional (`const m: any = await import('../../src/x')`), so the base fails by assertion and type errors in the tests never decide a run.
- The JavaScript constructs in the instructions apply as written (with `vi.resetModules()` or `jest.resetModules()` for a fresh module state).
- Running: `{POLYGLOT}/run .. <dir>` runs the tests in the task's environment on a copy of the repository (`.` for the current tree, or a copy such as `cp -r . /tmp/x` with production code edited) and prints each test with its failure message and the production build verdict.

## javascript
- Layout and titles as for typescript, with `.test.js` / `.test.mjs` files and the repository's own runner (for `node:test` suites, files the repository's test glob picks up).
- Loading: modules load through a helper such as `function load(p) { try { return require(p); } catch (e) { return {}; } }`, so the base fails by assertion.
- The JavaScript constructs in the instructions apply as written.
- Running: `{POLYGLOT}/run .. <dir>` runs the tests in the task's environment on a copy of the repository (`.` for the current tree, or a copy such as `cp -r . /tmp/x` with production code edited) and prints each test with its failure message and the production build verdict.
