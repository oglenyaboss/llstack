# Parallel execution, DAG decomposition, and fast review in coding harnesses

Researched on 2026-12-02 as input for reducing wall-clock latency in `llstack` (`issue-workflow`, `herdr-delegate`, `brief`, `pr-risk`). Three parallel `hd` researchers ran against primary sources (2024–2026 arXiv papers and production harness docs/blogs); code references to this repo are at commit `3206bc4`. Claims carry the support and confidence level reported by the researchers; nothing was extrapolated beyond the cited sources.

## 1. Parallelism and DAG decomposition on real repositories

The empirical literature splits into two regimes:

- **Generation-dominated, single-shot tasks (no test loop):** DAG-layer scheduling with upfront conventions and a serial-vs-parallel cost rule delivers real speedups — **2.0–2.2× throughput** (abstract claims 2.6× wall-time) with flat quality ([SquidAgent, NeurIPS 2026](https://arxiv.org/abs/2610.08647)).
- **Test-executing multi-file repository tasks:** three independent primary studies find **no wall-clock reduction** from splitting one repository task across parallel agents, while cost rises **2.3–3.8×**:
  - [CAID (arXiv 2603.21489)](https://arxiv.org/abs/2603.21489): higher pass rates on Commit0-Lite (53.1 → 59.1 Sonnet 4.5; 42.3 → 57.0 MiniMax 2.5) and PaperBench (57.2 → 63.3), but runtime rose **2.3–2.5×** on Commit0-Lite and +15% on PaperBench. Authors state directly: *"wall-clock runtime is not substantially reduced despite parallel execution… integration remains sequential and test-gated."*
  - [When Sub-Agents Work in Parallel (arXiv 2610.10263)](https://arxiv.org/abs/2610.10263) (2,124 executions, $20.7k): mean runtime **increased in 14 of 15** agent×benchmark cells (e.g., Claude Code on SWE-bench Verified: 27.8m concurrent vs 17.5m sequential). Concurrent was ≥20% faster in only 12.6% of mutually solved tasks; resolution shifted between −11.9pp and +2.3pp (scaling upward only on very large implementations such as LoopsBench +14.3pp).
  - [When Are Parallel Subagents Effective for Coding? (arXiv 2611.33893)](https://arxiv.org/abs/2611.33893): wall-clock parity at 2.6–3.8× cost; at equal cost, single-agent ≥ multi-agent. Two runs of the same setup differ by ~7 points (sign flips on 10/30 tasks), so single-run A/B tests are uninformative.

### Degradation thresholds and failure taxonomy

1. **Failure taxonomy (804 annotated instances, κ=0.77, [arXiv 2610.10263](https://arxiv.org/abs/2610.10263) Table 4):**
   - **Shared state & merge — 33.2%** (deliverable overwrites 14.9%, same-file collisions 5.2%, environment contamination 6.7%, unisolated writes 3.2%).
   - **Execution governance — 29.0%** (wrong start/join timing 20.6%, early termination 15.9%, failure propagation 5.2%).
   - **Task orchestration — 28.5%** (load imbalance / stragglers 20.6%, fan-out budget exhaustion 19.2%, pseudo-concurrency 5.8%, missing owner 2.0%).
   - **Global context / missing interface contracts — 9.3% total, only 0.6% missing interface contracts.**
2. **Worktree isolation is load-bearing:** in [CAID](https://arxiv.org/abs/2603.21489) Table 3, soft instruction-only isolation in one checkout dropped PaperBench below single-agent (57.2 → **55.5**), whereas git worktrees raised it to **63.3**.
3. **Non-monotonic concurrency ceiling:** CAID improves 2 → 4 engineers on Commit0 and **degrades at 8**; PaperBench gains nothing beyond 2.
4. **Coupling breaks and unowned seams ([arXiv 2611.33893](https://arxiv.org/abs/2611.33893)):** in extended runs, **2/30** multi-agent runs ended non-building vs **0/38** single-agent. In **14/15** multi-agent coupling breaks, the agent's own follow-up tests passed because they never exercised the broken cross-module seam.
5. **Selective parallelization beats always-parallel ([SquidAgent](https://arxiv.org/abs/2610.08647)):** parallelize a layer only when `Σ cost_i > max cost_i + alignment_cost` (with safety factor α ≈ 1.9); de-parallelizing a cross-referencing layer *increased* throughput (34–41 → 45–51 words/s).

## 2. Production coding-agent harnesses (2025–2026)

| System | Isolation | Concurrency band | Shared-hotspot & integration pattern | Source |
|---|---|---|---|---|
| Claude Code | `claude --worktree` + experimental agent teams (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, off by default) | 3–5 teammates | Strict file ownership per teammate ("two teammates editing the same file leads to overwrites") | [agent-teams](https://code.claude.com/docs/en/agent-teams), [worktrees](https://code.claude.com/docs/en/worktrees) |
| Anthropic (research & C compiler) | Bare repo + task lockfiles (16 Claudes) | 3–5 research (~15× tokens); 16 compiler | 16 agents collapsed to 1 on a single kernel bug until GCC oracle made work divisible; merge conflicts resolved by authoring agent | [multi-agent research](https://www.anthropic.com/engineering/multi-agent-research-system), [C compiler](https://www.anthropic.com/engineering/building-c-compiler) |
| Cognition (Devin) | Manager Devin → child Devins | Narrow | 2025 critique still holds for parallel writers; 2026: *"writes stay single-threaded"* inside a task, parallelism buys intelligence (clean-context review, escalation) | [Don't Build Multi-Agents](https://cognition.com/blog/dont-build-multi-agents), [What's Actually Working](https://cognition.com/blog/multi-agents-working) |
| Cursor 2.0 / scaling | Git worktrees / cloud VMs | 8 per prompt; hundreds only with verifiable oracle | Lock-file coordination degraded 20→2–3 effective; **dedicated integrator role deleted** (became a bottleneck); workers resolve conflicts | [Cursor 2.0](https://cursor.com/changelog/2-0), [scaling agents](https://cursor.com/blog/scaling-agents) |
| OpenAI Symphony / Harness | Deterministic per-issue workspace | Default 10 (`max_concurrent_agents`) | Independent PR per issue (`land` skill); Harness post uses minimal blocking gates + short-lived PRs ("corrections are cheap, waiting is expensive") | [Symphony SPEC](https://github.com/openai/symphony/blob/main/SPEC.md), [Harness engineering](https://openai.com/index/harness-engineering/) |
| Gas Town (Yegge) | Git worktree per worker (polecat) | 4–10 chaotic without queue; claims 20–30 with Refinery | Bors-style bisecting merge queue (Refinery) + **epic integration branch** landing to `main` via one verified `--no-ff` merge | [Gas Town](https://github.com/steveyegge/gastown), [integration branches](https://github.com/steveyegge/gastown/blob/main/docs/concepts/integration-branches.md) |

### Rolling out breaking harness/workflow changes safely

Primary sources do **not** document shadow-running a new issue workflow on live issues. Documented practices are:

1. **Opt-in / experimental gate** (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, Symphony's repo-owned versioned `WORKFLOW.md` preview).
2. **Deterministic + small eval suite** (Gas Town's 94-case `gt-model-eval` Promptfoo suite; Anthropic's ~20 real-usage query eval + human review; Symphony Docker live-e2e).
3. **Multi-run evaluation** (required by `2611.33893`'s ~7-point single-run noise floor) and gradual traffic/scope shift ([rainbow deployments](https://www.anthropic.com/engineering/multi-agent-research-system)).

## 3. Speeding up code and spec review

- **More packed context monotonically degrades review quality:** [SWE-PRBench (arXiv 2603.26130)](https://arxiv.org/abs/2603.26130) (350 human-annotated PRs × 8 frontier models) found monotonic degradation from diff-only to full context despite AST function context, import graphs, and test signatures — driven by `Type2_Contextual` collapse (attention dilution). A structured **2,000-token** diff+summary prompt beat a **2,500-token** richer prompt on all 8 models. Diff-only recall itself is only 15–31%.
- **Generic repo docs hurt; task-aligned context helps:** [Beyond More Context (ISE/CBSoft 2026)](https://cbsoft.sbc.org.br/2026/data/papers/workshops/Beyond%20More%20Context%20Evaluating%20Static%20and%20Agent-Based%20Repository%20Context%20in%20LLM-Based%20Code%20Review.pdf) (144 PRs) found generic repo Markdown concatenation hurt C1 F1 by 13.88pp, while task-aligned issue/PR + before/after context (C8) helped (+4.24pp). Shallow tool loops added +24.7–26.6% latency and cut recall (63.9% → 44.4%).
- **Rigid pre-packed pipelines miss multi-hop defects; prefix caching flips the token-cost curve:** [Greptile v3](https://www.greptile.com/blog/greptile-v3-agentic-code-review) moved from a rigid flowchart (v2) to a bounded search loop because v2 could not follow nested calls into a 3rd file; upvote ratio rose +256%, action rate 34.75% → 59.24%, and **~3× context tokens ran at 75% lower cost** via prompt cache hits (vendor metrics; recall unmeasured).
- **Pre-hoc tiered routing does not work:** [Knowing When a Cheap Model Is Enough (SPLASH '26)](https://dl.acm.org/doi/10.1145/3837729.3839585) (601 real PRs) found 38–49% oracle cost savings at equal coverage, but **every pre-hoc predictor** (PR metadata, human difficulty labels, and the cheap model's own review) performed at chance (**AUC ≤ 0.55**).
- **Multi-turn review adds noise; clean-context review beats self-review:** [Cross-Context Review (arXiv 2603.12123)](https://arxiv.org/abs/2603.12123) and [More Rounds, More Noise (arXiv 2603.16244)](https://arxiv.org/abs/2603.16244) (abstract-level leads). [BitsAI-CR (FSE '25)](https://arxiv.org/abs/2501.15134) wins precision via a binary post-filter stage rather than larger prompts.

## 4. Missing evidence and contradictions to respect

- **No measured merge-conflict rate** exists in any 2024–2026 git-worktree multi-agent paper (CodeCRDT's "15–30%" is uncited).
- **No empirical evaluation of merge queues, stacked PRs, rebase/cherry-pick strategies, or cross-branch pipelined review** (reviewing branch A while implementing branch B).
- **No turns-to-convergence measurement** for pre-packed review context vs ripgrep tool loops, and thin primary literature on spec review specifically.
- **No published review-bottleneck curve** relating concurrent writer count N to human review latency.

## 5. Implications for `llstack`

1. **Layer 1 (safe, non-breaking speedups):**
   - Skip redundant recon scouts on `ready-for-agent` issues when `git diff --name-only <BASE_SHA>..HEAD -- <Scope+Context>` is empty.
   - Enforce targeted test runs during worker iteration and a single full `Check:` before `STATUS: done`.
   - Build a **strictly budgeted, task-aligned `review_pack.py`** (no generic docs, no full-file dumps, stable section order for prompt caching) paired with a narrow `codemode` (`Promise.all`) escape hatch for multi-hop call chains.
   - Keep **one strong reviewer** rather than static Medium/High model down-routing (SPLASH '26 AUC ≤ 0.55).
2. **Layer 2 (breaking workflow change — opt-in branch + multi-run validation before `main`):**
   - Parallelize **independent issues / strictly disjoint file-ownership leaves** via `hd wt` + `hd wait --any`, capped at **N = 2–4** concurrent writers; apply SquidAgent's rule to keep tightly-coupled layers serial.
   - Assign an explicit **seam/integration owner**; let the authoring worker resolve merge conflicts in its own worktree rather than creating a bottleneck integrator agent.
   - Pipeline review of finished branches alongside active workers in other worktrees (`hd wait --any` over workers + reviewers together).
   - Validate on **3–5 real tasks** against baseline `journal.jsonl` / `pi` telemetry (wall-clock, lead/reviewer turns, merge conflicts, coupling breaks, `$`) before making it default.
