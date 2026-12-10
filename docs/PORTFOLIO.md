# Proving Ground — Portfolio and Evidence Plan

## Evidence status (2026-12-10)

| Evidence item | State |
|---|---|
| Harness validity (gold/empty/tamper, scorer isolation) | **Present on synthetic data**: controls CLI, CI `container-controls`, live image-bound run with gold 2/2, empty 0/2, tamper 0/2 |
| Reliability (worker kill/retry, one authoritative result) | **Present**: `test_recovery.py`, CI `platform-runtime` |
| Statistical validity | **Present as simulation**: `docs/STATS.md`; says nothing about any agent |
| Agent comparison on a pinned real suite | **Absent**: only synthetic mock agents; no real agent, dataset or paid provider |
| Cost with a real price table | **Absent**: mock pricing only |
| CI gate | **Partial**: ran on a real GitHub runner on synthetic data (`action-integration`); no real PR comment |
| Failure-label agreement | **Absent**: no human labels |
| Queue-only benchmark | **Present, queue only** (`docs/BENCHMARKS.md`); not agent throughput |

Résumé-safe wording today (synthetic scope, no agent-quality claim): "Built and verified a sandboxed agent-evaluation
platform with leased workers, image-bound hidden-test scoring and a paired-statistics regression gate on a synthetic
suite." Anything about a real agent, benchmark score, cost saving or classifier agreement must wait for retained artifacts.

## The reviewer promise

In a few minutes, a reviewer should be able to see an agent change evaluated on matched tasks, inspect which tasks flipped and why, understand the uncertainty and cost, and reproduce the verdict from saved artifacts.

## 60–90 second demo storyboard

| Time | Show | Evidence |
|---|---|---|
| 0–12s | Start a candidate agent evaluation from CLI or CI | Agent version, suite version, budget, seeds, fixed task set |
| 12–28s | Show workers processing isolated trials | Queue/lease status and resource caps; one trial trace link |
| 28–48s | Compare base and candidate | Paired estimate, uncertainty, MDE and cost change |
| 48–68s | Open a task that changed outcome | Both attempts, patch, scorer output and redacted trajectory |
| 68–82s | Show gate verdict | Versioned policy, reason, and pass/fail/inconclusive state |
| 82–90s | Show reproducibility command/artifact manifest | Exact suite, commit, image, analysis version and report location |

Only use real artifacts from actual runs. A synthetic suite can demonstrate harness behavior but must be labeled synthetic, not an agent benchmark result.

## Evidence to publish

1. **Harness validity:** known-good and negative-control patch results; scorer isolation; tamper rejection.
2. **Reliability:** worker-kill/retry traces, infrastructure-vs-agent status counts, duplicate-result invariant evidence.
3. **Statistical validity:** method note; hand-worked fixtures; simulation false-positive and power behavior with seed/count; MDE assumptions.
4. **Agent comparison:** pinned suite and task IDs, paired seeds, task-level flips, uncertainty, exclusions, flakiness, model/provider and budgets.
5. **Cost:** per-trial and per-resolved-task costs with price-table date; any cassette savings measured separately.
6. **CI:** base cache identity, candidate workflow, gate policy/version, and an example of inconclusive output.
7. **Failure learning:** one real harness bug or agent failure and its regression test/analysis, if observed.

## Résumé templates after verification

Fill placeholders only from retained artifacts. Narrow the wording to the exact scope and omit any bullet whose evidence is missing.

- Built **Proving Ground**, a sandboxed coding-agent evaluation platform using **[actual stack]**, running **[N] trials** across **[suite/task scope]** with lease-based recovery and per-trial **[measured cost/time]** caps.
- Implemented paired **[method]** comparisons and an MDE report; on **[suite and sample]**, measured **[result and interval]** while identifying **[task flips/uncertainty]**.
- Added a CI regression gate that evaluated **[N] matched tasks/seeds** and reported **[quality/cost]** with an **[observed limitation]**; reproducible report: **[link/artifact]**.
- Calibrated **[failure classifier, if built]** against **[N] human-labeled trajectories**, achieving **[measured agreement metric and interval]** on the named label set.

Never claim distributed scale, cost savings, agent improvement, classifier agreement, benchmark-wide performance, or a passing CI gate unless it was measured and can be reproduced. A negative or inconclusive result can support a strong engineering story when the methodology and limitations are clear.

## Interview questions to prepare for

- Why paired task/seed comparisons? What are the discordant outcomes in your 2×2 table?
- How did you calculate MDE, and what assumptions does the calculation make?
- Why can an insignificant result not establish equivalence?
- How did gold patches and negative controls validate your scorer?
- How does a worker crash avoid losing or double-counting a trial?
- What counts as an infrastructure failure, and how is it separated from agent quality?
- How did you detect flaky tasks and decide what to do with them?
- What can your trace reveal, and what sensitive data must it not contain?
- What is the strongest claim your evidence supports, and where does it stop applying?
