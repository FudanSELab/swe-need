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

The following example illustrates the intended style and abstraction level. Its audio-specific facts apply only to that case; derive all facts and requirements of a new case from its own evidence. Do not copy the example's domain, values or constraints into unrelated tasks.

### Karaoke (ear-return) sample: fix volume slider range

The Audio sample's karaoke (ear-return, 耳返) page demonstrates real-time in-ear monitoring, where audio picked up by the microphone is played back through the user's earphones. The page provides a volume slider whose value is passed to the audio loopback as the ear-return volume, and the loopback volume is defined over the range 0–1. Currently the slider is configured as though the volume ranged from 0–100, so normal slider interaction can produce values outside the range accepted by the loopback.

Fix the ear-return volume control so that the slider uses the same range as the loopback: 0 to 1, with a minimum of 0 and increments of 0.1.

Slider gestures must map naturally across the full range. Moving the thumb between the two ends of the track must produce the corresponding intermediate volume rather than leaving the value pinned at either end, and values produced through interaction must stay within the valid range and follow the 0.1 increments.

The volume shown and stored by the page must keep reflecting the user's most recent slider selection when other page state changes, such as changes to the loopback status.

The rest of the karaoke page must keep working as it does today, including its existing loopback controls, status reporting, and navigation. The page must stay usable when the volume is adjusted before the loopback has been initialized.
