```text
 ██╗     ██╗     ███████╗████████╗ █████╗  ██████╗██╗  ██╗
 ██║     ██║     ██╔════╝╚══██╔══╝██╔══██╗██╔════╝██║ ██╔╝
 ██║     ██║     ███████╗   ██║   ███████║██║     █████╔╝
 ██║     ██║     ╚════██║   ██║   ██╔══██║██║     ██╔═██╗
 ███████╗███████╗███████║   ██║   ██║  ██║╚██████╗██║  ██╗
 ╚══════╝╚══════╝╚══════╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝
```

**How I raise the level of abstraction when coding with agents.** I own the specs, product decisions, acceptance and retrospectives. A strong model leads and verifies, cheap models write the code, and every step checks the previous one before it moves on.

This started from a budget and rate-limit problem. I work on several projects at once and burn a lot of tokens, so running a frontier model on every edit eats through subscription limits fast. Sending implementation work to cheap models keeps the strong model for planning, review and hard calls. That exposed the real problem: cheap models guess, skip edge cases, and report "done" when tests do not even exercise the change. Everything here grew out of catching those failures automatically while keeping control in my hands.

This is a personal shelf of practices, not a hands-off "software factory" or a product. Each part works on its own: `herdr-delegate` works in [Herdr](https://herdr.dev) (v1 or v2) or standalone with an explicit `HD_SESSION`, and the rest works in pi, Claude Code or Codex as is. Take all of it, or steal one idea.

## The idea

Agents produce claims. An issue says something is broken. A worker says it is done. A PR says it is safe to merge. Each of these can be wrong, and with agents they often are.

So every step in llstack treats the output of the step before it as a claim and checks it:

| Claim | Who checks it, and how |
|---|---|
| "This issue is ready" | Facts are checked against the code at a pinned commit, the owner's decision is quoted, a skeptic tries to break the spec when the owner asks |
| "This set of issues can run in parallel" | The epic gets a dependency graph with waves; siblings in a wave share no files, as do disjoint slices of one issue |
| "Done" | `hd` runs the Check, reverts the implementation to prove the tests fail without it, and flags files outside Scope |
| "Safe to merge" | A script maps the diff onto a risk table; the tier sets reviewers, evidence and owner sign-off |
| "Shipped" | A merged PR closes its issues; deployed and owner-accepted are separate, later events |

And when something still slips through, the question is which step should have caught it.

## In numbers

<!-- journal-stats:start -->
`hd` writes one line per task to a local journal. From 9 November to 6 December 2026:

- **1478** delegated tasks: 747 to workers, 296 to scouts, 197 to reviewers, 143 to the sidekick, 95 to researchers, 0 to advisors.
- **78%** ran on cheap models. Strong models ran the rest, including 137 worker tasks, 163 reviews, and 0 advisor consults.
- Tasks sent back at least once: **140** of 1121 with auto-return data (12%). By role: worker 55, scout 73, reviewer 9, sidekick 3. Causes: unknown 140.
- Decision requests: **129**. By role: worker 85, scout 27, reviewer 2, sidekick 12, researcher 3.
- In **60** of 630 tasks with a Scope, `hd` flagged files changed outside it. Some were my own parallel edits: `hd` sees what changed, not who changed it.
<!-- journal-stats:end -->

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/pipeline-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/pipeline-light.svg">
  <img alt="llstack pipeline: Plan, Run, Ship" src="docs/assets/pipeline-light.svg">
</picture>

## Plan: an issue is a claim

I use three skills in separate sessions. The GitHub issue carries the decision across sessions. For example:

| Request | Skill | Where it stops |
|---|---|---|
| “Help users get back in without calling support. Is a reset email enough?” | [discovery](skills/discovery/SKILL.md) | Show what the email leaves unsolved. Record the owner's choice against a specific revision. |
| “Prepare the epic from #42” | [planning](skills/planning/SKILL.md) | Map every agreed outcome to work and a check. Save the graph without starting implementation. |
| “Implement #42” | [delivery](skills/delivery/SKILL.md) | If the owner chose full recovery, verify an actual sign-in, even when every PR is green. |

To just record a bug, use planning's capture step. An obvious fix goes straight to implementation.

Labels say what they assert, and also what they do not:

| Label | Asserts | Does not assert |
|---|---|---|
| `needs-triage` | Someone captured it | That any claim in it is true |
| `needs-info` | It waits on a decision, or a fact failed a check | That the rest of the body is right |
| `ready-for-planning` | The owner approved a specific revision of the product spec on this epic parent | That planning has started, or that anything is executable |
| `ready-for-delivery` | Slicing, dependencies and coverage are verified on this epic parent | That delivery has started, or that the parent may be queued or assigned |
| `ready-for-agent` | Facts hold at the recorded commit, acceptance is written, the decision is recorded, risk is estimated, for this executable leaf or single task | Permission to push, merge or deploy |

Changing a label never starts a session. Only executable tasks enter the work queue. Existing ready issues and epics need no new registration.

A ready issue carries the brief in its body. Every fact has a `path:line` at a pinned SHA, and the owner's answer is copied word for word:

```text
Context:
- checked at `a1b2c3d`
- upload retries are hardcoded to 1 → `internal/upload/client.go:88`
Decisions:
- Owner: "3 retries, exponential, never retry on 4xx"
Acceptance:
- Seam: Client.Upload
- R1: server returns 503, 503, 200 → one successful upload, 3 requests
- Trap: server returns 400 → error after 1 request
Scope: `internal/upload/client.go` `internal/upload/client_test.go`
Check: `go test ./internal/upload/...`
```

Only when the owner explicitly asks, a **skeptic** on a strong model reads the drafts fresh before `ready-for-agent` and tries to disprove them: facts that contradict the code, hidden owner decisions, acceptance cases that allow a fake pass, a wrong risk tier. A set of issues gets one pass, which also catches seams between tickets. No tier requires it by default.

When the code under an issue's Scope has not changed since its `BASE_SHA`, the facts still hold. The issue goes straight to a worker with no recon.

### Epics become a graph

An epic with more than two implementation children (>2 implementation children) is split into waves, and its container issue keeps the graph next to the native GitHub `blocked_by` links:

```text
Wave 0 (serial): shared contract, schema, hotspots + live-surface pre-flight
  ├── Leaf A (worktree 1) ──┐
  ├── Leaf B (worktree 2) ──┼──▶ Seam owner (serial, end-to-end tests) ──▶ Acceptance / Holdout (terminal, observe-only)
  └── Leaf C (worktree 3) ──┘
```

Wave 0 lands the shared types and touchy files first and runs the live-surface pre-flight proving the capability acceptance needs, so the leaves build on a fixed contract. Leaves in one wave never share a file in Scope, and each runs in its own `hd` worktree. One last issue owns the seams and tests them end to end, and the terminal `Acceptance / Holdout` child after the seam owner verifies the assembled build once on the live surface. When requested, the skeptic checks the graph too: overlapping Scope, a missing live-surface pre-flight, a missing seam owner or terminal `Acceptance / Holdout` child, drift between the diagram and `blocked_by`.

> [!NOTE]
> Parallelism is the default with no fixed cap: every disjoint ready issue and every disjoint non-trivial slice of one issue with a fixed contract and non-overlapping Scope runs at once via `hd wt` + direct `hd wait --any`. Serialize only by explicit exception — overlapping Scope or a shared hotspot, `blocked_by`, an `xs` edit, a tightly coupled module, or an explicit owner request — and even then pipeline `scout`/brief prep for the next task alongside review/gates of the current PR.

## Run: "done" is a claim

[brief](skills/brief/SKILL.md) turns a ready issue into a task a cheap model can finish without guessing. [herdr-delegate](skills/herdr-delegate/SKILL.md) runs it: one strong model leads, workers, scouts and reviewers run as headless `pi --mode rpc` workers under [Herdr](https://herdr.dev), and `hd` is the CLI between them.

I talk to the lead; the lead runs `hd` to spawn headless pi workers under [Herdr](https://herdr.dev) and send them briefs. When a worker reports done, `hd` appends what it measured itself and hands that back to the lead:

```text
STATUS: done
SUMMARY: retry with backoff in Client.Upload, tests in client_test.go

--- check: go test ./internal/upload/...
exit=0
ok   example.com/app/internal/upload  0.412s
--- red: Check exit=1 with 1 implementation files at the ask's start
--- scope: 2 changed, 0 outside Scope
```

`red` means the new tests fail with the implementation reverted, so they test something. `scope` means the worker stayed inside the files the brief named. A worker's `Check:` is a fast targeted command (10–30 s) plus `Red:` on the new acceptance test; heavy full-suite, integration and build gates run once via `sk` before the PR, and the lead confirms every file authorized for edits is listed in `Scope:` before sending the brief. If a gate fails while the worker claims done, `hd` sends the task back on its own, up to two rounds. Only then does the lead read `hd diff`.

## Ship: review as deep as the risk

[pr-risk](skills/pr-risk/SKILL.md). A script maps the diff onto `.github/risk-tiers.yml`:

```text
$ python3 skills/pr-risk/scripts/risk.py --base origin/main
high
high: skills/herdr-delegate/hdlib/ask.py, skills/pr-risk/scripts/risk.py
medium: skills/herdr-delegate/tests/test_hdlib_gates.py
```

| | Low | Medium | High |
|---|---|---|---|
| Review | none | one reviewer | one strong reviewer |
| Evidence in the PR | none | test output or a screenshot | test output, a screenshot and a rollback |
| e2e before merge | none | none | the affected specs |
| The owner | nothing — the lead merges, issues close on merge | autonomous after review on non-deploying branches; "ok" on exact commit if live auto-deploy or requested | autonomous after strong review, stand acceptance before deploy |

Merging into a branch that auto-deploys to live production requires explicit owner confirmation on the exact commit for every tier; see [review-policy.md](skills/pr-risk/references/review-policy.md). The tier can go up, never down. The risk table itself is High, so a change to it cannot lower its own tier. Reviewers get a budgeted review pack instead of the whole repo.

## Close: four events, not one

| Event | Proves |
|---|---|
| Worker done | The code was written and the Check passed |
| PR merged | The gate for its tier passed; its issues close |
| Deployed | The artifact runs somewhere |
| Owner accepted | The behavior is right where the owner uses it |

A merged PR closes its issues; owner acceptance is a later, separate event. Anything redone after merge gets a `rework` label and one question: which layer should have caught it? Capture, readiness, the run, review, or a decision nobody wrote down. A finding caught twice becomes a check.

## What's inside

| Part | What it does | Needs |
|---|---|---|
| [discovery](skills/discovery/SKILL.md) | Investigate an idea and agree on a product outcome | any agent, `gh` for issue handoff |
| [planning](skills/planning/SKILL.md) | Capture, triage, issue readiness and epic planning | any agent, `gh` |
| [delivery](skills/delivery/SKILL.md) | Implement authorized work and verify the assembled result | any agent, `gh` |
| [brief](skills/brief/SKILL.md) | A standalone task for an executor, and how to verify the result against it | any agent |
| [herdr-delegate](skills/herdr-delegate/SKILL.md) | Lead mode and the `hd` CLI: headless pi agents, gates, journal, worktrees | pi (`HC_TERMINAL_ID` / `HERDR_ENV=1` in [Herdr](https://herdr.dev), or explicit `HD_SESSION`) |
| [pr-risk](skills/pr-risk/SKILL.md) | Risk tier from the diff, review depth and merge gates, review packs | any agent |
| [retro](skills/retro/SKILL.md) | Session retrospectives with a persistent outcome log, a portable `collect.py` telemetry collector, and a systemic `/retro --week` mode | any agent |
| [unslop](skills/unslop/SKILL.md) | Removes AI writing tells from outward-facing prose | any agent |
| [github-projects-api](skills/github-projects-api/SKILL.md) | GitHub Projects v2 through `gh`, with the API limits I ran into | any agent |
| [rules/AGENTS.md](rules/AGENTS.md) | My global rules: look for an existing solution first, change only what the task needs, prove the result, ask before anything irreversible | any agent |
| [goal.ts](harnesses/pi/extensions/goal.ts) | [`/goal`](harnesses/pi/INSTALL.md#session-goals) keeps an explicit objective across compaction and gives the lead another turn when it stops early | pi |
| [harnesses/pi/extensions](harnesses/pi/extensions) | Model-specific guidance ([astra-guidance.ts](harnesses/pi/extensions/astra-guidance.ts), [sol-guidance.ts](harnesses/pi/extensions/sol-guidance.ts)) that fixes GPT quirks: stopping halfway, asking unnecessary questions, hiding gaps, plus [herdr-on-compact.ts](harnesses/pi/extensions/herdr-on-compact.ts) which restores the Herdr lead protocol and live roster after compaction | pi |

Experimental pieces live under `experimental/` folders while I test them in daily work, such as [context-prune.ts](harnesses/pi/experimental/context-prune.ts) for checkpoint-based context management in pi: a structured handoff becomes a native compaction entry at turn end.

<details>
<summary><strong>Words I use (glossary)</strong></summary>

| Word | Meaning |
|---|---|
| owner | The person who makes product decisions and accepts the result. Me, on my projects. |
| lead | The strong model I talk to. It plans, writes briefs and reads diffs. It rarely writes code. |
| worker | A fresh cheap-model agent that implements one brief. |
| scout | A read-only agent that maps code and returns `path:line` facts. |
| skeptic | A fresh strong-model agent that tries to disprove a spec before it is ready. |
| advisor | An experimental read-only agent that compares options at an unresolved fork before the spec or brief is written. |
| designer | A pi-only agent that proposes a UI screen in an isolated worktree for owner review; its diff is never merged directly. |
| ui-critic | A pi-only read-only agent that attempts UI tasks on the rendered screen and reports only concrete task failures; never approval or review credit. |
| sidekick | A long-lived agent that runs tests, builds and stands, and reports a few numbers and a log path. |
| brief | The task text: requirements, Scope, traps, acceptance cases and a Check command. |
| Scope | The files a brief allows the executor to change. |
| Check | A shell command whose exit code decides whether the task passed. |
| BASE_SHA | The commit an issue's facts were checked against. |
| frontier | Ready issues that nothing blocks: the honest answer to "what can start now". |

</details>

## Install

Paste this into pi, Claude Code or Codex:

```text
Read https://raw.githubusercontent.com/oglenyaboss/llstack/main/INSTALL.md and set me up.
```

The agent checks what you have, asks which parts and harnesses you want and shows every change before making it. It clones this repo and links the skills into your harness, so `git pull` updates them. Linux and macOS; on Windows, use WSL.

By hand: clone the repo, link `skills/<name>` into `~/.agents/skills/` (or your harness's skills directory) and follow [INSTALL.md](INSTALL.md).

Harness-specific packages, extensions and configs live under `harnesses/`: [pi](harnesses/pi/INSTALL.md), [Claude Code](harnesses/claude-code/INSTALL.md), [Codex](harnesses/codex/INSTALL.md). [INSTALL.md](INSTALL.md) also offers the upstream skills I use daily: [mattpocock/skills](https://github.com/mattpocock/skills) (MIT) and `frontend-design` from [anthropics/skills](https://github.com/anthropics/skills) (Apache 2.0).

## Tests

```sh
just check
```

`just check` runs Python formatting, lint, strict type checking and tests, plus the Pi extension tests with Bun. Run `just pi-test` for Pi alone. CI runs Python 3.9 and 3.13 on Linux and macOS, and Bun on Linux.

`hd` uses only the Python standard library at runtime. Its tests use fake `pi` and `sheprd` shims in `skills/herdr-delegate/tests/pyfake/` and need no Herdr, model or network.

## Credits

The triage roles and the explore-then-confirm setup come from [Matt Pocock's skills](https://github.com/mattpocock/skills). The worker, scout and researcher prompts started from [Nico Bailon's pi-subagents](https://github.com/nicobailon/pi-subagents). `ponytail:` comments follow [ponytail](https://github.com/DietrichGebert/ponytail). Details and license texts: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). My pi status animation is a separate package, [pi-status-anim](https://github.com/oglenyaboss/pi-status-anim).

MIT, see [LICENSE](LICENSE).
