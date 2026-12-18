# Systemic retro (`/retro --week`)

Periodic, cross-repo retrospective over a time window. `/retro --week` means the last 7 days; `/retro --since <window>` names another window (`7d`, `30d`, or an ISO timestamp — whatever `collect.py --since` accepts). Everything here reads telemetry and writes one report file; it edits no repo, skill, or rule until the owner approves.

## 1. Collect both windows

Run sync first, then the report. `<skill-dir>` is the directory holding this skill's `SKILL.md`.

```sh
python3 <skill-dir>/scripts/collect.py sync --since <window> --compare-prev
python3 <skill-dir>/scripts/collect.py report --since <window> --compare-prev --format json --packet-out <packet-path>
```

- `--compare-prev` on **sync** is not optional: it widens the collected lookback to the previous window of the same length. Without it, a fresh database holds only the current window and there is nothing to compare against.
- If you override the database path instead of using the default `${XDG_STATE_HOME:-$HOME/.local/state}/llstack/retro.db`, pass the same `--db <path>` to both `sync` and `report` (`report` does not read `db_path` from `retro.json`).
- Sync loads local sources plus any configured SSH remotes, then git/GitHub outcomes. Report reads the store and loads both the current window, the previous window, and the prior `retro-log.jsonl` history — including on a fresh DB, where the retro log is the only prior-week record.
- `--packet-out <packet-path>` writes the redacted packet: bounded excerpts with credentials stripped, carrying concrete record IDs you cite in step 2. Keep the packet outside every target repo.

## 2. Reconstruct findings from the packet

Work from the packet, not from memory of the sessions.

- **Multi-repo:** fan out parallel read-only scouts, one per repo, each scoped to that repo's packet slice. Merge their findings; do not let a scout edit anything.
- **Evaluator:** prefer a separate evaluator model, different from the dominant executor model in the window, to judge the packet. The model that made the decisions should not grade them.
- **Evidence rule:** every finding cites concrete packet record IDs by record type (`evidence_ids` on rework items, `pr_id` / `hd_event_ids` / `lead_session_ids` on tasks, `event_id` / `ask_id` on anomalies and notes/friction, `turn_id` on lead-turn excerpts, `review_key` on reviews, `entry_key` on retro-log entries). A claim with no concrete packet ID is marked `unknown` — stated as unknown, never smoothed into a plausible story.

Look for, in this order:

1. **Unhobbling / gate-pruning candidates** — friction that no longer buys anything: `rejected` events, `autofix_history` repeats, `check_timed_out`, and `red_skip_reason` clusters. For each gate, check whether the defect it guards is still caught some other way before proposing removal.
2. **Outcomes** — final outcomes and Keep Rate per repo, and week-over-week movement against the previous window.
3. **Attention anomalies** — where the owner's or lead's attention went: decision requests, rework, escalations.
4. **Economics anomalies** — tokens, cost, and latency outliers against the previous window, and model/role fit (strong models on mechanical work, cheap models on judgement calls).

## 3. Write the report and digest

Write `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-reports/YYYY-Www.md` (ISO week of the window end). Re-running in the same week overwrites the same file idempotently; never append a second report for the same week.

Present a digest readable in 5 minutes: outcomes vs previous week in a few lines, then **at most 3 ranked proposals**, each at the lightest layer that prevents recurrence (Phase 2 ladder in `SKILL.md`, targeted mode step 5): one-off slip → leave it; no-op → delete; mechanical → deterministic check; missing orientation → pointer or read access; workflow/model-fit → orchestration change; judgement call → reviewer rule; always-on instructions → last resort.

**Zero edits before approval.** Until the owner explicitly approves, make no edits to any target repo, skill, or rule — the report and digest are the whole output.

## 4. Apply approved proposals and log provenance

After explicit owner approval, apply exactly the approved edits, verify them with each repo's own check, then append one compact JSON line to `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-log.jsonl` (creating parent directories if needed):

```json
{"date":"YYYY-MM-DDTHH:MM+ZZZZ","repo":"<repo>","models":["<model>"],"sessions":[],"findings":[{"what":"...","reason":"..."}],"applied":[{"what":"...","ref":"<commit|PR|path>"}],"rejected":[{"what":"...","reason":"..."}],"open":[{"what":"...","reason":"..."}],"baseline_metrics":{"<metric>":0}}
```

Record every model that produced findings or applied edits in `models`. `baseline_metrics` is optional human/audit provenance (e.g., headline asks, Keep Rate, cost for that week); `collect.py report --compare-prev` computes numeric deltas from store telemetry (reporting `missing` / `null` deltas when prior telemetry is absent) and extracts prior `applied` items from `retro-log.jsonl` rather than falling back to `baseline_metrics`. The log stays append-only; the weekly report is the only file overwritten.

## 5. Portable setup

`collect.py` needs `python3` 3.9+ and `git`; SSH remotes need `ssh`, GitHub collection needs `gh`. Configuration lives at `${XDG_CONFIG_HOME:-$HOME/.config}/llstack/retro.json`:

```json
{
  "host": "<host-name>",
  "repo_roots": ["~/checkouts"],
  "include_repos": [],
  "exclude_repos": [],
  "paths": {
    "hd_cache": "~/.cache/herdr-delegate",
    "pi_sessions": "~/.pi/agent/sessions",
    "retro_log": "~/.local/share/llstack/retro-log.jsonl"
  },
  "remotes": [
    {
      "name": "<remote-name>",
      "ssh": "user@remote-host",
      "collector_cmd": "python3 ~/llstack/skills/retro/scripts/collect.py"
    }
  ]
}
```

- `db_path`: omit to use the default `${XDG_STATE_HOME:-~/.local/state}/llstack/retro.db` shared by `sync` and `report`. If you set a custom DB path, pass the same `--db <path>` flag to both `sync` and `report`. Values in `retro.json` expand `~`, not shell variables.
- `repo_roots`: directories scanned for local git checkouts. `include_repos` / `exclude_repos`: repo keys (`org/repo`, or a bare local name) to keep or drop; empty lists mean no filtering.
- `paths`: per-source locations. Any of `hd_cache`, `pi_sessions`, `agy_dir`, `codex_dir`, `opencode_db`, `retro_log` may be overridden; unset ones use XDG / harness defaults (`XDG_CACHE_HOME`, `XDG_DATA_HOME`, etc.).
- `remotes`: SSH hosts to sync from. `collector_cmd` is the command run on the remote host (it must print the same export bundle `collect.py export` produces); point it at wherever the skill is linked on that host.

Fill in your own host name, checkouts, and remote targets — the placeholders above are the portable shape, nothing in `collect.py` assumes them.
