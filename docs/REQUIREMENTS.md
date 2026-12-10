# Proving Ground — Requirements and Acceptance Criteria

**Status:** these are the observable targets. Implementation status per requirement (2026-12-10: 15 verified on synthetic data, 10 partial, none absent, no measured outcome) is in [RELEASE_AUDIT.md](RELEASE_AUDIT.md); this file is unchanged as a requirement list.

## 1. Product goal

Run coding-agent task suites repeatably in isolated environments, preserve task-level evidence, and provide a cautious, statistically grounded comparison and optional CI gate for agent changes.

## 2. Actors and primary flow

Actors: suite maintainer, agent developer, evaluation operator, CI system, and read-only reviewer.

1. Register or import a versioned suite and immutable task specs.
2. Register an immutable agent version (image, adapter, model, prompt/tool configuration, and source revision).
3. Create a run with suite version, tasks, seeds, timeout, concurrency and per-trial/run budgets.
4. Schedule trials; workers lease work, provision isolated agent sandboxes, run the agent, capture outputs, and score the patch in a fresh sandbox.
5. Persist one authoritative result per `(run, task, seed)` while retaining all attempt and infrastructure-failure history.
6. Compare base and candidate over identical task/seed pairs; report paired outcomes, interval, cost, failures, flaky tasks and MDE.
7. Return a versioned gate verdict: pass, fail, or inconclusive, with all thresholds and reasons.
8. Export report, task-level data and artifacts with provenance.

## 3. Functional requirements

### Suites and tasks

- **F1 — Versioned suite:** suite identity and version are immutable after a scored run starts; updates create a new version.
- **F2 — Complete task spec:** each task names repo/base commit, issue statement, environment image, setup steps, scorer/tests, timeout, CPU/memory/process limits, cost/token budget, and tags.
- **F3 — Provenance:** importer records source/version, acquisition date, terms/license review status, selected task IDs and exclusion rationale.
- **F4 — Initial suite set:** support a synthetic harness suite, a small custom task suite, and a pinned subset importer for a public coding benchmark after access and terms are reviewed.
- **F5 — Harness controls:** known-good patches resolve and empty/incorrect patches fail in the scorer before external agent metrics are accepted.

### Agent adapter and trial execution

- **F6 — Adapter contract:** any supported agent receives task/workspace and limits and returns a patch, documented structured trace and process status.
- **F7 — Common runner:** mock, naive baseline and Anvil adapters use the same task, budget, artifact and scoring path.
- **F8 — Isolation:** run agents as non-root in ephemeral sandboxes with CPU, memory, PID, disk and wall-time limits; network is denied by default except the budget proxy allowlist.
- **F9 — Scoring separation:** apply and score captured patches in a fresh trusted container; reject test/scorer modifications and paths outside the task repository.
- **F10 — Explicit statuses:** distinguish `completed`, `agent_timeout`, `agent_budget_exceeded`, `agent_error`, `scorer_error`, `infra_error`, `cancelled`, and retryable attempt state.
- **F11 — Lease recovery:** workers renew leases; expired work is safely retried; duplicate completion cannot produce duplicate authoritative results.
- **F12 — Budget proxy:** agent never receives provider master credentials; trial credentials are short-lived and limited. Proxy enforces token/cost caps, logs usage, and supports cassette replay where provider terms permit.
- **F13 — Trace and artifacts:** store patch, redacted structured trajectory, logs, score output and environment identity in access-controlled artifact storage. Never capture secrets or hidden reasoning.

### Analysis and gates

- **F14 — Definition of resolved:** all declared fail-to-pass tests pass and all declared pass-to-pass tests remain passing; scoring command and version are pinned.
- **F15 — Paired comparison:** compare same task/seed pairs and expose the 2×2 task outcome table, changed tasks and per-task links.
- **F16 — Uncertainty:** report single-run intervals and a paired estimate/interval using a declared method. For binary paired outcomes, the proposed default is exact McNemar; for repeated seeds, a paired bootstrap over tasks may summarize per-task pass probability difference.
- **F17 — MDE:** display the minimum detectable effect or another clearly defined sensitivity analysis for the suite and baseline rate. Label it with assumptions; do not imply that a small sample can settle small effects.
- **F18 — Cost and reliability:** report cost per trial and resolved task, latency, tokens, infrastructure failures, agent failures, retries, and task flakiness.
- **F19 — Failure taxonomy:** allow human-reviewed labels and heuristic tags; any automated or LLM classifier reports its version and calibration against human labels before agreement claims.
- **F20 — Gate:** gate policy is versioned and returns pass/fail/inconclusive with thresholds, uncertainty, sample size, cost delta, exclusions and reason. No default threshold is called universal.
- **F21 — Recomputable report:** aggregate results can be regenerated from stored task-level results and the pinned analysis version.

### Interfaces and observability

- **F22 — CLI/API:** create/list suites and agents, start/inspect runs, fetch trials/artifacts, create comparisons, and evaluate gate policies.
- **F23 — Review surface:** MVP may use CLI and static report; later UI links leaderboard and comparison to changed tasks and trajectories.
- **F24 — CI integration:** after prior gates pass, a reusable GitHub Action evaluates base and proposed revisions on a small fixed suite and reports paired evidence and gate status. Cache only immutable base results keyed by agent, suite, environment, seeds, budgets, and analysis version.
- **F25 — Event visibility:** run progress shows queued/running/completed/failed trials and reconciles with persisted trial records.

### Proposed REST surface

The exact API framework/version is open, but keep resource semantics stable and versioned:

| Method and path | Purpose |
|---|---|
| `POST /v1/suites/import` | Import a suite from a reviewed source or custom manifest. |
| `GET /v1/suites/{suite_id}` | Read suite version, provenance, task count and hash. |
| `POST /v1/agents` / `GET /v1/agents/{agent_id}` | Register and inspect an immutable agent version. |
| `POST /v1/runs` / `GET /v1/runs/{run_id}` | Start and inspect an evaluation run. |
| `GET /v1/runs/{run_id}/trials` | List trial states and summary fields. |
| `GET /v1/trials/{trial_id}` | Inspect attempts, score and artifact references subject to access policy. |
| `POST /v1/comparisons` / `GET /v1/comparisons/{comparison_id}` | Create and read a paired comparison. |
| `POST /v1/gates/check` | Evaluate a versioned gate policy and return pass/fail/inconclusive with reasons. |
| `GET /v1/runs/{run_id}/events` | Stream run progress for CLI/UI clients. |

Run creation should be idempotent under a client request ID. Artifact URLs must be short-lived or served through an authorized API. Public benchmark import should not accept arbitrary host paths or execute task setup on the API process.

## 4. Nonfunctional and security requirements

- **Reproducibility:** record code commit, agent/provider/model identity, prompt/tool versions, task and suite hashes, seed, container digests, scorer version, budgets, timestamps, and applicable pricing-table date.
- **Durability:** worker crash or duplicate delivery cannot strand or double-count a trial; artifacts use stable IDs and upload completion is verified.
- **Least privilege:** separate API, worker, agent, scorer and object-store credentials; short-lived tokens; no host socket or broad host mounts into agent containers.
- **Privacy:** redact secrets from traces; document artifact access, retention and deletion; never store hidden chain-of-thought.
- **Resource bounds:** all trials have enforceable runtime/resource/cost caps; global run concurrency is bounded.
- **Auditability:** every score, analysis, exclusion and gate verdict traces to immutable inputs and versioned code.
- **Usability:** small local mock run and report should work without paid model credentials.
- **Portability:** separate synthetic/unit results from real-container, public-suite and cloud-worker results.

## 5. Proposed data model

| Entity | Minimum identity and fields |
|---|---|
| Suite | ID, version, source/provenance, task count, hash, terms review, creation time |
| Task | Suite ID, task ID, repo/base commit, spec, image digest, scorer, budget, tags |
| Agent version | ID, adapter, image/commit, config, prompt/tools/model identity |
| Run | ID, agent version, suite version, paired task/seed set, budget, status, analysis version |
| Trial | ID, run/task/seed, authoritative status, timestamps, output/result/artifact pointers |
| Attempt | Trial ID, attempt number, worker/lease, infrastructure status, logs and retry reason |
| Result | Trial ID, resolved flag, test summary, patch, cost, tokens, duration, failure tags |
| Comparison | Base/candidate run IDs, matched-set hash, method/version, estimate, interval, MDE, gate result |

Exact schema and lease protocol are design decisions to settle before migrations.

## 6. Acceptance gates

### Gate A — trustworthy scorer

- Synthetic suite runs end-to-end with mock agent.
- Known-good patches pass; empty and known-bad patches fail; test/scorer tampering and out-of-repository paths are rejected.
- Scoring runs in an isolated fresh environment and yields deterministic machine-readable output for deterministic fixtures.

### Gate B — safe, recoverable worker

- Container restrictions and budgets are demonstrated on the declared runtime.
- Kill a worker mid-trial: lease expires, attempt is recorded, retry completes, and only one authoritative result is counted.
- Infrastructure errors remain separate from agent outcome; secret and network-denial checks are documented.

### Gate C — validated statistics

- Simulated null data yields false-positive behavior consistent with the declared procedure within stated Monte Carlo uncertainty.
- Known injected effects show sensible power behavior and the MDE display matches simulation within declared tolerance.
- Paired bootstrap/McNemar calculations are tested on hand-worked fixtures; task-level results recompute aggregate outputs.
- Gate returns inconclusive when evidence is too weak rather than inventing certainty.

### Gate D — real agent and benchmark slice

- Public benchmark source, terms, image digests, task subset, contamination risks and scorer behavior are documented.
- Run uses frozen tasks/seeds and budget; all failures, exclusions, costs and artifacts are retained.
- Agent result is not accepted as meaningful until gold/negative controls pass for that benchmark environment.

### Gate E — CI and portfolio release

- Base and candidate runs are comparable and cache keys prevent stale results.
- CI report links to changed tasks, trajectories, cost and statistical evidence; gate is visible and reproducible.
- Fresh setup, run and report instructions work. Résumé claims match artifacts and state exact benchmark scope.

## 7. Explicitly deferred

Multi-tenant SaaS/billing, arbitrary non-coding-agent evaluation, multi-cloud scheduling, autonomous promotion, broad provider adapter matrix, LLM judge as primary scorer, leaderboard ranking without uncertainty, and polished dashboard before correctness gates.
