```text
 ██╗     ██╗     ███████╗████████╗ █████╗  ██████╗██╗  ██╗
 ██║     ██║     ██╔════╝╚══██╔══╝██╔══██╗██╔════╝██║ ██╔╝
 ██║     ██║     ███████╗   ██║   ███████║██║     █████╔╝
 ██║     ██║     ╚════██║   ██║   ██╔══██║██║     ██╔═██╗
 ███████╗███████╗███████║   ██║   ██║  ██║╚██████╗██║  ██╗
 ╚══════╝╚══════╝╚══════╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝
```

**How I take work from an idea to accepted code with coding agents.** A strong model plans and verifies, cheap models write the code, and every step checks the previous one before it moves on.

This is my personal setup, not a product. It is a set of skills and a small CLI that I use every day on my own projects. Take all of it, or steal one idea.

## The idea

Agents produce claims. An issue says something is broken. A worker says it is done. A PR says it is safe to merge. Each of these can be wrong, and with agents they often are.

So every step in llstack treats the output of the step before it as a claim and checks it:

| Claim | Who checks it, and how |
|---|---|
| "This issue is ready" | Facts are checked against the code at a pinned commit, the owner's decision is quoted, a skeptic tries to break the spec |
| "This set of issues can run in parallel" | The epic gets a dependency graph with waves; siblings in a wave share no files |
| "Done" | `hd` runs the Check, reverts the implementation to prove the tests fail without it, and flags files outside Scope |
| "Safe to merge" | A script maps the diff onto a risk table; the tier sets reviewers, evidence and owner sign-off |
| "Shipped" | Only the owner's acceptance closes an issue. Merged and deployed are separate, earlier events |

And when something still slips through, the question is which step should have caught it.

## Architecture

```mermaid
flowchart TD
    idea(["Idea or bug"]) --> capture["Capture<br/>needs-triage"]

    subgraph plan ["Plan: issue-workflow"]
        capture --> triage{"Owner decision<br/>needed?"}
        triage -->|"yes"| info["needs-info<br/>question to the owner"]
        info -->|"answer quoted verbatim"| ready
        triage -->|"no"| ready["Readiness<br/>facts checked at BASE_SHA<br/>Acceptance, Scope, Check"]
        ready --> skeptic{"Skeptic<br/>Medium and High"}
        skeptic -->|"High findings"| ready
        skeptic -->|"passes"| rfa["ready-for-agent"]
        rfa --> epic{"Epic?"}
        epic -->|"yes"| dag["Split into a DAG<br/>Wave 0 → parallel leaves → seam"]
        epic -->|"no"| frontier
        dag --> frontier["Frontier<br/>ready and unblocked"]
    end

    subgraph run ["Run: brief + herdr-delegate"]
        frontier --> brief["Brief<br/>every choice already made"]
        brief --> worker["Worker<br/>cheap model"]
        worker -->|"says done"| gates{"hd gates<br/>check · red · scope"}
        gates -->|"failed: auto-return"| worker
        gates -->|"passed"| lead["Lead reads the diff"]
        lead -->|"fix"| worker
    end

    subgraph ship ["Ship: pr-risk"]
        lead --> tier{"Risk tier<br/>from the diff"}
        tier -->|"low"| merge["Merge"]
        tier -->|"medium / high"| review["Reviewer<br/>strong model for high"]
        review --> merge
        merge --> accept(["Owner accepts"])
    end

    accept -.->|"rework"| layer["Which step<br/>should have caught it?"]
    layer -.->|"new check"| ready
```

## Plan: an issue is a claim

[issue-workflow](skills/issue-workflow/SKILL.md). One rule carries the rest: **capture is not readiness**. An issue that exists is something someone wrote down, not permission to execute it.

Labels say what they assert, and also what they do not:

| Label | Asserts | Does not assert |
|---|---|---|
| `needs-triage` | Someone captured it | That any claim in it is true |
| `needs-info` | It waits on a decision, or a fact failed a check | That the rest of the body is right |
| `ready-for-agent` | Facts hold at the recorded commit, acceptance is written, the decision is recorded, risk is estimated | Permission to push, merge or deploy |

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

Before an issue gets `ready-for-agent`, a **skeptic** on a strong model reads the drafts fresh and tries to disprove them: facts that contradict the code, hidden owner decisions, acceptance cases that allow a fake pass, a wrong risk tier. A set of issues gets one skeptic pass, which also catches seams between tickets.

When the code under an issue's Scope has not changed since its `BASE_SHA`, the facts still hold. The issue goes straight to a worker with no recon.

### Epics become a graph

An epic with more than two children is split into waves, and its container issue keeps the graph as Mermaid next to the native GitHub `blocked_by` links:

```mermaid
flowchart LR
    W0["Wave 0<br/>shared contract, schema,<br/>hotspots (serial)"] --> A["Leaf A<br/>worktree 1"]
    W0 --> B["Leaf B<br/>worktree 2"]
    W0 --> C["Leaf C<br/>worktree 3"]
    A --> S["Seam owner<br/>end-to-end tests (serial)"]
    B --> S
    C --> S
```

Wave 0 lands the shared types and touchy files first, so the leaves build on a fixed contract. Leaves in one wave never share a file in Scope, and each runs in its own `hd` worktree. One last issue owns the seams and tests them end to end. The skeptic checks the graph too: overlapping Scope, a missing seam owner, drift between the diagram and `blocked_by`.

> [!NOTE]
> Parallel waves are opt-in for now. The default loop stays serial until I have 3 to 5 real multi-issue runs measured against serial baselines.

## Run: "done" is a claim

[brief](skills/brief/SKILL.md) turns a ready issue into a task a cheap model can finish without guessing. [herdr-delegate](skills/herdr-delegate/SKILL.md) runs it: one strong model leads, workers, scouts and reviewers run in [Herdr](https://herdr.dev) panes, and `hd` is the CLI between them.

I talk to the lead; the lead runs `hd` to spawn workers in [Herdr](https://herdr.dev) panes and send them briefs. When a worker reports done, `hd` appends what it measured itself and hands that back to the lead:

```text
STATUS: done
SUMMARY: retry with backoff in Client.Upload, tests in client_test.go

--- check: go test ./internal/upload/...
exit=0
ok   example.com/app/internal/upload  0.412s
--- red: Check exit=1 with 1 implementation files at the ask's start
--- scope: 2 changed, 0 outside Scope
```

`red` means the new tests fail with the implementation reverted, so they test something. `scope` means the worker stayed inside the files the brief named. If a gate fails while the worker claims done, `hd` sends the task back on its own, up to two rounds. Only then does the lead read `hd diff`.

### From my journal

<!-- journal-stats:start -->
`hd` writes one line per task to a local journal. From 9 November to 3 December 2026:

- **1239** delegated tasks: 632 to workers, 267 to scouts, 137 to reviewers, 116 to the sidekick, 87 to researchers.
- **79%** ran on cheap models. The rest ran on strong models: 124 worker tasks and 106 reviews.
- **113** times a worker said "done" and a gate disagreed, so `hd` sent the task back. That is 13% of the 882 tasks since auto-return shipped.
- **109** times a worker stopped and asked for a decision instead of guessing.
- In **56** of 517 tasks with a Scope, `hd` flagged files changed outside it. Some were my own parallel edits: `hd` sees what changed, not who changed it.
<!-- journal-stats:end -->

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
| The owner | nothing, the lead merges | autonomous in `execution-loop` / pre-approved runs, else "ok" on evidence | autonomous after strong review, stand acceptance before deploy |

Merging into a branch that auto-deploys to live production requires explicit owner confirmation on the exact commit for every tier; see [review-policy.md](skills/pr-risk/references/review-policy.md). The tier can go up, never down. The risk table itself is High, so a change to it cannot lower its own tier. Reviewers get a budgeted review pack instead of the whole repo.

## Close: four events, not one

| Event | Proves |
|---|---|
| Worker done | The code was written and the Check passed |
| PR merged | The gate for its tier passed |
| Deployed | The artifact runs somewhere |
| Owner accepted | The behavior is right where the owner uses it |

Only the last one closes an issue. Anything redone after merge gets a `rework` label and one question: which layer should have caught it? Capture, readiness, the run, review, or a decision nobody wrote down. A finding caught twice becomes a check.

## What's inside

| Part | What it does | Needs |
|---|---|---|
| [issue-workflow](skills/issue-workflow/SKILL.md) | Capture, triage, readiness, skeptic review, epic graphs and the execution loop | any agent, `gh` |
| [brief](skills/brief/SKILL.md) | A standalone task for an executor, and how to verify the result against it | any agent |
| [herdr-delegate](skills/herdr-delegate/SKILL.md) | Lead mode and the `hd` CLI: agents in panes, gates, journal, worktrees | [Herdr](https://herdr.dev) |
| [pr-risk](skills/pr-risk/SKILL.md) | Risk tier from the diff, review depth and merge gates, review packs | any agent |
| [retro](skills/retro/SKILL.md) | Session retrospectives with a persistent outcome log | any agent |
| [unslop](skills/unslop/SKILL.md) | Removes AI writing tells from outward-facing prose | any agent |
| [github-projects-api](skills/github-projects-api/SKILL.md) | GitHub Projects v2 through `gh`, with the API limits I ran into | any agent |
| [rules/AGENTS.md](rules/AGENTS.md) | My global rules: look for an existing solution first, change only what the task needs, prove the result, ask before anything irreversible | any agent |

Only `herdr-delegate` needs Herdr. The rest works in pi, Claude Code or Codex as is.

## Words I use

| Word | Meaning |
|---|---|
| owner | The person who makes product decisions and accepts the result. Me, on my projects. |
| lead | The strong model I talk to. It plans, writes briefs and reads diffs. It rarely writes code. |
| worker | A fresh cheap-model agent that implements one brief. |
| scout | A read-only agent that maps code and returns `path:line` facts. |
| skeptic | A fresh strong-model agent that tries to disprove a spec before it is ready. |
| sidekick | A long-lived agent that runs tests, builds and stands, and reports a few numbers and a log path. |
| brief | The task text: requirements, Scope, traps, acceptance cases and a Check command. |
| Scope | The files a brief allows the executor to change. |
| Check | A shell command whose exit code decides whether the task passed. |
| BASE_SHA | The commit an issue's facts were checked against. |
| frontier | Ready issues that nothing blocks: the honest answer to "what can start now". |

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

Formatting, lint, strict type checking and every test. `hd` runs against a fake `herdr` in `skills/herdr-delegate/tests/pyfake/`, so the tests need no Herdr, no model and no network. CI runs them on Linux and macOS, on Python 3.9 and 3.13. The runtime is the Python standard library only.

## Credits

The triage roles and the explore-then-confirm setup come from [Matt Pocock's skills](https://github.com/mattpocock/skills). The worker, scout and researcher prompts started from [Nico Bailon's pi-subagents](https://github.com/nicobailon/pi-subagents). `ponytail:` comments follow [ponytail](https://github.com/DietrichGebert/ponytail). Details and license texts: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). My pi status animation is a separate package, [pi-status-anim](https://github.com/oglenyaboss/pi-status-anim).

MIT, see [LICENSE](LICENSE).
