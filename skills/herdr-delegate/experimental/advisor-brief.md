Goal: <verbatim user intent; paste the user's words, not a paraphrase>

Constraints & non-goals: <deadlines, invariants, and what is explicitly out>

Context: <why this decision matters now; the risk tier and the cost of being wrong>
- Verified evidence: <scout/researcher payload paths, quoted conclusions that held at HEAD>
- Prior attempts: <worker rounds and the assumption they both depended on, if any>

Inspect:
- <key files and symbols, as `path:line` or paths from a verified scout payload>
- <AGENTS.md, docs/adr/*, .github/risk-tiers.yml when relevant>

Fork: <the unresolved choice, and what changes depending on the answer>

Option 0: <what you would otherwise put in the spec or brief; `none` if there is no draft>

Requirements:
R1. Verify each decision-changing code premise and cite it on its own line as `` `path:line` — `quoted code` ``; mark predictions as predictions.
R2. Compare two or three options that differ in seam, ownership, data model, or mechanism, or write `One clear path` after comparing against doing nothing and reusing the existing mechanism. Classify each as two-way or one-way and name the upgrade path when choosing a leaner option.
R3. Recommend one option with its falsification or switch condition, and list owner decisions separately.
R4. Paths under Inspect are for reading only. Do not add a writable `Scope:` line or a `Check:` field: this is not an implementation brief, and inspection paths never grant edit approval.

Follow [../roles/advisor.md](../roles/advisor.md) for the payload and the STATUS rules. Write only OUTPUT_FILE.
