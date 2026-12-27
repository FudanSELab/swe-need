# Public problem writing reference

Do not put test content into the problem statement. This includes paraphrased test cases and assertion-by-assertion checklists, even when test identifiers are removed. Describe the general user-visible behavior that motivates the checks; retain concrete values only when they are part of the actual product requirement. Keep test inputs, chosen sample points, action sequences used for verification, measurement tolerances, internal component properties and the expected outputs of individual cases in private test/evidence artifacts; the names, codes, string values and result shapes the contract defines are stated (checks.md). Requirements-to-test alignment belongs in the internal mapping. Use concise preservation prose for existing behavior. Preserve the behavioral detail and edge cases a solver cannot derive from the base, the domain or the rest of the statement.


## Layout and mood

The statement is a normative request, in the register of DeepSWE issues.

1. First paragraph: the product context in plain present tense ("The player library is consumed by the TV app"), and the gap in one sentence that starts with "Currently". Facts about code that already exists carry "already" or "existing". This paragraph holds no requirement.
2. Second paragraph: the request as an imperative sentence ("Add …", "Implement …", "Fix …", "Make …") that names every new public function or class a caller uses, each in backticks. It gives no file, directory or module path; a module path appears only for a new module that a caller imports by that path.
3. Every behaviour the statement gives (the requirements a solver must be told; the ones the base or the domain fixes stay out) is a sentence whose subject is the code or the actor and whose verb is "must" or "must not": "`compact()` must remove every entry left in the temporary folder." "Adding an item must be refused once the order has been closed or cancelled."
4. Definitions, vocabularies, formats and lists of values stay in plain present tense: "A valid status code is one of …".
5. "May" marks a real freedom of the implementer. "Should", "shall", "is expected to" and "please" do not appear.
6. The behaviour that stays as it is: "… must keep working as it does today" or "must stay unchanged", once, at feature level.
7. Paragraphs are prose. A list appears only where the content enumerates: a numbered list only for an order a caller observes (which case wins, which output comes first), a bulleted list for parallel cases or values, with a lead-in sentence and a blank line before and after.


## Evidence provenance and abstraction

The public request states the central changed behavior. Exact product values belong in public prose when the source report, established base API, or public project documentation makes them part of the request. A scoped gold patch alone proves that a capability is implementable; it does not publish every new symbol, branch, constant, supported-value table, or reference choice. A generated test plan does not create public requirements. Keep chosen negative-control categories, boundary samples, assertion partitions, and P2P regression inventories private unless the original report or central changed behavior independently makes one essential to understanding the task. Express existing-behavior preservation once at the feature level. Do not enumerate unchanged sibling helpers, controls, mappings, routes, or formatting functions because private checks exercise them.

When the source report is sparse or empty, reconstruct only the coherent user-facing capability demonstrated by the scoped production change. Keep representative examples only when they clarify the symptom; publish a complete reference lookup table only when the tests check its values, and name a newly introduced callable only when the tests call it (author.md step 8). If private checks require reference choices the feature does not need, route them to test revision so reasonable implementations of the public capability can pass; a value the feature needs is a requirement and is stated. Do not turn every branch of the reference implementation or every verifier assertion into public prose. State a mechanism as its observable contract (what a caller passes, gets back or sees refused, and which case wins over another) and leave its internal steps, helpers and the files that hold them to the solver, who finds where the feature belongs from the base. The private requirements field may retain traceability detail; the solver-visible problem_statement must remain a natural maintainer request.

The following example illustrates the intended style and abstraction level. Its domain-specific facts apply only to that case; derive all facts and obligations of a new task from its own evidence. Do not copy the example's domain, values or constraints into unrelated tasks.

### Keep the key insertion order of JSON and YAML documents

Dasel parses JSON, YAML, and TOML documents into `Value` trees that its selectors and mutations traverse before the result is written in the caller's chosen format, and it already supports property selection and the `all` selector. Currently, JSON and YAML mappings are decoded into unordered maps, so the key insertion order of a parsed document is lost to its selectors and to the bytes written back, and a YAML write ignores an integer indent option.

Implement ordered maps so that dasel keeps the key insertion order of parsed JSON and YAML documents through its selectors and writes it back, following the standard JSON number grammar, while TOML keeps its current content-preserving behaviour. The scalar text an empty or null value is written as in JSON and YAML output is `null`.

YAML writing that is given an integer indent option must indent nested mappings by that many spaces.

Setting an existing property must replace its value without moving its key, and setting a new property must add the key after the keys already present.

All other existing behaviour must keep working as it does today.
