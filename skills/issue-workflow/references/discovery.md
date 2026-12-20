# Discovery (`D<n>`): choose the product result

Discovery is the entrance for new ambiguous product work. It chooses **what the user gets and how that is proven**, then stops. It is not ordinary capture — batch tickets, regressions, crashes, and clear small fixes keep the capture → triage → readiness route unchanged — and existing ready tasks or epics are not re-registered through it. Discovery writes no engineering plan, slices no tasks, and executes nothing: planning and delivery are separate entrances in [../SKILL.md](../SKILL.md).

One issue holds the whole record. No separate discovery issue, and no copy of a technical plan inside `D<n>`: the engineering plan, coverage map, status, journal, and Acceptance Pack live beside `D<n>`, never by rewriting it (see [readiness.md](readiness.md), *Epic research & brainstorm*).

## The `D<n>` record

Write this section in the same issue. The decision screen stays at the top, readable in one screen; the detail below it is what the next agent runs on.

```markdown
## Discovery · D<n>

Base: `<BASE_SHA>`
Revision: r1
Original need: <the user's words / observed problem, kept separate from any proposal>
Proposal under consideration: <...> — a proposal, not the need

### Decision screen
- Will work: <user-visible result>
- Stays unavailable / outside this revision: <residual gap, or "none">
- Recommendation: <option> — <one reason>
- Strongest argument against the recommendation: <...>
- Cost: <price of the recommendation and of the alternatives>
- Choose another option when: <switch condition>

| Option | What the user gets | Cost / risk |
|---|---|---|
| <recommended option> | <...> | <...> |
| <simpler alternative> | <...> | <...> |
| Do nothing | <original need stays unmet> | <...> |
| Check a hypothesis first | <what the check proves> | <...> |

### Detail for the next agent
- Scenarios to outcome (`S1`…): <start → steps → observable end result>
- Requirements and constraints: <...>
- Exceptions and non-goals: <...>
- Why: <reasons for the settled choices; rejected options with their cost>
- Success signals: <observable end-state proof>
- False success: <looks green while the promise is broken> → <observable that exposes it>
- Evidence available in this issue: <repo-relative `path:line` at `BASE_SHA`, tracker artifacts>
- Unknowns: <unknown> — blocks <decision or step it blocks>
- Hypothesis check (only when that is the chosen outcome): <hypothesis> ·
  criterion: <observable that confirms or refutes it> · informs: <decision>
- Owner decision: "<verbatim answer>" — approves revision `D<n> r<m>`
  (filled only after the owner answers)
```

## Separate the need from the proposal

Record the original need in the reporter's own terms, apart from any solution already attached to the request. A request like "restore access without an operator — just send a letter" contains both: the need is *access restored*, the letter is merely a *proposal*. Test every proposal against the need; never let the proposal silently replace it. Facts behind the screen are verified, not asserted: pin `BASE_SHA` and cite `path:line` per [readiness.md](readiness.md) steps 1–2, exhaust obtainable sources (repo scout, external approaches and their traps, a live-surface probe) before drafting the screen, and bring the owner only the forks that remain uncheckable.

## The residual-gap question

Before showing the screen, answer in writing: **if everything described works exactly as written, what from the original request still cannot the user do?** Either widen the revision until the gap closes, or show the narrowing explicitly in *Stays unavailable* and label the result an intermediate step — never present a conscious intermediate result as the full goal. Worked example: need — regain access with no operator help; proposal — just send the reset letter. Letter-only revision: *Will work* — the letter arrives and the link opens; *Stays unavailable* — signing in with the new password. False success: letter arrived, link opened, password rejected → the exposed observable is the failed sign-in, not the earlier green steps.

## One screen, real alternatives

The screen carries the result, what stays unavailable, the options, the recommendation with its strongest counterargument, the cost, and the switch condition — including the simpler option and, where genuine, *do nothing* or *check a hypothesis first* as legitimate recommendations. Present each fork as the `Option | Upside | Cost / risk` table prescribed in [readiness.md](readiness.md). A recommendation is the agent's position, stated so the owner can overrule it; it is never consent.

## Detail that stands alone

The detail section must let a fresh agent, given only this issue and the repo at `BASE_SHA`, reconstruct the full path to the result and its constraints — no chat history, local files, or private logs. Scenarios run from start to observable end result; requirements, constraints, exceptions, and reasons are stated, not implied; success and false-success observables are concrete (shape as in [../templates/epic-container.md](../templates/epic-container.md)).

Unknowns are listed with what each one blocks. Silence does not close an unknown: an unanswered question stays `unverified` and keeps blocking what it blocks, and early green steps do not prove a later outcome (a delivered letter and an opened link do not prove sign-in; whether the link was even valid is itself an unknown until checked). Evidence in the issue is limited to what the next agent can reach from the issue: repo-relative citations at `BASE_SHA` and tracker artifacts — no local paths, private logs, secrets, or links to a session.

## Decision and handoff

- **Verbatim, tied to a revision.** Record the owner's explicit answer word for word, with the revision it approves (`D<n> r<m>`). A revision once presented is frozen: changed product scope is a new revision, presented anew and marked as superseding the previous one. If the answer cannot be tied to one revision, the issue stays `needs-info` and the question is asked again.
- **Narrowed approval.** If the owner's words approve less than the presented revision, record the quote verbatim, restate the approved scope as the narrower revision — the excluded part named in *Stays unavailable*, the original need and its residual gap still recorded above it — and hand over only that approved scope. Example: on a letter-only revision the owner answers «только письмо» → the quote is recorded for that revision, sign-in sits explicitly outside the approved result, and the original goal is not claimed as met.
- **Approval stops here.** When the owner approves a specific revision, replace `needs-info` with `ready-for-planning` (per the label mapping in [readiness.md](readiness.md); a missing stage label is reported and blocks only that transition) and stop: no children, no PRs, no planning started, no code. Labels record state; they never start a stage.
- **No decision, no handoff.** No answer, an ambiguous answer, or the agent's own recommendation leaves the issue at `needs-info` with the question on the screen. Choosing *check a hypothesis first* records the hypothesis, its criterion, and the decision it informs — it is not approval of the implementation under test, and no epic becomes ready for Planning from it. *Do nothing* is recorded verbatim as the decision, with the unmet need left standing in the record.

## Failure modes

- Treating the proposal in the request ("just send a letter") as the need, so the residual gap never reaches the screen.
- Presenting an intermediate result as the full goal, or dropping the excluded part from the record instead of naming it outside the approved revision.
- Counting a recommendation, silence, or an unanswered unknown as agreement or resolution.
- Copying the engineering plan into `D<n>`, or opening a second issue for the discovery record.
- Citing evidence the next agent cannot reach: local paths, private logs, secrets, session links.
- Creating children, PRs, or starting Planning on the strength of an approval — approval changes the label and stops.
