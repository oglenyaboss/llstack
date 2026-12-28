---
name: delivery
description: "Use when asked to implement a prepared epic, execute a ready GitHub issue or batch, or verify and accept the assembled result. A label alone never starts work."
---

# Delivery

Execute the requested work and prove the agreed outcome. A clear small fix can go directly to a PR. Do not register ready work again.

## Start from the request

Read the project's Workflow for label mapping, base, checks and permissions. For “Implement #N”, read the issue and its current agreements, not earlier chat.

- **Single task or batch:** take only the authorized `ready-for-agent` work.
- **Epic:** check the approved revision, locked decisions, non-goals, scenarios, coverage, dependencies and acceptance mode. For a new epic require a verified plan matching the approval and `ready-for-delivery`. If they disagree, identify the gap before dispatch. For a legacy epic use its existing contract without demanding new labels or registration.

In Pi with goal tools, only when the user explicitly asks to **implement the whole epic**, call `get_goal` after checking the contract and before dispatch. Reuse a matching active goal. If none is unfinished, call `create_goal` with the epic reference, agreed outcome, exclusions, user constraints and exact stopping point. Never replace an unfinished goal on your own; resume a `blocked` goal only with `update_goal active` after a fresh delivered interactive answer removes the blocker (judge meaning, not keywords), never automatically or from other statuses. A label, individual task, batch, plan or review does not start a goal. Without these tools, follow the same workflow below.

Never claim a container. Select only open, unassigned, executable children of this epic with no open blockers. Verify membership and native dependencies; a failed lookup is not zero blockers. For assembled branches and concurrent work follow [parallel waves](references/parallel-waves.md).

## Claim and check

Claim each selected task with `gh issue edit "$N" --add-assignee @me`. Immediately verify `git rev-parse --verify <BASE_SHA>^{commit}` and compare Scope and Context paths with `git diff --name-only <BASE_SHA>..HEAD -- <paths>`.

On a matching commit or successful empty diff, reuse the issue's Goal through Check without recon. Otherwise verify affected facts at the current base; verify them all if the SHA or diff is unusable. Record the checked SHA. Release the claim if work stops without a PR.

## Live epic status

When executing an epic, keep a pinned status comment on the parent epic issue updated in-place (never edit the epic `body` for status) via `scripts/epic_status.py` next to this skill:

- Pass `--epic <EPIC_N> --issue <TASK_N>` to `hd spawn` so active local workers link deterministically to their epic task.
- Sync at key checkpoints (wave start, task claim/finish, PR open/merge, final wrap-up): `python3 <this skill's directory>/scripts/epic_status.py sync --epic <EPIC_N> --best-effort`.
- While active workers are running, start the self-stopping periodic watcher once per epic: `python3 <this skill's directory>/scripts/epic_status.py watch --epic <EPIC_N> --interval 180 --best-effort`. It acquires a per-epic lock, skips `PATCH` when nothing changed, and exits automatically once no live local workers remain.

## Independent PR waves (`scripts/leaf_run.py`)

For lead-selected independent PR leaves, run one wave through the stdlib-only dispatcher next to this skill instead of hand-driving each `hd` wait:

- Manifest JSON: a `leaves` list; each leaf carries `id`, `name`, `issue`, `brief` (or `brief_text`), recorded `base_sha`, `scope`, `context`, optional `spec` and `require_red`.
- Invoke (tool paths are required explicit arguments, never discovered from a sibling skill): `python3 <this skill's directory>/scripts/leaf_run.py --manifest <leaves.json> --base <B> --hd <hd> --review-pack <review_pack.py> --review-brief-template <review-brief.md> [--epic N] [--concurrency N]`. It resolves `--base` to its commit SHA and uses that pinned SHA everywhere, verifies each `BASE_SHA` against it on Scope+Context paths first (stale leaves are marked `stale_base` and never spawned), launches the valid workers concurrently (serializing only `hd wt create`), gates each worker on the durable `hd result --json` payload, then branches on the review-pack tier: `low` stops with a compact evidence packet; `medium`/`high` run one `review-a` pass in a single mixed `hd wait --any` loop and stop at `ready_for_lead` only when the worktree tree still equals the worker's durable `tree_snapshot` and the reviewer payload is present with ran, non-skipped claims.
- Resume an interrupted wave with `python3 <this skill's directory>/scripts/leaf_run.py --resume <wave-id>` (the persisted `hd`, `review-pack` and template paths, repo and pinned base SHA are reused; pass the flags only to override them); persisted state under `${XDG_CACHE_HOME:-$HOME/.cache}/llstack/leaf-run/<wave-id>.json` reconciles submitted `ask_id`s without re-sending briefs.
- Boundary: the dispatcher never auto-fixes review findings, commits, pushes, opens PRs, or lands. It stops at `ready_for_lead` (or a halted leaf state) so the lead reviews the full diff and tests before any land step.

## Keep the promise

Keep significant decisions in the parent or task: author, change, reason and consequences for checks.

- **Inside scope:** repair stale facts, restore missing agreed work and make reversible technical choices yourself. Keep acceptance at full strength.
- **Changed promise:** pause only dependent work, release the claim and mark it `needs-info`. Bring the owner one question with facts, options and a recommendation. Preserve the prior revision. After the answer update only affected tasks, coverage and checks.
- **Missing access or permission:** name the blocked action. Continue safe independent work. Never substitute a mock for a required live check.

## Prove the result

Use [verification and acceptance](references/verification.md) for implementation checks, PRs, integration and closure. Test the original journey on the assembled build, including how it could appear to pass while broken. Report what now works, evidence, remaining gaps, exclusions and significant decisions. Green child PRs alone never close an epic. For a matching active goal, call `update_goal` with `complete` only when the evidence covers the requested endpoint. Reuse valid checks and respect review limits. If only an owner decision, permission or access remains, report what is missing and mark the matching goal `blocked`.
