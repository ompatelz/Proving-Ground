# Proving Ground Agent Context

Read this file before editing. Implementation is now authorized. Read `docs/PROJECT_STATUS.md` for implemented scope, checks and blockers; inspect current files before claiming any integration exists.

## Mission

Build a reproducible platform for running coding agents against versioned task suites in isolated sandboxes, capturing trial trajectories and costs, and comparing agent versions with statistically defensible methods. Make agent changes reviewable and optionally gate them in CI.

## Portfolio context

- **Anvil** is the proposed coding-agent harness and primary agent under evaluation.
- **Proving Ground** is the measurement and regression-detection platform.
- **Loom** is a proposed durable workflow engine that may later orchestrate long-running evaluation pipelines.
- These are independent projects until their interfaces are implemented and integration is verified. Do not claim a connected trio from plans alone.

## Current status and assumptions

- The supplied design proposes Python 3.12, FastAPI, PostgreSQL-backed trial queues, Docker sandboxes, object storage, a statistics service, and a dashboard. Treat this stack as a starting choice, not a verified environment.
- The design proposes SWE-bench Lite as an imported coding task suite, a small custom suite, and a synthetic harness-validation suite. Verify current access, terms, image compatibility, and contamination risks before use.
- First implementation slice exists: task/submission contracts, synthetic mock controls, Docker scorer and CLI. See `docs/PROJECT_STATUS.md`; later platform features remain planned.
- The owner requested prerequisite teaching before implementation and prefers achievable study blocks around 40 minutes. When learning is requested, teach one concept, use a small exercise, and check the owner's explanation before advancing. Do not treat this planning request as authorization to silently begin the whole build.
- All schedules, example suite sizes, thresholds, and resume metrics in the supplied brief are provisional until measured or explicitly decided.

## Rules for design and implementation

1. Preserve project boundaries: work inside Proving Ground; do not edit Anvil or Loom unless the task explicitly includes integration.
2. Start with a working synthetic fixture and mock agent. Validate that the harness correctly accepts a known-good patch and rejects an empty/bad patch before trusting real benchmark scores.
3. Isolate agent execution from scoring. The agent must not modify the scorer or its test suite; score a captured patch in a fresh environment.
4. Treat each `(agent version, task, seed)` as a trial. Give retries separate attempt records while ensuring one authoritative terminal result per trial.
5. Compare versions on matched tasks and seeds. Report task-level flips, uncertainty, flakiness, sample size, minimum detectable effect, costs, and all exclusions.
6. Do not call a noisy score change a regression or improvement. Simulate the statistical procedure under known nulls/effects and state limitations.
7. Enforce per-trial and per-run time, token, cost, CPU, memory, process, storage, and concurrency limits. Keep provider keys outside agent containers; use short-lived budget-proxy credentials.
8. Treat traces as sensitive artifacts. Redact secrets, avoid logging credentials or hidden model reasoning, document retention and access, and restrict dashboard access to authorized users.
9. Distinguish infrastructure failures from agent failures. Infrastructure failures should not silently count against agent quality; preserve and report retry behavior.
10. Keep suites and tasks versioned and immutable once a scored run begins. Record repo commit, environment image, task spec, agent config, prompts/tools version, seeds, scorer version, and pricing-table date where relevant.
11. Regression gates are configurable policy, not universal truth. Show the reason, uncertainty, sample size, cost delta, and MDE next to every pass/fail verdict.
12. Never invent success rates, cost savings, task counts, statistical confidence, model agreement, deployment status, or resume achievements.
13. Keep the first release narrow. Defer generalized non-coding-agent evaluation, multi-tenant billing, a polished dashboard, and broad model/provider support until the core evidence loop works.
14. When implementing, add focused checks with each slice; distinguish synthetic simulation, container integration, external benchmark, and CI evidence. Do not claim one category proves another.

## Core invariants

- One trial has one immutable task/suite/agent/seed definition and one visible final outcome.
- Retried infrastructure attempts are traceable and do not create double-counted outcomes.
- A scorer runs in a fresh sandbox against the captured patch and trusted tests.
- The agent cannot access the scorer's writable state, host credentials, arbitrary network, or other trials' workspaces.
- Every aggregate comparison can be recomputed from stored task-level results and the declared analysis version.
- Base and candidate runs use the same suite version and paired task/seed set for the primary comparison.
- Gate decisions are deterministic given stored inputs, policy version, and analysis version.
- A benchmark claim is scoped to the named task set, agent configurations, model/provider, environment, budget, seeds, and date.

## Preferred work sequence

1. Read [README](README.md), [project context](docs/PROJECT_CONTEXT.md), [requirements](docs/REQUIREMENTS.md), then [prerequisites](docs/PREREQUISITES.md), [roadmap](docs/ROADMAP.md), and [portfolio plan](docs/PORTFOLIO.md).
2. For learning: continue from the first unfinished prerequisite and check understanding before moving on.
3. For implementation: verify language/runtime/container readiness, begin with the synthetic suite and mock adapter, and satisfy each acceptance gate before broadening scope.
4. For a result: preserve raw artifacts and report exact commands, versions, seeds, sample sizes, failures, limitations, and whether the result is simulated or observed.
