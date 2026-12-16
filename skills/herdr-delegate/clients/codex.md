# Codex launch and wait

`hd` runs every worker headless as `pi --mode rpc`; no worker occupies a Herdr pane, and `hd ls` lists the calling session's agents pane-free. State is scoped to the calling lead: `HC_TERMINAL_ID` (Herdr 2), `HERDR_PANE_ID` (Herdr 1), or an explicit `HD_SESSION` outside Herdr. Codex shell process handles and `functions.exec` cell handles track the commands waiting for those workers. Native Codex subagent wait tools track a different set of agents.

When no independent work remains, keep the waiting loop inside one `functions.exec` cell. Pass `--timeout 540000` to `hd ask` and set the cell's outer `yield_time_ms` a little above it, so control returns at least every 10 minutes for the status line the Loop requires. The 540s `hd` budget is end-to-end and monotonic (turn, `Check`/`Red`, and autofix rounds), so `hd` prints `STATUS: still_working` cleanly before the outer limit and the wait can be resumed idempotently with `hd wait`. Shell polling inside JavaScript does not require another model inference. Print the final result only.

```js
// @exec: {"yield_time_ms": 660000, "max_output_tokens": 2000}
let result = await tools.exec_command({
  cmd: "<skill-dir>/hd ask NAME @brief.md --timeout 540000",  // this skill's directory
  yield_time_ms: 1000,
  max_output_tokens: 2000
});
let output = result.output;
while (result.session_id !== undefined) {
  result = await tools.write_stdin({
    session_id: result.session_id,
    chars: "",
    yield_time_ms: 50000,
    max_output_tokens: 2000
  });
  output += result.output;
}
text({exit_code: result.exit_code, output});
```

For independent asks, parallelism is the default with no fixed cap: submit each brief synchronously with `hd ask <name> @brief.md --no-wait --timeout 540000` (so brief/gate rejections surface immediately), then wait on the group in one foreground `functions.exec` cell with `hd wait --any <name1> <name2> ... --timeout 540000` and act as soon as the first agent finishes, using the same in-cell wait loop. Never wrap `hd ask` or `hd wait` in `codemode` or `Promise.allSettled`: always use the direct foreground `hd wait --any` recipe, so no sandbox or cell deadline can kill the shell mid-wait. When doing independent work first, retain the launched processes' `session_id` values and use the same in-cell wait loop once ready to wait.

Respect higher-priority session requirements for progress updates or maximum blocking waits: shorten the outer yield only when those require returning control. Such sessions cannot promise zero intermediate model calls.

If the cell does yield `Script running with cell ID ...`, resume it through `functions.wait` using the remaining wait budget allowed by session instructions. A `cell_id` belongs to `functions.wait`; a `session_id` belongs to `write_stdin`. Once the command finishes, handle the envelope using the main Loop. For `STATUS: still_working`, continue with `hd wait <name> --timeout 540000` using the same recipe. If an interrupted turn lost the process handle, recover through `hd wait <name> --timeout 540000` rather than submitting the brief again. On `STATUS: worker_exited`, inspect the diagnostics and diff, then use `hd resume` if the task should continue; on `STATUS: blocked_ui`, ask the user before answering the dialog.

`yield_time_ms` controls when Codex gets control back. It is not the agent's deadline. Use the running command's wait handle for routine waiting; terminal peeks are for investigating a specific problem.
