# An idea gate before commitment (experimental reference)

Experimental add-on to `herdr-delegate`. Off by default: it adds a decision consult, never replaces the lead's decisions, and never lowers a risk tier. `hd` below is the delegate driver.

The lead writes briefs from choices it has already settled. An unset architecture, ownership, or tradeoff fork becomes a brief full of guesses, and the worker implements the guess. The advisor is a strong `advisor` in a fresh session that compares two or three genuinely different options against the repo's existing mechanisms and recommends one. It reads the code; it does not write the spec, issue, or implementation. It is most useful with a lighter lead such as `Sol` on low or medium reasoning, where a missed alternative is likelier than with a strong lead.

Consult it when the unresolved choice would change the spec or the brief. Ask yourself: **"What unresolved choice would change the spec or brief?"** If the answer is none, do not call it.

Triggers:

- A Medium or High task has an unresolved architecture, ownership, or tradeoff fork before you write the spec or epic brief. Send the goal verbatim, constraints and non-goals, verified evidence pointers, the fork and the cost of being wrong, plus `Option 0` — what you would otherwise do.
- After two failed worker rounds, only when the design assumption underneath both rounds is in doubt; a broken build or a wrong test is not a design fork. Distinguish the routes before calling anyone: a broken build or environment goes to `sidekick` for diagnosis; an attack on the last diff against the spec goes to [skeptic.md](skeptic.md); rethinking the approach goes to the advisor. Do not call the skeptic and the advisor for the same failure — they answer different questions.

Do NOT consult it for Low tasks, clear bugfixes, already-ready `ready-for-agent` issues, routine reassurance, or a check of a finished diff. It is not a reviewer, an approval gate, or a substitute for a `researcher`: send external facts to the researcher and feed its payload into the advisor's brief.

`advisor` is not a built-in slot. Configure one explicitly and pin the strong model; leaving `fallback` out inherits `default.fallback`, which can silently downgrade the advice:

```json
{
  "default": {"harness": "pi", "model": "<model>", "thinking": "high"},
  "slots": {
    "advisor": {
      "role": "advisor",
      "harness": "pi",
      "model": "<model>",
      "thinking": "high",
      "fallback": []
    }
  }
}
```

Launch from your client's shell tool; the brief template is [advisor-brief.md](advisor-brief.md):

```
hd spawn adv advisor
hd ask adv @advisor-brief.md --timeout 600000
hd ask adv "The owner picked B; does that change the tradeoff?"  # live follow-up on the same session

hd stop adv                   # only when you need to resume later
hd resume adv
hd ask adv "Reopen the fork with the researcher's payload."
```

The advisor may end with `STATUS: done` while listing owner decisions: that is a complete comparison, and you still decide. `STATUS: needs_decision` names a fact to fetch from a `scout` or `researcher` before the options can be compared; get that fact instead of guessing. Read the payload's cited premises before using the recommendation, and keep the falsification condition: it tells you when the advice stops holding.

## Status

Experimental. Trial it for two to three weeks on about five eligible forks. Record your unaided choice before the call, whether you would have called without this guide, the owner's decision, later rework, and every eligible fork you missed calling on — missed consults count in the denominator. Keep it if it surfaces an option you would not have compared or averts rework; narrow its triggers or drop it if it restates your own choice and changes no decision.

## Limits

A recommendation is not a fact: check decision-changing quotes yourself. The advice is only as good as the fork and evidence in the brief. Same-model advice shares the lead's blind spots; use a different strong model family when one is available.
