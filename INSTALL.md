# Install llstack

You are installing llstack for the user you are talking to. Each step ends with a report to the user. Every write waits for the user's yes on the exact change you show: the command, the file and the lines.

## 1. Look

Collect, read-only:

- OS: `uname -s`.
- Tools: `bash --version` (the `bash` on PATH; used for each brief's `Check:`, `red`, and Scope matching), `python3 --version` (3.9+), `git --version` (2.31+), `jq --version` (optional, only for targeted `retro`; systemic `/retro --week` uses `python3` 3.9+ and `git` above, plus optional `ssh`/`gh`), `node --version`, and `gh auth status` (no other `gh` calls).
- Harnesses: which of `pi`, `claude`, `codex` are on PATH. Config directories: pi `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}`, Claude Code `${CLAUDE_CONFIG_DIR:-$HOME/.claude}` plus every other `$HOME/.claude*` directory with a `settings.json` (each is a profile), Codex `~/.codex`. For each, note which of `skills/`, `extensions/`, `settings.json`, `CLAUDE.md` or `AGENTS.md` are symlinks and where they point.
- Skill directories: `~/.agents/skills` (pi and Codex both read it), each Claude Code `<config dir>/skills`, and the older `<pi dir>/skills` and `~/.codex/skills`. List the skills in each and where each one points.
- Herdr: `herdr --version`, `herdr integration status`, and whether this session runs inside Herdr 1 (`HERDR_ENV=1`), Herdr 2 (`HC_TERMINAL_ID`), or carries an explicit `HD_SESSION`.

Done when every line has a value or "absent". Show the table.

## 2. Choose

Present the parts with your recommendation, based on step 1, and ask which to install:

| Part | What it gives | Needs |
| --- | --- | --- |
| `discovery` skill | research a product idea and record the owner's decision | git, gh for issue handoff |
| `planning` skill | capture and triage issues, prepare executable tasks and epics | git, gh |
| `delivery` skill | implement ready work and verify the result | git, gh |
| `brief` skill | a standalone brief for any executor (subagent, another agent) and how to verify its result | nothing |
| `pr-risk` skill | review depth and merge gates from the diff's risk tier | git, `python3` 3.9+ |
| `github-projects-api` skill | GitHub Projects v2 through `gh` | gh; only for teams that plan on a board |
| `unslop` skill | edits outward-facing prose to remove AI patterns and vague jargon | nothing |
| `retro` skill | targeted session retrospectives (tracks past `applied`/`rejected`/`open` outcomes in `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-log.jsonl`), plus systemic `/retro --week` over collected telemetry | targeted: jq; systemic: `python3` 3.9+, `git`, optional `ssh`/`gh` |
| `herdr-delegate` skill | the lead briefs and verifies, workers run as headless `pi --mode rpc` workers, `hd` runs each worker brief's Check and lists files outside its Scope | the `brief` skill (and `pr-risk` for reviews), Herdr, `python3` 3.9+, `bash` (for each worker brief's `Check:`, `red`, and Scope matching), `git` 2.31+, and the pi executor configured with a provider. |
| external skills | upstream skills used alongside llstack: `mattpocock/skills` (MIT) and `frontend-design` from `anthropics/skills` (Apache 2.0) | git or npx |
| harness setup | packages, extensions and settings for each chosen harness: [pi](harnesses/pi/INSTALL.md), [Claude Code](harnesses/claude-code/INSTALL.md), [Codex](harnesses/codex/INSTALL.md) | the harness binary |
| rules | the working rules in `rules/AGENTS.md`, for the user's global agent instructions | nothing |

The three skills replace `issue-workflow`. Offer them individually. On upgrade, identify the old link or copy in each lead's skill directory. Ask before moving it to the backup location in step 3. Verify that only the chosen names load.

Offer `herdr-delegate` only when step 1 found its requirements, or the user installs them now.

Also ask which harnesses are leads: the agents the user talks to directly, and for Claude Code, which profiles. Skills go to leads only; `hd` starts its workers without skills.

Done when the user has picked parts and leads.

## 3. Get the files

1. Ask where the clone should live (suggest `~/.local/share/llstack`) and run `git clone https://github.com/oglenyaboss/llstack <dir>`. When you are reading this file from a local checkout, use that checkout as `<dir>`. The links below point into it, so it stays at that path.
2. For each chosen llstack skill, link `<dir>/skills/<skill>` into `~/.agents/skills/` when a lead is pi or Codex (both read it). Claude Code skill linking is handled in [harnesses/claude-code/INSTALL.md](harnesses/claude-code/INSTALL.md). For any other agent, ask the user for its skills directory. When a skill of the same name already exists in any skill directory from step 1, show what it is and ask: replace or keep. Replace moves it to `<agent dir>/llstack-backup/<skill>`, outside the skills directory, so the agent does not load it twice.
3. Only when external skills were chosen: ask whether the user wants all of `mattpocock/skills` or a subset, and whether they want `frontend-design` from `anthropics/skills`. Install them globally into `~/.agents/skills/` from their upstream repos (for example via `npx -y skills add -g mattpocock/skills` and `npx -y skills add -g anthropics/skills --skill frontend-design`, or by cloning and linking the skill folders). Show the exact command before running it.

Done when `<dir>` is cloned and, if pi or Codex was chosen (or external skills were installed into `~/.agents/skills/`), `ls -l ~/.agents/skills/` shows every chosen llstack link resolving into `<dir>` and any chosen external skills present. (Claude Code-only skill links are checked in step 4.)

## 4. Harness setup

For each chosen lead harness, read and follow its own install guide:

- pi: [harnesses/pi/INSTALL.md](harnesses/pi/INSTALL.md)
- Claude Code: [harnesses/claude-code/INSTALL.md](harnesses/claude-code/INSTALL.md)
- Codex: [harnesses/codex/INSTALL.md](harnesses/codex/INSTALL.md)

Done when each chosen harness guide finishes its checks.

## 5. Delegation

Only when `herdr-delegate` was chosen.

1. The worker executor is pi for every role (`designer` and `ui-critic` are pi-only). Require pi to be configured with a provider. When it is not configured, stop and show what is missing.
2. When running inside Herdr, install the Herdr integration for pi if needed: when `herdr integration status` shows the pi integration missing, propose `herdr integration install pi`. Outside Herdr, skip this step and set an explicit `HD_SESSION=<id>` per lead shell.
3. Ask which model and thinking level the agents should use, which roles differ from that, and which models to fall back to when a provider fails. Write the answers to `${XDG_CONFIG_HOME:-$HOME/.config}/hd/config.json` in the format of the skill's [Configuration](skills/herdr-delegate/SKILL.md#configuration) section: `default` for every role, `slots` for the roles that differ (`researcher`, `reviewer`, `review-a`, `skeptic`, the optional experimental `advisor`, and the optional pi-only `designer` and `ui-critic`); a second strong reviewer slot from another family is opt-in per `pr-risk`; `fallback` for replacement models, `providers` for the pi extension each pi provider needs. pi model names stay as `pi --list-models` prints them. Credentials stay in pi's provider config. A researcher on pi needs a web-search extension in its slot's `pi_extensions` (for example `~/.pi/agent/npm/node_modules/pi-web-access/index.ts`); without one it does not spawn. When a lead's environment still sets the `HD_*` variables that carried harness, model, thinking or pi extensions before the config file (for Claude Code, the `env` object in each profile's `settings.json`), show where and propose removing them: `hd` refuses to spawn while they are set.

Done when `python3 -m json.tool "${XDG_CONFIG_HOME:-$HOME/.config}/hd/config.json" >/dev/null` exits 0, no lead's environment sets an `HD_*` variable from step 3, and either the Herdr integration state reads back (when using Herdr) or `HD_SESSION` is configured for standalone shells.

## 6. Rules

Only when rules were chosen.

Show `<dir>/rules/AGENTS.md` and ask which sections the user wants. Append the chosen sections to each lead's global instructions: pi `<pi dir>/AGENTS.md`, Claude Code `<config dir>/CLAUDE.md`, Codex `~/.codex/AGENTS.md`. Existing content stays as it is. When an existing rule contradicts one of ours, show both and let the user pick. When the user talks to agents in another language, offer to translate or add their own words to the action modes, keeping the stage boundaries intact: permission to explore, prepare and execute stay separate in any language, and an answer to a question put to the owner authorizes only what that question asked for — never the next stage by itself. A partial install (rules without the skills, or skills without the rules) keeps the same boundaries; it never turns an approval answer into permission to write code.

Done when each chosen file contains the chosen sections exactly once.

## 7. This repository

Only when `discovery`, `planning`, `delivery` or `pr-risk` was chosen and the user wants the current repository set up.

1. Risk table: copy `<dir>/skills/pr-risk/references/risk-tiers.example.yml` to `.github/risk-tiers.yml`, then agree on the paths with the user. High holds the paths where a wrong change hurts most: auth, payments, schema and migrations, the main data path, deploy, CI. Low holds docs, assets and tests outside High. `.github/risk-tiers.yml` itself stays in High.
2. Labels: read them with `gh label list --limit 200`. When the repo already uses its own names for these roles — including `ready-for-planning` and `ready-for-delivery` — record the mapping in the Workflow section instead of creating duplicates; the role names stay canonical and only the mapped string is applied. For each missing role, propose:

   ```sh
   gh label create needs-triage    --description "Captured, facts not checked yet"
   gh label create needs-info      --description "Waiting on an owner decision or a failed fact"
   gh label create ready-for-planning --description "Owner approved a specific product-spec revision; epic not planned yet"
   gh label create ready-for-delivery --description "Epic slicing, dependencies and coverage verified; the parent is not a work item"
   gh label create ready-for-agent --description "Facts checked, acceptance written, an agent can take it"
   gh label create ready-for-human --description "Ready, needs a human"
   gh label create wontfix         --description "Will not be done; reason in a comment"
   gh label create rework          --description "Redone, reverted or hotfixed after merge"
   ```

3. Workflow section: add it to the repo's agent instructions, `CLAUDE.md` when it exists, otherwise `AGENTS.md`. Fill it from the repo (CI config, package scripts, Makefile) and the user's answers:

   ```markdown
   ## Workflow

   - Decision owner: <name or role>
   - Base branch: origin/<default branch>
   - Labels: needs-triage, needs-info, ready-for-planning, ready-for-delivery, ready-for-agent, ready-for-human, wontfix, rework
   - Risk table: .github/risk-tiers.yml
   - Check before push: `<command>`
   - E2E for High changes: `<command>` | not set up
   - First hour after a High deploy: <what to watch> | not set up
   - Auto-deploy to live prod: yes | no
   - Worktree hooks: `.llstack/wt-setup`, `.llstack/wt-teardown` (update when deps, env, codegen, or test services change) | not set up
   - Reviewers: <model A> (review-a), optional <model B> (another family); strong: <model C> (skeptic)
   - GitHub Project: <owner>/<number> | none
   ```

   A command goes in only when you have seen the repo or its CI run it; anything else is `not set up`, and `skills/pr-risk/references/review-policy.md` governs how missing slots and live auto-deploy targets are handled.

Done when `.github/risk-tiers.yml` exists, every role has its canonical label or a recorded mapping to the repo's own string (never a duplicate pair), and the Workflow section has a value or `not set up` on every line.

## 8. Verify

- Every llstack skill link: `ls <link>/SKILL.md`, and `readlink <link>` names a path inside `<dir>`, not another agent's skills directory (two directories linking to each other form a loop that no agent can read).
- Every chosen external skill: `ls <skill>/SKILL.md` succeeds, and if it is a symlink, `readlink <skill>` resolves to its upstream clone without looping back to another agent's skills directory.
- Every pi extension link (when pi was chosen): `readlink <link>` resolves inside `<dir>/harnesses/pi/extensions/`.
- `herdr-delegate`: inside Herdr, `<dir>/skills/herdr-delegate/hd` with no arguments prints its usage.
- `pr-risk`: in a git repository, run it through the link, the path agents will use: `python3 <link>/scripts/risk.py --base origin/HEAD`, adding `--config <link>/references/risk-tiers.example.yml` when the repository has no `.github/risk-tiers.yml`. It prints a tier, or `empty diff: nothing to classify` on a clean branch. Silence means it did not run.
- For each settings/config file you touched, assign its path to `file` (quote it if the path has spaces), run `python3 -m json.tool "$file" >/dev/null`, and expect exit 0.

Then tell the user what went where, the backup paths, any pi packages newly installed (for later `pi remove` if needed), what was skipped, and that the skills appear in the next new session.

## Update and remove

- Update: let every `hd` command on the lead side finish first, including an `hd ask`, `hd wait` or Check that is already waiting. `hd stop <name>` stops an agent's worker but does not stop a command waiting on it. Then `hd stop <name>` each running pi agent, `git -C <dir> pull`, and `hd resume <name>` to bring pi agents back. Retired Codex sessions cannot be resumed: preserve any needed context, update `config.json` to `"pi"`, and spawn fresh pi agents instead. The links pick up the changes (`pi update` for pi packages). If an older install linked `<dir>/pi/extensions/astra-guidance.ts`, repoint that symlink to `<dir>/harnesses/pi/extensions/astra-guidance.ts`.
- Remove: run `pi remove <source>` for each pi package installed during setup, delete the links and the clone, move items back from `llstack-backup/`, restore `*.bak-llstack` config files (and delete newly created config files that had no backup), and remove the rules sections you appended.
