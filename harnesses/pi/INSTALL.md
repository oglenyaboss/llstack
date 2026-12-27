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
| `goal.ts` | [Session goals](#session-goals) for manual tasks and explicit whole-epic requests through `delivery`. Requires Pi's `agent_before_settle` hook. Tested with Pi 1.11.0. |
| `herdr-on-compact.ts` | In Herdr 1 (`HERDR_ENV=1`), Herdr 2 (`HC_TERMINAL_ID`), or explicit `HD_SESSION` lead sessions, re-injects the delegation protocol (`SKILL.md`) and the live `hd ls` roster after native or draft compactions; no-op in worker sessions and outside all three |

If a file with the same name already exists in `${PI_DIR}/extensions/`, show what it is and ask whether to move it to `${PI_DIR}/llstack-backup/` before linking.

Done when `ls -l ${PI_DIR}/extensions/` shows each chosen link resolving into `<llstack dir>/harnesses/pi/extensions/`.

### Session goals

After linking `goal.ts`, run `/reload`. Use `/goal Fix the import and verify it on the sample file` to start work. With [delivery](../../skills/delivery/SKILL.md), asking the lead to implement an entire epic also starts a goal. A single issue does not.

- `/goal` shows the objective, status and usage. `/goal edit <text>` replaces the objective.
- `/goal pause` stops work. `/goal resume` continues a paused or blocked goal. `/goal clear` removes it from the current branch.
- `/goal --budget 50000 <text>` sets a soft limit on the lead's tokens, excluding workers. An in-flight turn and the wrap-up can exceed it. Use `/goal resume --budget 80000` to raise the total. No budget applies by default.
- The agent may resume a blocked goal with `update_goal active` only after your fresh interactive reply actually removes the blocker; never automatically.

Pi stores the goal on the session branch, so it survives compaction. When the lead would go idle with work left, Pi requests another turn. The lead checks the evidence and marks completion itself. This does not start a background process or grant permission to deploy.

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
