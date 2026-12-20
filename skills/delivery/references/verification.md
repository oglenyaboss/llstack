# From change to acceptance

## Check the change

Carry the verified task into the implementation brief. Pass the execution limits to every delegate, including whether probes may write outside the local stand. Check the diff against the authorized paths and each acceptance case against the observed result. A worker's report alone is not proof.

- For migrations and ports, account for every existing case in the new tests.
- At a stateful seam, run a negative or cross-boundary integration test.
- For epics or High changes involving external media, formats or hardware, exercise a real capture, stream or device. Include a safe diagnostic reason on failure.
- For UI, compare the rendered result to the approved reference. Verify applicable viewports, edge states, navigation and focus before showing screenshots. With Herdr use its UI playbook.

## Integrate

Follow the project's review policy (`pr-risk` when installed). Classify the actual diff before review and merge. If the tier exceeds the estimate, stop before review and report the change. Run the full project gate before push. Address findings, then verify the final revision. Never downgrade a gate for convenience.

For an approved non-epic batch, use the repo's batching script when present and let the owner approve or trim its output. Keep one commit per issue in one PR. Review each commit and their seams; apply the highest tier once. Remove a failing item from the batch and mark it `rework` rather than weakening a check.

State the outcome, risk and matching paths, required evidence and rollback for High changes. Use `Closes #N` for tasks targeting the default branch. For non-default targets, close landed tasks manually after merge with the result and verification. Use only `Refs #N` for the parent.

If hosted CI is unavailable due to billing or quota, the exact local equivalent on the final SHA can substitute only for a non-release PR on an unprotected, known non-deploying branch. Record the block and evidence. Otherwise follow the normal gates. Live production, including auto-deploy on merge, requires explicit permission for the exact revision. After a High deployment run the configured first-hour watch and keep rollback ready.

## Verify on the assembled build

For an epic with more than two implementation children, run the terminal Acceptance / Holdout task once after review fixes. Use a fresh observer (Herdr: observe-only sidekick), never the author. Pass the reserved input privately. No fixes or snapshot updates by the observer. After a correction, a fresh observer repeats only the affected cases against the new build.

For smaller epics, batches, UI and High changes without automated e2e, run a live local or preview check. Use the actual interface, not a simulation of its output. Routine backend subtasks with passing checks, integration tests and review need no duplicate stand check.

Record each agreed scenario including the false success in the parent's Acceptance Pack or a closing comment:

| Scenario | Build SHA and surface | Expected vs actual | pass / fail / blocked | Evidence |
|---|---|---|---|---|

An unavailable check is blocked. A broken outcome is a failure even after a successful merge. Correct it within scope or escalate the remaining gap. A post-merge defect reopens the task or gets a `rework` follow-up. Identify where it escaped and fix that source.

## Report only what happened

Distinguish verified changes, merged commits, deployed builds and accepted outcomes. Give the owner a short product changelog, including what was deferred. Keep the parent open until integration and final acceptance. Record owner acceptance in a comment describing what was checked. Close on evidence alone only with explicit delegation and every mandatory row passing. A failed or blocked row keeps the epic open.
