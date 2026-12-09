# pi launch and wait

`hd` controls agents in Herdr panes. In interactive pi, an ordinary foreground `hd ask` returns its result directly; `pi-bg-bash` returns a task handle only when a command continues in the background. In non-interactive `pi -p`, run `hd ask` in the foreground so the result returns before the turn ends.

In interactive pi with `pi-bg-bash`, run `hd ask` in the foreground when you have no independent work. When you do have independent work, pass `background: true` without `hold: true`, so the tool returns the handle while the command keeps running. Handle its completion message right away if it arrives while you work. End the turn only while the task is still running so the completion message wakes you. Do not poll with `pgrep`/`pidwait`, and do not use `sleep` loops. If `pi-bg-bash` reports `no active completion host`, run `hd ask`/`hd wait` in the foreground instead.

In non-interactive `pi -p`, keep `hd ask` in the foreground: ending the turn exits the process and kills pending background tasks. Once the command returns, handle the envelope using the main Loop. For `STATUS: still_working`, continue with `hd wait <name>` under the same foreground rule.
