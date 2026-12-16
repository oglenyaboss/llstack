# An independent skeptic (experimental reference)

Experimental add-on to `herdr-delegate`. Off by default: it adds a review pass, it never replaces the risk policy's reviewers and never lowers a tier. `hd` below is the delegate driver.

You verify the diff against your own brief, so a wrong Decision or a missing Trap passes your verification. The skeptic attacks the diff against the spec instead: a `reviewer` in a fresh session on a strong model (another model family is optional) that gets the spec and the diff and never your brief.

Run it after the Loop's Verify step accepts a writer's diff, when any of these holds:

- a wrong change is irreversible or costly: migrations and data deletion, money, auth and permissions, concurrency and transactions, or the project's risk tier is High;
- the brief carries Decisions the user did not confirm in this session, or the spec is ambiguous;
- the task failed two corrections: run it on the last diff before you re-brief.

Fill [skeptic-brief.md](skeptic-brief.md) with the whole task's diff: `hd diff w1` when the task took one ask; after corrections, `git diff <commit the task started from>` with new files added via `git add -N`. Then launch through your client's shell tool from the `skeptic` config slot:

```
hd diff w1 > /tmp/w1.patch
hd spawn sk-x skeptic                 # slot with "role": "reviewer", e.g. "harness": "pi"
hd ask sk-x @skeptic.md --no-wait --timeout 540000
hd wait --any sk-x --timeout 540000
```

The skeptic runs headless as a `pi --mode rpc` worker; if `hd ask` returns `STATUS: blocked_ui`, the turn is paused on an interactive dialog — do not re-submit the brief, and ask the user before cancelling or stopping it. Strong reasoning models are slow: keep working while it runs — launch with `--no-wait` above, do other work, then collect it with the direct foreground `hd wait --any` (never wrap `hd ask`/`hd wait` in `codemode` or `Promise.allSettled`). The slot must be named `skeptic`: that literal name is exempt from the mechanical code-review cap in `hdlib/gates.py`, and it is distinct from `review-a`, the primary strong reviewer that stays under the cap (renaming the slot re-enables the cap). Verify each finding like a reviewer's (open its file:line), fix confirmed ones through the Loop, and `hd note sk-x` only recurring or systemic false-alarm patterns.

## Status

Experimental. Keep it if, over a couple of weeks, it finds at least one confirmed high or medium defect the lead missed; narrow its triggers or drop it if its findings are false alarms (see the `hd note` entries) or duplicate the regular review.

## Limits

Using the same model family as the lead trades cross-family diversity for lower latency and simpler config; if both share a blind spot, opt into a second strong model family when available.
