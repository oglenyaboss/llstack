# UI prototyping and verification

`herdr-delegate` UI playbook. It does not change the Loop, and it never weakens a review gate. This is the Operate 2026 playbook for brownfield B2B/SaaS screens inside an existing app shell. `hd` below is the delegate driver.

Prefer prototyping the **shipping `View`**, not a second copy of it. Render the same `View` in two hosts:

- **Dev-only host** (e.g., `/dev/proto/<slug>` with a state switcher, plus `/dev/ui-kit` importing the real primitives) supplies mock fixtures of the display shape and logs user actions. Never expose dev hosts or demo data in production builds.
- **Production host** maps API/domain data to that same display shape and handles effects from user actions.
- **Seam rule:** the `View` owns rendering and local interaction state only — no fetches or business mappings. Test the API/domain adapter with representative payloads; exercise the `View` with empty, error, loading, and edge-text fixtures.

When shared primitives do not exist yet (or for non-app artifacts such as emails), a **disposable HTML sketch** may settle layout, styles, states, and copy — never logic or data. Import existing project tokens rather than copying them; a scout maps sketch elements to existing primitives (`file:line`) and every demo constant to its real API/DB source, approved deviations are recorded explicitly, and the sketch is retired once the real `View` is accepted.

## Track 1 — uncertain IA: `designer` (proposal-only)

For a new or redesigned screen where layout and interaction are not settled, spawn the pi-only non-builtin `designer` slot (explicit strong `<model>`, `"fallback": []`; see [../SKILL.md](../SKILL.md#configuration)) in a dedicated non-primary git worktree (`hd wt create <name>`; manual `git worktree add` only as a one-line fallback). Worktree exclusivity is enforced within the calling lead's session-scoped run directory.

**IA stop-gate (2 steps).** Step 1: the `designer` renders a rough IA skeleton only — hierarchy, tabs, and main transitions, with no a11y, scroll, or full-field polish — until the owner approves the structure. Step 2: only after the owner approves the structure does the `designer` detail the approved structure. If the structure is rejected twice, stop and align with the owner on structure before iterating further; do not keep detailing a rejected skeleton.

Send a **Design Brief** containing:

- the operator story and the primary decision the screen supports;
- real, sanitized fixtures (representative records, longest names, empty/error states);
- an annotated incumbent reference, when one exists;
- the `DESIGN.md` / primitive paths to build on;
- the supported viewports;
- a narrow `Scope:` on every ask (required), an optional fast `Check:`, and no `Red:`.

The `designer` renders the shipping `View` in the real shell on a dev-only host with full freedom over IA, composition, and density, and may create unexported screen-local candidate primitives inside the candidate screen file. The designer never touches the shared UI kit, shared design tokens, or prod hosts; a needed change there stops the proposal instead (see [../roles/designer.md](../roles/designer.md)).

The output is an owner-reviewable reference that is **never merged** or cherry-picked directly into production. After owner approval, a gated `worker` (or a strong `ui-worker` slot) implements the accepted reference cleanly on the base branch. Promoting any candidate primitive into the shared kit is a separate scoped task with consumer impact checks.

## Track 2 — settled IA: `ui-worker`

When layout and interaction are already settled, use a named strong `ui-worker` slot with `"role": "worker"` and `"fallback": []` under the normal 9-section brief, `Scope`, `Check`, `Red:`, and review gates — no double build, no proposal pass. Regression and contract fixes (lost padding, broken alignment) need no prototype at all.

## `DESIGN.md` contract (Operate)

Keep one concise brownfield `DESIGN.md` that points at the existing tokens and primitives instead of copying token values into tickets. `DESIGN.md` records whichever project-specific visual rules exist (tokens, typography/`tabular-nums`, density, primitive pointers, binding Do's/Don'ts) and leaves open visual choices to the designer's judgment:

- **Type scale + `tabular-nums`:** the type scale in use, with `tabular-nums` for every numeric column, count, price, and timestamp.
- **Density:** the spacing/density scale and the target desktop viewport.
- **Primitive inventory:** path:line pointers to the canonical primitives and tokens to reuse, never restated values.
- **Do's / Don'ts:** the project's binding UI rules (e.g., semantic `Badge` statuses only when action-driving, visible editing affordances, no hover-only controls).

## Verification loop

Fast default: `designer` → **one task-specific browser smoke** → **owner review** → clean gated `worker` implementation. The smoke loads a real failing or representative record in the actual shell at the target desktop viewport, reaches edit via keyboard, changes an allowed field, and captures a screenshot.

Keep the existing checks around that loop:

- **Anti-drift lint:** enforce semantic tokens (no raw colors or ungoverned control radii) on the actual authored style surfaces — including component stylesheets, not just templates — in the project's `Check` / CI. Source lint catches raw literals, not wrong token choices or missing layout properties such as padding; runtime/sidekick checks must cover rendered invariants.
- **Runtime acceptance:** assert observable rendered behavior and applicable edge states in `Acceptance` (e.g., narrow viewport + longest supported name with no horizontal scroll, rendered input inset/padding, keyboard focus visibility, failed load + retry action).
- **Approved reference and shared shell:** compare the integrated result against the owner-approved reference when one exists; multi-screen/shared-shell navigation preserves DOM node identity without remounting; and after validation failure focus moves to the invalid field alongside the visible keyboard focus.
- **Before showing the user:** the sidekick verifies the integrated screen on the stand across applicable desktop and mobile viewports with 3 to 5 representative records (including longest names, empty/error states, and rare states) and reports concrete observations or logs, not "looks good."
- **Optional `style-diff.mjs`:** `node <herdr-delegate skill dir>/experimental/style-diff.mjs <spec.json>` (run from the project directory so Playwright loads from its `node_modules`; run bare for spec format) remains available when comparing two distinct visual references (e.g., an external HTML sketch vs. implementation), not as a `View`-to-itself check. It reports missing named selectors with exit 2, but compares first-match computed styles of named selectors only and cannot detect omitted unnamed elements.
- **TUI:** launch the renderer with fixture state; acceptance is `keys → expected tmux capture-pane -p output`. Before showing the user, the sidekick drives every key path (switching, input, paste, exit, mouse) in tmux on real data and lists what breaks. PNG frames only for colors.

## Optional `ui-critic`

On-demand like `skeptic`: run `ui-critic` only on owner request or after two rejected compositions on the same screen. It is a pi-only read-only non-builtin slot (explicit strong `<model>`, no fallback chain; see [../roles/ui-critic.md](../roles/ui-critic.md)):

- the brief forbids `Check:`, `Scope:`, and `Red:` — evidence paths are inputs to inspect, never an editable Scope;
- no code `claims` check, no autofix, and no PR review credit;
- fail-closed: an empty `OUTPUT_FILE`, a moved `HEAD`, a diff error, or any repo edit makes the pass inconclusive/invalid instead of a pass.

It reports only concrete task failures, one per finding — `Task attempted → State/viewport + capture → Expected vs observed → Concrete fix` — never 0–4 aesthetic scores and never design approval. "No task failures observed on the checked scenarios." is the strongest success sentence available.

## Status

Evolving from the standalone-HTML + `style-diff.mjs` workflow (used on two projects, where `style-diff.mjs` ran rarely) toward the proposal-only `designer` track above plus project CSS lint and sidekick rendered checks. Keep what reduces defects found after "done"; drop what does not. `style-diff.mjs` needs Node and Playwright installed in the project, so it does not run in the offline test suite.
