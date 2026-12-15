# Install llstack for pi

Run this after the shared skill and rules steps in [../../INSTALL.md](../../INSTALL.md). Every write waits for the user's yes on the exact change you show: the command, the file and the lines.

`${PI_DIR}` below is `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}`.

## 1. Skills visibility

`pi` reads `~/.agents/skills` automatically. Check `${PI_DIR}/settings.json` (if it exists): if its `skills` array excludes `~/.agents/skills` (or any skill chosen from llstack), show the entry and ask to narrow it; otherwise `pi` will not load those links.

## 2. Packages

Show this list and ask which packages to install with `pi install <source>`:

| Package | What it does |
| --- | --- |
| `npm:pi-web-access@0.28.0` | web search and page fetch tools (also used by the `researcher` role in `herdr-delegate`) |
| `https://github.com/DanielVASE/pi-resume-after-compact` | resumes work cleanly after context compaction |
| `npm:pi-cache-optimizer` | optimizes prompt cache usage |
| `npm:@pi-archimedes/core` | Archimedes UI core |
| `npm:@pi-archimedes/footer` | Archimedes footer bar |
| `npm:@pi-archimedes/diff` | Shiki-powered diff rendering for write/edit tools |
| `npm:pi-peak-hours` | shows peak-hours indicator in the TUI |
| `npm:pi-bg-bash` | background bash tool with completion wake-up |
| `git:github.com/oglenyaboss/pi-status-anim` | animated status line |
| `npm:pi-commandcode-provider` | optional: provider extension for CommandCode models |

Skip any package already listed in `${PI_DIR}/settings.json -> packages`. Keep track of the sources installed in this step so the user knows what to pass to `pi remove` if they uninstall later.

Done when `pi list` shows every chosen package.

## 3. Local extensions

Link the chosen extensions from `<llstack dir>/harnesses/pi/extensions/` into `${PI_DIR}/extensions/`:

| Extension | What it does |
| --- | --- |
| `astra-guidance.ts` | GPT-6.2 Astra (colleague-style writing, removes pi's `Be concise` line, raises `text.verbosity` from `low` to `medium`) and GPT-6.3 Astra (independent-judgment/task-completion `working_style`: user intent over skill ceremony, proportional verification, building vs activating, concise replies without internal deliberations; leaves pi's `Be concise` line and `text.verbosity` unchanged) |
| `sol-guidance.ts` | GPT Sol prompt rules: removes pi's `Be concise` line, raises `text.verbosity` from `low` to `medium`, suppresses unsolicited "what I didn't touch" disclaimers and invented blockers while keeping real obstacle disclosure |
| `herdr-on-compact.ts` | In Herdr lead sessions, re-injects the delegation protocol (`SKILL.md`) and the live `hd ls` roster after native or draft compactions; no-op in worker panes and outside `HERDR_ENV=1` |
| `lead-notify.ts` | In interactive lead sessions, records handback (`done` / `needs_decision` / `blocked`) through `hd notify` and tracks attention/unread state; no-op in worker panes and non-tui modes. See step 6 |

If a file with the same name already exists in `${PI_DIR}/extensions/`, show what it is and ask whether to move it to `${PI_DIR}/llstack-backup/` before linking.

Done when `ls -l ${PI_DIR}/extensions/` shows each chosen link resolving into `<llstack dir>/harnesses/pi/extensions/`.

## 4. Settings, MCP and web-search

Compare the user's current files with the examples in this directory and ask which keys to apply:

- [settings.example.json](settings.example.json) -> `${PI_DIR}/settings.json` (TUI mode, `defaultTools`, `retry`, `archimedes.core`, `peakHours`, `statusAnim`). Keep the user's existing `defaultProvider`, `defaultModel`, `enabledModels`, `deviceId`, `packages` and any other keys intact.
- [mcp.example.json](mcp.example.json) -> `${PI_DIR}/mcp.json` (`context7` and `chrome-devtools`, both `lazy` and `deferred`). Check `command -v npx` first; if `npx` is absent, warn the user and skip these entries because both servers launch via `npx`.
- [web-search.example.json](web-search.example.json) -> `${PI_CODING_AGENT_DIR:-$HOME/.pi}/web-search.json` (`auto-summary` workflow; only when `pi-web-access` was installed).

For each target JSON file:
- If the file does not exist yet, create its parent directory and write the chosen JSON directly (no backup needed).
- If the file exists, copy it to `<file>.bak-llstack` only when `<file>.bak-llstack` does not already exist (so repeat runs never overwrite the original pre-install backup).
- Merge into existing JSON: keep untouched keys; append to flat string lists (like `defaultTools`) without duplicates; replace an approved MCP server entry (`mcpServers.<name>`) as a unit so `args` arrays are not concatenated with an older version.
- Confirm the actual target you touched parses: assign its path to `file` (quote it if the path has spaces), then run `python3 -m json.tool "$file" >/dev/null` and expect exit 0.

Done when every touched JSON file parses with `python3 -m json.tool` and reads back with the chosen keys.

## 5. Rules and providers

- Global rules from [../../rules/AGENTS.md](../../rules/AGENTS.md) go into `${PI_DIR}/AGENTS.md` (handled by step 6 of the root `INSTALL.md`).
- Provider credentials stay outside llstack: remind the user to run `pi auth login <provider>` or configure providers in `${PI_DIR}/models.json` if this is a fresh machine.

## 6. Lead notifications (`lead-notify.ts` + `hd notify`)

Link `lead-notify.ts` as in step 3. In an interactive pi lead session the extension itself sends the `start` event on `session_start` — never synthesize a `start` event for a live pane by hand. The extension resolves `hd` from `PATH`, then from the installed `herdr-delegate` skill directory. A lead session binds to its pane: the `session` of every event must equal `HERDR_PANE_ID`. The lead can call the `lead_handback` tool with `kind` `needs_decision` or `blocked` at the end of a turn instead of relying on prose. Worker panes (`HD_WORKER=1`) and print/rpc/json modes are gated out: the extension stays inactive there and `hd` rejects lead events from worker panes.

Read-only diagnostic (this proves `hd` records sessions; it does not prove the extension was discovered or loaded):

```sh
export PATH="${HD_SKILL_DIR:-$HOME/.agents/skills/herdr-delegate}:$PATH"
hd status --all --json
```

Done when it exits 0 and parses as a JSON list; sessions recorded by a running lead appear with `generation`, `phase`, `active_asks`, `attention_id`, `unread`, `visited` and `delivery_attempts`.

Standalone: copying only `lead-notify.ts` into `${PI_DIR}/extensions/` needs no `hd` for its state tracking and handback classification. This build supplies no standalone launcher, so standalone mode sends no notification; with `hd` resolvable the extension records through `hd notify` instead (event kinds `done`, `needs_decision`, `blocked`, `visit`, `wake`, `reply`, `progress`, each with the current `generation` and a unique `id`). Delegate notify events recorded by `hd` for registered asks never alert.

Delivery state of this build: the production adapter factory returns a **disabled** adapter and no environment variable enables it, so `hd notify` records the snapshot (attention, unread, active asks) but sends no platform notification and `delivery_attempts` stays `0`. The automation verifies this seam end to end with a fake final platform only; it does not certify native desktop suppression, and there is no real platform delivery in this build.

Native notification prerequisites (for a build that enables delivery): Linux, plus `command -v notify-send herdr sheprd` succeeding — `notify-send` is the OS route, `herdr notification show` the sheprd route, and the focus probe reads `herdr pane list` / `herdr workspace list` / `sheprd window list` / `sheprd worktree status --json`.

Mute: `HD_NOTIFY=off` (also `0` / `false`) silences delivery claims and the standalone fallback while snapshot tracking continues; unset it to restore.

Compatibility: Linux is the verified platform in automation (fake platform, no live desktop call). macOS is not live-verified: the adapter reports `unsupported_platform` and the standalone path returns without launching on darwin.

Troubleshooting:

| Symptom | Check |
| --- | --- |
| No session in `hd status --all --json` | The lead extension has not run a session yet (status alone does not prove discovery); extension `session` must equal `HERDR_PANE_ID` inside Herdr |
| `stale_generation` rejection | Restart the lead session (`session_start` sends a fresh `start`) and use the new generation |
| `focus_probe_failed` / ambiguous probe | Herdr/sheprd probes unavailable or timing out; delivery fails closed with no second route — fix the probe, do not retry blindly |
| Nothing delivered while state advances | `HD_NOTIFY` muted, or this build's disabled factory (expected, see above) |
| Question stays pending after a visit | By design: `visit` records the visit but does not clear attention; the owner's `reply` clears it |
| Duplicate handback ignored | Receipt/attention dedup until a reply clears the question |
