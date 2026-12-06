PROJECT 2: PROVING GROUND (Agent Evaluation Platform)
2.1 One-line pitch
A self-hosted platform that runs coding agents against task suites inside isolated sandboxes, records full trajectories, scores them, and gates agent changes like code changes: with statistically sound regression detection, cost tracking, and a trajectory viewer.
2.2 The problem
Everyone building agents changes prompts, models, tools, and context strategies, and almost nobody can answer the question did that change make the agent better? The reasons are practical:
• Benchmarks like SWE-bench need heavyweight per-task environments, take hours, and cost real money, so people run them rarely or on tiny samples.
• Agent runs are nondeterministic. A 3-point swing on 50 tasks is usually noise, but teams treat it as signal.
• Results are a single number. There is no trajectory-level analysis of why runs fail, how much each failure type costs, or which tasks are flaky.
• Nothing blocks a prompt change that quietly breaks the agent, because evals are not wired into CI.
Proving Ground turns agent evaluation into infrastructure: reproducible, parallel, cost-capped, statistically honest, and automatic.
2.3 Thesis
Agent changes deserve the same rigor as code changes: reproducible runs, paired statistical comparison, regression gates in CI, and trajectory-level failure analysis.
The falsifiable claims you can test and report on:
1.  Paired comparison (same tasks, same seeds) detects real regressions with fewer runs than comparing two aggregate pass rates.
2.  With N tasks, the platform can state its minimum detectable effect, so the user knows what the eval can and cannot see.
3.  Automated failure classification agrees with human labels at an acceptable level (report Cohen's kappa).
2.4 Goals and non-goals
Goals
• Run thousands of task trials in parallel across one or more worker machines with strong isolation.
• A pluggable agent adapter so Anvil, an Aider-style baseline, and a trivial mock agent all run through the same harness.
• Importers for SWE-bench Lite, plus a custom task format for your own suites.
• Paired statistical comparison and a CI gate (GitHub Action) that comments on pull requests.
• A dashboard with a leaderboard, a compare view, a trajectory viewer, a cost vs. pass-rate Pareto chart, and a flaky-task list.
Non-goals
• A general-purpose ML experiment tracker (do not rebuild Weights and Biases).
• Evaluating non-coding agents in v1 (keep the task format extensible, but ship coding first).
• Multi-tenant auth and billing (single org with API tokens is enough).
2.5 Users and use cases
• Agent developer (you): run an ablation, compare two configs, and see exactly which tasks flipped.
• Team lead: a PR that edits prompts/ triggers an eval subset and a comment saying whether quality or cost regressed.
• Researcher: import a new benchmark, run several agents, and export results as CSV for a paper-style table.
2.6 Core concepts
Concept
Meaning
Suite
A versioned collection of tasks (for example, swebench-lite-50-seed42)
Task
Repo snapshot, problem statement, setup steps, scoring tests, timeout, tags
Agent
A versioned configuration: container image, entrypoint, parameters (model, edit format, and so on)
Run
One agent version evaluated on one suite with a set of seeds
Trial
One (agent, task, seed) execution; the unit of work and of scoring
Trajectory
The ordered trace of model calls, tool calls, and costs from a trial
Comparison
A paired statistical report between two runs on the same suite
2.7 Architecture overview
  GitHub Action / CLI / Dashboard
              |
        +-----v------+        +-------------+
        |  API server |------>|  Postgres   |  suites, tasks, runs, trials, scores
        |  (FastAPI)  |       +-------------+
        +-----+------+
              |  enqueue trials
        +-----v------+        +-------------+
        |   Queue     |       | Object store|  patches, traces, logs, artifacts
        | (Postgres   |       |  (MinIO/S3) |
        |  SKIP LOCKED)|      +------^------+
        +-----+------+              |
              | lease trial         |
   +----------v-----------+         |
   |  Worker (N per host) |---------+
   |  1. provision sandbox|
   |  2. run agent (budget)|---> LLM Budget Proxy ---> model providers
   |  3. capture patch    |      (per-trial token, cost cap, logging)
   |  4. score in fresh   |
   |     container        |
   |  5. upload artifacts |
   +----------------------+
              |
        +-----v------+
        |  Analyzer   |  stats, failure classifier, flake detection
        +------------+
2.8 Component specifications
A. Task format
id: django__django-11099
suite: swebench-lite-50-seed42
repo: django/django
base_commit: abc123
problem_statement: |
  (issue text)
environment:
  image: swebench/sweb.eval.x86_64.django__django-11099
  setup: []
scoring:
  fail_to_pass: [tests/foo.py::test_bar]
  pass_to_pass: [tests/foo.py::test_baz]
  command: pytest -x {tests}
limits:
  agent_timeout_s: 1200
  score_timeout_s: 600
  max_cost_usd: 1.5
tags: [python, django, small-patch]
Build three suites: (1) an importer for a fixed random SWE-bench Lite subset, (2) a hand-built custom suite of 20 to 30 tasks from small open-source repos (recent issues, to reduce contamination), and (3) a tiny synthetic suite with known-correct solutions used only to test the harness itself (a harness bug must never be mistaken for an agent failure).
B. Agent adapter contract
An agent is a container image obeying a simple contract, so any agent can be plugged in:
• Input: the workspace mounted at /workspace, the task JSON at /task/task.json, environment variables for the budget proxy URL and a short-lived token.
• Output: a unified diff at /out/patch.diff, a JSONL trace at /out/trace.jsonl in a documented schema (so the trajectory viewer works for any agent that emits it), and an exit code.
• Adapters to ship: Anvil, a deliberately naive baseline (single prompt, no tools beyond bash), and a mock agent that returns canned patches (used for harness tests and for load-testing the platform without spending money).
C. LLM budget proxy
Agents never see real provider API keys. Each trial gets a short-lived token pointing at an internal OpenAI-compatible proxy that:
• enforces a per-trial cost and token cap (returns an error when exceeded, so a runaway agent cannot burn money),
• logs every request and response with tokens and cost,
• applies per-provider rate limiting and retries,
• optionally records and replays responses (cassette mode) so a trial can be re-scored or re-analyzed without new spend.
This is a small piece of work and a strong talking point: it is security, cost control, and reproducibility in one component.
D. Worker and sandboxing
• Lifecycle: lease a trial, create a network-restricted container from the task image, copy in the repo at base_commit, run setup, start the agent container with the budget token, wait with a timeout, capture the patch, then score in a fresh container (apply the patch, run the specified tests) so the agent cannot tamper with the scorer.
• Isolation: CPU, memory, and pid limits; no outbound network except to the budget proxy; non-root user; read-only mounts for task data; ephemeral volumes destroyed after each trial.
• Leases and heartbeats: a worker holds a trial lease with a visibility timeout and renews it by heartbeat. A reaper requeues trials whose lease expired (a crashed worker must not strand trials).
• Failure classification at the infrastructure level: distinguish infra_error (image pull failed, OOM-killed worker, Docker daemon issue), agent_timeout, agent_budget_exceeded, agent_error, scorer_error, and completed. Infra errors are retried automatically and never counted against the agent.
• Idempotency: a trial result is written exactly once (unique constraint on trial id plus attempt), so duplicate completions after a retry are harmless.
E. Scoring
• Resolved means all fail_to_pass tests now pass and all pass_to_pass tests still pass.
• Flake detection: rerun scoring several times on a sample of tasks; tasks whose outcome varies are marked flaky and can be excluded or down-weighted in comparisons. Report the flaky rate of the suite itself.
• Patch hygiene checks: reject patches that modify test files used for scoring or touch paths outside the repo.
F. Statistics engine (the part that sets this project apart)
• Pass rate: Wilson score intervals for a single run.
• Paired comparison: build the 2x2 table of per-task outcomes (A solved / B solved) and use McNemar's exact test; with multiple seeds, use a paired bootstrap over tasks of the per-task pass probability difference.
• Cost comparison: bootstrap confidence intervals for cost per task and cost per resolved task.
• Minimum detectable effect calculator: given the suite size and baseline pass rate, state the smallest improvement the eval can reliably detect. Display this on every comparison page, for example: With 50 tasks, a difference under about 12 points is indistinguishable from noise.
• Regression gate: configurable rule such as fail the PR if the lower bound of the 90% interval on (new minus old) pass rate is below minus 3 points, or if cost per resolved task rises more than 25%.
• Seed handling: repeat trials with different seeds, report per-task consistency (always solved, sometimes, never), which is itself a useful reliability metric.
G. Trajectory analysis
• Step metrics: turns, tool-call distribution, edit failure rate, test runs before first edit, time to first correct file, repeated-action loops.
• Failure taxonomy: wrong file located, correct file wrong fix, edit application failure, misread test, budget exhausted, infinite loop, environment problem. Start with heuristic rules, then add an LLM-as-judge classifier.
• Calibration: hand-label about 50 failed trajectories, compare the classifier to your labels, and report agreement (Cohen's kappa) in the README. An LLM judge you have not validated is not evidence.
• Cost attribution: where tokens go (reading files, long test output, repeated context), so a developer sees which part of the agent to optimize.
H. Dashboard
• Leaderboard: runs sorted by pass rate with intervals, cost per resolved task, and agent config.
• Compare view: two runs side by side with the paired result, the MDE note, and a list of tasks that flipped (fixed or broken), each linking to its trajectory.
• Trajectory viewer: a timeline of steps with the model's reasoning and tool calls, file diffs, cost accumulating per step, and failure tags.
• Pareto chart: cost per resolved task vs. resolve rate across all runs.
• Live progress: server-sent events show trials completing in real time.
• Flaky and hard-task views: which tasks no agent solves, and which tasks are unreliable measurements.
I. CI integration
A reusable GitHub Action: on a pull request that touches configured paths (prompts, tools, agent config), it triggers a run of a small fixed suite for both the base branch and the PR head, waits for completion, and posts a comment with the paired result, cost delta, MDE note, and a pass or fail status check. Cache base-branch results by commit so only the PR side needs to run.
2.9 API surface (REST)
• POST /suites/import and GET /suites/{id}
• POST /agents (register a version) and GET /agents/{id}
• POST /runs (agent, suite, seeds, budget) and GET /runs/{id} (status, aggregate)
• GET /runs/{id}/trials and GET /trials/{id} (result, artifacts, trajectory)
• POST /comparisons (run A, run B) and GET /comparisons/{id}
• POST /gates/check (used by CI, returns pass or fail with reasons)
• GET /runs/{id}/events (SSE)
2.10 Core database schema (sketch)
suites(id, name, version, task_count, created_at)
tasks(id, suite_id, spec_json, tags[])
agents(id, name, version, image, config_json, git_sha)
runs(id, agent_id, suite_id, seeds[], status, max_cost_usd, created_at)
trials(id, run_id, task_id, seed, attempt, status, lease_expires_at,
       worker_id, started_at, finished_at)   -- UNIQUE(run_id, task_id, seed, attempt)
results(trial_id PK, resolved bool, outcome, patch_uri, trace_uri,
        tokens_in, tokens_out, cost_usd, wall_s, failure_tags[])
comparisons(id, run_a, run_b, report_json, created_at)
2.11 Tech stack
• API and workers: Python 3.12, FastAPI, SQLAlchemy or psycopg, asyncio.
• Queue: Postgres with SELECT ... FOR UPDATE SKIP LOCKED (fewer moving parts than Redis, and the same pattern Loom uses later).
• Storage: Postgres plus MinIO (S3 compatible) for artifacts.
• Sandboxing: Docker SDK, with optional gVisor on the workers.
• Stats: scipy, numpy, statsmodels or hand-rolled bootstrap (hand-rolling the bootstrap is good for interview credibility).
• Dashboard: React plus Vite plus Recharts or a lightweight server-rendered UI if you want to stay in Python.
• Observability: structured logs, Prometheus metrics (queue depth, trial durations, infra error rate), Grafana optional.
• Deployment: Docker Compose for local, a small cloud VM or two for real eval runs.
2.12 Repository layout
proving-ground/
  server/            # FastAPI app, routers, models
  worker/            # lease loop, sandbox runner, scorer
  proxy/             # LLM budget proxy
  stats/             # intervals, McNemar, bootstrap, MDE (pure, well tested)
  analyzer/          # failure classifier, step metrics
  importers/         # swebench, custom yaml
  adapters/          # anvil, naive-baseline, mock-agent
  dashboard/
  action/            # GitHub Action
  tests/
  docs/ DESIGN.md  STATS.md  RESULTS.md
  docker-compose.yml
2.13 Milestones (about 8 weeks, starting around week 5 of the overall plan)
Week
Deliverable
Done when
1
Task format, DB schema, API skeleton, mock agent, synthetic suite
End-to-end run of the mock agent on the synthetic suite with correct scoring
2
Worker with leases, heartbeats, reaper; sandbox runner
Kill a worker mid-trial and the trial is requeued and completes once
3
SWE-bench importer, real scoring in fresh containers
Known-good gold patches score as resolved on the subset (this validates your harness)
4
Anvil adapter, budget proxy with caps and logging
Anvil runs a suite with per-trial cost caps enforced
5
Stats engine, comparison endpoint, MDE calculator
Statistical tests validated against simulated data with known effects
6
Dashboard: leaderboard, compare, trajectory viewer
You can click from a flipped task to its trajectory
7
Failure classifier plus human calibration set
Kappa reported; taxonomy charts per run
8
GitHub Action, regression gate, docs, demo video
A real PR gets an automated comment and a pass or fail check
Harness validation matters more than features. Before trusting any agent result, run the SWE-bench gold patches through your scorer and confirm they resolve. Then run an empty patch and confirm it fails. Put both checks in CI.
2.14 Testing strategy
• Stats tests: simulate runs with known true differences, confirm false-positive rate is near the nominal level and power matches the MDE calculator.
• Chaos tests: kill workers, the proxy, and Postgres connections during a run; assert every trial reaches exactly one terminal result and no trial is lost or double counted.
• Load test: use the mock agent to push 1,000+ trials through and report throughput, queue latency, and worker utilization without spending model money.
• Golden tests: fixed trace files produce fixed analyzer output.
2.15 Risks and mitigations
Risk
Mitigation
Benchmark environments are fragile
Use official SWE-bench images, validate with gold patches first, keep the synthetic suite as a harness sanity check
Evaluation cost
Cassette replay mode, mock agent for infra tests, small subsets, hard per-run budget
Over-building the dashboard
Ship a plain table-based UI first; the stats engine and harness are the star
Statistical claims you cannot defend
Document every method in STATS.md, validate with simulation
Agent adapter sprawl
Keep exactly three adapters in v1
2.16 Resume bullets (fill in with real numbers)
• Built Proving Ground, a distributed agent evaluation platform (Python, Postgres, Docker, FastAPI) that ran N sandboxed trials in parallel with lease-based scheduling and automatic recovery from worker crashes.
• Implemented paired statistical comparison (McNemar, paired bootstrap) and a minimum-detectable-effect calculator, revealing that [X] of commonly reported agent gains on a 50-task suite were within noise.
• Designed an LLM budget proxy enforcing per-trial cost caps and enabling response replay, cutting re-evaluation spend by Z%.
• Shipped a GitHub Action that gates pull requests on agent pass rate and cost regressions; calibrated an automated failure classifier against human labels (kappa = K).
2.17 Interview prep
• Why paired tests instead of comparing two pass rates? What is the false-positive rate of your gate?
• How do you know your harness is not the thing failing? (Gold-patch and empty-patch validation.)
• How do you stop a trial from being counted twice or lost when a worker dies?
• How do you handle nondeterminism and flaky tests in the scoring?
• What is the minimum detectable effect on 50 tasks, and what would it take to reduce it?
