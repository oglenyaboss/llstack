# UI prototyping and verification (experimental reference)

Experimental add-on to `herdr-delegate`. Off by default: it does not change the Loop, and it never weakens a review gate. `hd` below is the delegate driver.

Prefer prototyping the **shipping `View`**, not a second copy of it. When shared UI primitives already exist, render the same `View` component in two hosts:

- **Dev-only host** (e.g., `/dev/proto/<slug>` with a state switcher, plus `/dev/ui-kit` importing the real primitives) supplies mock fixtures of the display shape and logs user actions. Never expose dev hosts or demo data in production builds.
- **Production host** maps API/domain data to that same display shape and handles effects from user actions.
- **Seam rule:** the `View` owns rendering and local interaction state only — no fetches or business mappings. Test the API/domain adapter with representative payloads; exercise the `View` with empty, error, loading, and edge-text fixtures.

When primitives do not exist yet (or for non-app artifacts such as emails), a **disposable HTML sketch** may settle layout, styles, states, and copy — never logic or data:

- Import existing project tokens rather than copying them. Before approval, a scout maps sketch elements to existing primitives (`file:line`); every mismatch goes to the user.
- In the brief, map each sketch element to its target primitive/component and every demo constant, lookup table, or sample value to its real API/DB source (never ported from the sketch). Record approved deviations explicitly, then retire the sketch once the real `View` is accepted.

**Checks and verification:**

- **Anti-drift lint:** enforce semantic tokens (no raw colors or ungoverned control radii) on the actual authored style surfaces — including component stylesheets, not just templates — in the project's `Check` / CI.
- **Runtime acceptance:** assert observable rendered behavior and applicable edge states in `Acceptance` (e.g., narrow viewport + longest supported name with no horizontal scroll, rendered input inset/padding, keyboard focus visibility, failed load + retry action). Fix tickets for regressions need no new prototype route.
- **Before showing the user:** the sidekick verifies the integrated screen on the stand across applicable desktop and mobile viewports with 3 to 5 representative records (including longest names, empty/error states, and rare states) and reports concrete observations or logs, not "looks good."
- **Optional `style-diff.mjs`:** `node style-diff.mjs <spec.json>` (loads Playwright from the project's `node_modules`; run bare for spec format) remains available when comparing two distinct visual references (e.g., an external HTML sketch vs. implementation), not as a `View`-to-itself check.
- **TUI:** launch the renderer with fixture state; acceptance is `keys → expected tmux capture-pane -p output`. Before showing the user, the sidekick drives every key path (switching, input, paste, exit, mouse) in tmux on real data and lists what breaks. PNG frames only for colors.

## Status

Experimental. Evolving from the standalone-HTML + `style-diff.mjs` workflow (used on two projects, where `style-diff.mjs` ran rarely) toward one shipping `View` across dev/production hosts plus project CSS lint and sidekick rendered checks. Keep what reduces defects found after "done"; drop what does not. `style-diff.mjs` needs Node and Playwright installed in the project, so it does not run in the offline test suite.

## Limits

Source lint catches raw literals, not wrong token choices or missing layout properties such as padding; runtime/sidekick checks must cover rendered invariants. `style-diff.mjs` compares first-match computed styles of named elements only and does not detect missing elements.
