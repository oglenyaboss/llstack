Goal: an independent code review of branch <BRANCH> against <BASE>, as a ranked list of verified defects with file:line.

Context (read first):
- Review pack: <path to review-pack.md from review_pack.py, or "none"> (read first; use tools only for targeted multi-hop checks beyond the pack). Generate it with `<pr-risk skill dir>/scripts/review_pack.py --base <BASE>` for committed changes, or add `--worktree` for a pre-commit working-tree review (staged, unstaged and non-ignored untracked changes; the real git index is not mutated).
- Diff under review: default committed mode `git diff <BASE>...HEAD`; `--worktree` pre-commit mode: the merge-base-to-working-tree diff in Section 4 of the pack (`git diff $(git merge-base HEAD <BASE>)` plus staged and non-ignored untracked changes). `git log --oneline <BASE>..HEAD` for the commit story in both modes. <Generated files, fixtures, disposable sketches: name them here as "skim, do not review line by line">. Shipping UI `View` components and shared primitives are never skimmed — review them against the issue and project UI contract. An optional `ui-critic` consult never replaces this review and earns no review credit.
- Risk tier: Section 1 of the review pack in both modes (committed pack by default, `--worktree` pack for a pre-commit review; fall back to the project's classifier only when no pack is used). <low/medium/high with the files that set it, or "none">. On high, spend the depth on those files first.
- Spec / plan / prototype / issue: <paths or issue numbers, or "none">. The issue's decisions and acceptance criteria are the spec for A5.
- Batch: <a table `issue → commit sha → acceptance criteria`, or "none">. For a batch, A5 runs per commit (`git show <sha>` against its issue), then check seams between commits in the whole diff (A1).
- Recurring findings: <the project's list, e.g. docs/agents/recurring-findings.md, or "none">. Check every changed file against each.
- Verification already run: <path to verified `sk` test/build output, or "none">. When a verified `sk` run is named, reuse it; do not re-run full suites that already passed — run only targeted repro scripts or single-file checks needed to prove a finding.
- Project rules / contracts: <CLAUDE.md / AGENTS.md sections and contracts doc path, or "none">.
- Focus areas: <dirs or risky paths that carry the change>.

Review axes (A1–A7), impact check across usages outside the diff, evidence format, and payload shape live in [../../herdr-delegate/roles/reviewer.md](../../herdr-delegate/roles/reviewer.md) (`hd` reviewers receive it automatically; pass it alongside this brief for standalone subagents or other CLIs).
Done when: OUTPUT_FILE ranks verified findings high → low (or `No findings.`), lists checked areas and impact checked; SUMMARY gives counts per severity and the top 3 one-liners.
