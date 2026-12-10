# Proving Ground — Prerequisites and Learning Plan

Learn in dependency order. Keep study blocks near 40 minutes: **5 minutes recall → 12 minutes learning → 3-minute break → 12 minutes practice → 5-minute teach-back/note**, with a few minutes of slack. Increase focused time gradually only after several comfortable sessions. Reading is not proof of understanding; explain or solve the small check before advancing.

## Set up your machine first (ordered)

This is separate from the concept map below. To run the project you need Git, uv, Docker Desktop (Linux containers)
and, for the dashboard tests, Node. The beginner checklist with install commands and the ordered quickstart is in the
[README](../README.md#prerequisites-beginner-checklist-do-these-once). No paid provider or API key is needed. Do the
quickstart before the study sessions if you learn better by running things; read the matching row below when a step
confuses you (queues and leases: stage 3; sandboxes: stage 4; scoring controls: stage 6; paired statistics: stage 8).

## Prerequisite map

| Stage | Learn | Small proof you understand it | Needed for |
|---|---|---|---|
| 0. Python and CLI | Functions, modules, exceptions, types, virtual environments, packages, command-line inputs/outputs, Git basics. | Trace one CLI command into a Python function and explain its failure path. | API, worker and CLI. |
| 1. HTTP and data contracts | JSON, HTTP methods/status codes, request validation, idempotency keys, versioned schemas. | Design a request for creating one run and identify invalid input responses. | API and agent adapter. |
| 2. SQL and transactions | Tables, constraints, indexes, transactions, row locks, isolation, uniqueness. | Explain how a duplicate trial result is rejected atomically. | Trial state and scheduling. |
| 3. Concurrency and queues | Producers/consumers, leases, heartbeats, visibility timeout, at-least-once delivery, retries. | Draw worker A crash → lease expiry → worker B retry without double count. | Reliable distributed trials. |
| 4. Containers and isolation | Images, mounts, UID, namespaces, capabilities, CPU/memory/PID limits, network rules. | Identify what an agent container must not be able to access. | Safe evaluation. |
| 5. Coding-agent loop | Model call, tool call, workspace diff, budget, stop condition, trajectory, non-determinism. | Read a short trace and distinguish an agent failure from infrastructure failure. | Agent adapter and analysis. |
| 6. Testing and scoring | Regression tests, fail-to-pass/pass-to-pass, test contamination, fresh scorer environment, gold/negative controls. | Explain why the scorer must not share writable state with the agent. | Trustworthy outcomes. |
| 7. Probability and intervals | Bernoulli outcomes, rate, Wilson interval, sampling variability, bootstrap intuition. | Interpret why 25/50 does not mean the true solve rate is exactly 50%. | Run reports. |
| 8. Paired statistics | Matched pairs, discordant outcomes, McNemar test, paired bootstrap, effect size, power/MDE. | Make the 2×2 outcome table for two agents on the same tasks and identify what drives the paired difference. | Comparisons and gates. |
| 9. Flakiness and reliability | Repeated measurements, intermittent tests, variance decomposition, retry bias. | Decide how a task with alternating pass/fail outcomes should be reported. | Benchmark validity. |
| 10. LLM cost and security | Token accounting, pricing tables, API secrets, least privilege, rate limits, proxying. | Trace a per-trial cap and explain what happens when it is exhausted. | Budget proxy. |
| 11. Observability and artifacts | Structured logs, trace IDs, object storage, immutable manifests, retention/redaction. | Rebuild one trial's provenance from its run ID and artifact manifest. | Auditability. |
| 12. CI and product workflow | Pull request checks, immutable cache keys, base/candidate comparisons, required/optional gates. | Explain when CI should say inconclusive instead of pass. | Regression gate. |

## Suggested study sessions

Each row is one focused block or may be split into two. Do not cram the full table into one day.

1. **What are we measuring?** Suite, task, agent version, run, trial, attempt, trajectory. Draw how one task becomes one result.
2. **Why is an eval noisy?** Use a tiny table of task outcomes to distinguish a real change from sampling noise.
3. **What does paired mean?** Compare two agents on the same task/seed; calculate which outcomes are discordant.
4. **Pass-rate uncertainty and MDE.** Calculate a small confidence interval; explain what an MDE does and does not mean.
5. **When is a score trustworthy?** Walk through gold patch, empty patch, scorer isolation, flaky tests, and benchmark contamination.
6. **How does a worker survive a crash?** Explain trial lease, heartbeat, attempt, expiry, retry, and exactly-once result recording.
7. **How do we safely run agents?** Draw trust boundaries among host, worker, agent, budget proxy, scorer and artifact store.
8. **How do tokens become cost?** Follow one provider request through a capped proxy and a versioned price table.
9. **How do traces explain failures?** Read a sample trajectory and tag a failure without assuming the model's hidden reasoning.
10. **How does a CI gate decide?** Given uncertainty and a cost tradeoff, choose pass/fail/inconclusive using an explicit policy.

## Ready-to-build checklist

Before implementing the platform, be able to:

- explain why matched tasks/seeds produce more useful comparisons than unrelated samples;
- construct the paired binary outcome table and explain McNemar's test at a high level;
- describe confidence intervals and MDE without saying that non-significance proves equivalence;
- explain lease expiry, at-least-once execution, duplicate completion protection, and infrastructure retries;
- identify sandbox boundaries and explain why scoring must happen separately;
- trace API credentials and cost limits without exposing provider master keys;
- explain how a known-good patch and empty patch validate the evaluator;
- read a trial report and distinguish data, analysis, interpretation, and unsupported claims.

This is a teaching aid, not a barrier. If a concept is shaky, revisit it with a smaller example. No project implementation is implied by completing a study block.
