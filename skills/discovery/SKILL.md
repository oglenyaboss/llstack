---
name: discovery
description: "Use for product discovery: explore a feature idea, decide what to build, or agree on outcomes and scope before planning. No existing issue required."
---

# Discovery

Give the owner a decision they can make in one screen. Leave enough evidence for someone who has never seen this conversation to plan the work.

A request to file an observation belongs to `planning` (capture). A known regression needs no product discovery.

## Find the real finish line

Write down the user's need in their words, separately from any proposed solution. Walk the shortest real journey from the user's starting point to the result. Check the current product, repo and constraints. Try the surface that would prove success. If unavailable, check practical alternatives and state what remains unverified.

Find the strongest case against your preferred approach. Use primary sources for external claims. Compare real alternatives, including a smaller change, doing nothing or testing a hypothesis where appropriate. Resolve checkable questions yourself. Ask early only if an answer changes which problem to investigate.

Before presenting, ask: **If everything proposed works, what will the user still be unable to do?** Fix accidental omissions. Show any deliberate cut and its consequences. Sending a reset email may be a useful first step. It does not show that the user can sign in again.

## Make the recommendation

Lead with the result, the remaining gap and your recommendation. For each consequential choice give the alternative, cost, strongest objection and what would change your mind. Propose the choices together. The owner can approve the package or change one part.

For discussion only, stay in chat. When asked to prepare the handoff, use one GitHub issue. Read the project's Workflow for the decision owner, base and label mapping. Reuse an existing issue for this need. Put the decision screen first, then the evidence:

- **Discovery D1** (next revision for changed scope): original need, proposed outcome, exclusions and reasons.
- **S1, S2, …**: starting condition → action → observable result. Include constraints, a plausible false success and what exposes it.
- **Evidence**: repo paths and lines at the checked commit, accessible sources, unresolved facts and exactly what each blocks. Keep private data and local logs out.

## Record the answer and stop

Keep the proposal at `needs-info` until the owner explicitly decides. Record the exact answer against the presented revision. Preserve it when revising. If they choose a narrower option, identify precisely what they approved and what stays unmet. Clarify only a material ambiguity.

A rejection or a request for evidence is not approval. Record the reason or the hypothesis and its test. For an approved build, replace only `needs-info` with `ready-for-planning`. Report a missing mapped label rather than inventing one.

Return the issue number and approved result. No task breakdown, code or PR. Planning starts on a separate request.
