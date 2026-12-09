# pi launch and wait

`hd` controls agents in Herdr panes. In interactive pi, the `pi-bg-bash` handle tracks the foreground or background `hd ask`; in non-interactive `pi -p`, the foreground command itself is the only handle.

In interactive pi with `pi-bg-bash`, run `hd ask` in the foreground when you have no independent work. When you do have independent work, pass `background: true` without `hold: true`, so the tool returns the handle while the command keeps running. Handle its completion message right away if it arrives while you work. End the turn only while the task is still running so the completion message wakes you. Do not poll with `pgrep`/`pidwait`, and do not use `sleep` loops. If `pi-bg-bash` reports `no active completion host`, run `hd ask`/`hd wait` in the foreground instead.

In non-interactive `pi -p`, keep `hd ask` in the foreground: ending the turn exits the process and kills pending background tasks. Once the command returns, handle the envelope using the main Loop. For `STATUS: still_working`, continue with `hd wait <name>` under the same foreground rule.
