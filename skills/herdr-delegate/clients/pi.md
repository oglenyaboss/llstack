# Pi launch and wait

`hd` runs every worker headless as `pi --mode rpc`; no worker occupies a Herdr pane. Worker progress reaches the Herdr 2 sidebar through `sheprd progress`, and `hd ls` lists the calling session's agents pane-free, without needing a pane. State is scoped to the calling lead: `HC_TERMINAL_ID` (Herdr 2), `HERDR_PANE_ID` (Herdr 1), or an explicit `HD_SESSION` outside Herdr.

In interactive pi, run `hd ask` and `hd wait --any` synchronously through foreground `bash` with outer `timeout: 660`, paired with `hd`'s end-to-end monotonic `--timeout 540000`. The 9-minute `hd` budget covers the whole command — the turn, `Check`/`Red`, and autofix rounds — so `hd` always prints `STATUS: still_working` cleanly before the 660s shell limit instead of being killed mid-envelope, and the wait can be resumed idempotently with `hd wait` (never re-submit the brief). Do not end the turn while a launched command is still running: nothing wakes you when it finishes.

```text
# foreground bash, timeout: 660
hd ask <name> @brief.md --timeout 540000
hd wait --any <name1> <name2> ... --timeout 540000
```

Default to `--timeout 540000` with outer `timeout: 660` for workers and mixed `hd wait --any` groups. For a single long-running `sidekick` (`sk`) run — e2e, build, or stand — use the longer foreground budget `--timeout 1200000` with outer `timeout: 1320` instead; resume with `hd wait sk --timeout 1200000` under the same recipe.

```text
# foreground bash, timeout: 1320 (single long-running sidekick: e2e/build/stand)
hd ask sk @brief.md --timeout 1200000
```

For a parallel fan-out, submit each brief synchronously with `hd ask <name> @brief.md --no-wait --timeout 540000` (so brief and gate rejections surface immediately), then wait on the group in one foreground `hd wait --any ... --timeout 540000` call. On `STATUS: still_working`, give the user one line on who is still running and what is done, then resume with `hd wait` under the same recipe. On `STATUS: worker_exited`, inspect the diagnostics and diff, then use `hd resume` if the task should continue. On `STATUS: blocked_ui`, ask the user before answering the dialog. Otherwise handle the envelope using the main Loop.

In non-interactive `pi -p` acting as lead, keep the same foreground rule: ending the turn exits the process, so `hd ask`/`hd wait` must return before the turn ends.
