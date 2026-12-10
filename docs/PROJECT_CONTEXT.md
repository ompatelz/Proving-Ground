# Proving Ground — Project Context

**Status (2026-12-10):** the original design below is largely **implemented** and verified on synthetic data; it is kept
for intent and vocabulary. For what actually exists use [PROJECT_STATUS.md](PROJECT_STATUS.md) and
[RELEASE_AUDIT.md](RELEASE_AUDIT.md). **No measured result about a real agent exists.** Sections that say "proposal" or
"V1" describe the plan, not the final system (for example the object store was replaced by bounded PostgreSQL
artifacts, and the dashboard polls instead of using SSE).

## One-line pitch

Proving Ground is a self-hosted platform that runs coding agents against versioned task suites in isolated sandboxes, captures full useful trajectories and cost, and detects quality or cost regressions with statistically sound paired comparisons.

## Problem

Agent builders regularly change prompts, models, tools, context strategies, and code without reliable evidence that the change helped. A single aggregate pass rate hides which tasks flipped, why runs failed, how much the change cost, and whether the apparent gain is sampling noise. Large benchmark suites can be slow and expensive, so teams may run them rarely or on samples too small to support their claims. Prompt or tool changes also often lack an automated quality gate in CI.

Proving Ground makes agent evaluation repeatable, cost-bounded, inspectable, and suitable for regression review.

## Thesis and falsifiable claims

**Thesis:** Agent changes deserve the same rigor as code changes: reproducible runs, matched comparisons, declared regression policy, cost accounting, and trajectory-level failure analysis.

Test these claims rather than assuming them:

1. Paired comparisons on the same tasks and seeds can detect meaningful regressions more efficiently than comparing two unrelated aggregate pass rates.
2. Given a suite size and baseline rate, the platform can state its uncertainty and minimum detectable effect so users know which gains it cannot resolve.
3. Failure categories derived from trajectories can help explain regressions; any automated classifier must be calibrated against human labels before agreement is claimed.
4. A CI gate can catch declared quality or cost regressions while making its uncertainty and limitations visible.

## Audience and use cases

- **Agent developer:** run an ablation, compare versions, find which tasks flipped, and inspect the relevant trajectories.
- **Team lead:** review a pull request with a small, repeatable evaluation and a clear quality/cost verdict.
- **Researcher:** import a documented suite, compare configurations, and export task-level results for analysis.
- **Owner/interview reviewer:** inspect whether the harness is valid, the statistics are appropriate, and conclusions match evidence.

## Product boundaries

### V1 goals

- Evaluate coding agents using one common adapter contract.
- Run reproducible trials on pinned task/repository states inside isolated containers.
- Capture patches, logs, structured traces, cost and trial status.
- Distinguish infrastructure failure from agent failure and safely recover expired worker leases.
- Score captured patches in a fresh environment.
- Compare matched agent versions with paired outcomes, uncertainty, cost and task-level trajectory links.
- Provide a CLI/API and a simple results surface; add CI gating after core reliability is proven.

### Non-goals for v1

- Beating commercial frontier agents or claiming universal agent rankings.
- General-purpose experiment tracking for arbitrary ML training.
- Evaluating non-coding agents.
- Multi-tenant SaaS, billing, or a polished enterprise dashboard.
- Treating an LLM-as-judge score as ground truth without human calibration.
- Automatically promoting agent changes without an explicit policy and review.

## Core concepts

| Concept | Meaning |
|---|---|
| Suite | Immutable, versioned set of tasks and its provenance. |
| Task | Repository snapshot, issue, environment, allowed budget, scorer/tests, timeout, and tags. |
| Agent version | Immutable adapter/image/config/prompt/tool/model identity for a run. |
| Run | One agent version evaluated against a suite and declared seeds/budgets. |
| Trial | One `(run, task, seed)` execution; primary unit of scheduling and task-level scoring. |
| Attempt | A worker execution attempt for a trial; retried infrastructure attempts remain visible. |
| Trajectory | Ordered, redacted record of model-visible responses, tool calls/results, timings, and costs. Do not store hidden chain-of-thought. |
| Comparison | Paired analysis between two runs over the same task/seed pairs. |
| Gate | Versioned rule that maps comparison evidence to pass, fail, or inconclusive. |

## V1 architecture proposal

```text
CLI / API / CI action / simple dashboard
                 |
          FastAPI service -------- PostgreSQL (suites, runs, trials, leases, scores)
                 |                                  |
          trial queue (Postgres leases)              | metadata
                 |                                  |
       isolated worker(s) -------------------- object storage (traces, patches, logs)
          |          |          |
      task image   agent      fresh scorer image
                     |
            budget proxy (caps, logs, provider access)
                 |
       analyzer (paired stats, MDE, flakes, failure slices)
```

Proposed stack from the supplied brief: Python 3.12, FastAPI, PostgreSQL, Docker, an S3-compatible artifact store, SciPy/NumPy for analysis, and a lightweight web surface. Confirm versions, provider pricing, benchmark access/terms, and local/cloud runtime before committing. Queue implementation can begin with PostgreSQL row locks rather than adding Redis prematurely.

## Task and adapter contracts

A task spec should pin task ID, suite version, repository and base commit, prompt, environment image, setup, scoring command/tests, timeout, resource limits, token/cost limits, and tags. A task importer must record source, retrieval date, license/terms review, and any filtering.

An agent adapter receives a read/write task workspace, task specification, isolated output directory, and short-lived budget-proxy credential. It emits a patch, documented structured trace, and exit status. The scorer receives the captured patch in a fresh trusted environment and returns a machine-readable score. The agent must never control scoring code or results.

## Benchmark and statistics principles

- Start with a synthetic suite and mock agent to validate the harness independently of any model or benchmark image.
- Validate scoring with known-good patches and empty/incorrect patches before trusting real agent results.
- For comparisons, use the same task and seed pairs for both versions. Report discordant task outcomes, paired estimate and interval; the supplied design proposes exact McNemar testing for a single binary paired outcome and paired bootstrap over tasks for repeated seeds.
- Report Wilson intervals for single-run pass rates, cost intervals, sample size, minimum detectable effect, and the analysis method/version.
- Simulate the analysis under known nulls and effect sizes before setting a gate. Avoid treating a non-significant result as proof of equivalence.
- Detect flaky tasks by repeated scoring on a declared sample; show their frequency and inclusion/exclusion policy.
- Keep exploratory, tuning, and final confirmation runs distinguishable. Avoid selecting a favorable subset after seeing outcomes.
- Treat every benchmark result as limited to its suite version, sampled tasks, seeds, agent/model, runtime image, budgets, and measurement date.

## Differentiation and portfolio fit

The resume-worthy core is not merely “a dashboard for agent runs.” It is the combination of:

1. verified harness validity (gold and negative controls);
2. isolated, budgeted, recoverable trial execution;
3. statistically paired quality/cost comparison with visible MDE;
4. trajectory-linked failure analysis and task-flakiness reporting;
5. a CI gate whose verdict is reproducible and appropriately cautious.

That gives the portfolio story a measurement layer: Anvil is the coding agent, Proving Ground evaluates agent changes, and Loom may later durably orchestrate large evaluation pipelines. Build and verify each separately before presenting the integration as real.

## Main risks and open decisions

- Benchmark images, dataset terms, task contamination, and test flakiness can invalidate comparisons.
- Small subsets have low power; the platform must make this visible rather than hide it.
- Sandboxing and budget-proxy mistakes can expose host resources or spend.
- Nondeterministic models and environments limit exact replay; record the complete configuration and replay provider cassettes where permitted.
- LLM-based failure classification can be persuasive but wrong; calibrate and report disagreement.
- Dashboard/CI features can consume time before harness correctness is demonstrated.
- Anvil availability, adapter stability, available time, API budget, and deployment choice remain unconfirmed.

## Definition of success

A reviewer can start a small run, reproduce its task-level artifacts, verify that known-good and bad patches are scored correctly, compare two agent versions on matched trials, inspect uncertainty and cost, and understand exactly when the verdict is inconclusive. A negative agent result is acceptable; a harness result that cannot be audited is not.
