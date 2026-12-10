# Benchmarks

> **QUEUE-ONLY microbenchmark. Not end-to-end agent throughput and not benchmark quality.**
> It measures the Postgres registry/lease/complete path with fixture results. No Docker sandbox, model, agent,
> network or scoring time is included. Do not read the trials/s below as how fast agents can be evaluated.

## What it measures

`tools/benchmark_queue.py` drives the real `import_suite`/`register_agent`/`create_run`, `leases.claim`, `leases.complete` and `leases.fail_attempt`
interfaces against an isolated throwaway Postgres (`postgres:17-alpine`, default config, random loopback port;
shared databases are never touched). It creates `--runs` runs over a synthetic suite totalling `--trials` trials,
starts `--workers` threads that claim and complete with fixture results (outcomes are deterministic from `--seed`),
and checks invariants afterwards.

- Arrival model: burst. All trials are queued first, then workers start. "Schedule-to-start" is the time from the
  queued instant to the claim returning, so it is dominated by queue depth divided by service rate. It is **not**
  scheduler latency. Per-call `claim_call_ms` / `finish_call_ms` are the per-operation latencies.
- Warmup: the first 50 trials are excluded from the measured window; `throughput_measured` uses the rest.
- Invariants (12 checks, in the raw JSON under `invariants`): trial count; none pending; only expected terminal
  states; one result per completed trial; no duplicate completions; attempts match claims and stay within
  `max_attempts`; no open attempts; per-run concurrency cap (client-side and DB-sampled); artifact rows/counters;
  no worker errors.

## Bounds and failure behaviour

What is and is not bounded (precisely):

- `--deadline-s` (default 600, 1..7200) bounds the **workload phase only**: from the instant all trials are queued
  (`t0`, after setup) until the workers have joined. It is not a whole-invocation limit.
- `--db-timeout-s` (default 15, 1..300) bounds **each** database call: connect (`connect_timeout`,
  `tcp_user_timeout`), pool checkout, `statement_timeout` and `lock_timeout`. Setup (migrations, run creation),
  the final invariant/environment queries and teardown are therefore bounded call by call, not by one total
  budget, so whole-invocation time is at most roughly setup + `deadline_s` + shutdown grace + reporting, each
  made of bounded calls. Docker container start/rm have their own 120 s subprocess timeout.
- On deadline, or on the first worker error (claim or finish), a stop event is set: peers exit instead of polling,
  threads are joined within a bounded grace (10 s; they are daemon threads, so a call blocked in the database
  cannot hang the process) and the report records `stop_reason` and an `errors` list.
- If the final reporting queries fail (database down, stalled or locked), the report is still written from the
  evidence already collected (attempt rows, counters, errors), `stop_reason` is `reporting_failed` (unless an
  earlier failure reason already applies), the `reporting_database` invariant is false and the environment's
  `postgres` is null. If setup or teardown fails before any report exists, the tool prints the error and exits 1.
- The tool never reaps or fails trials it did not finish itself: a trial whose completion faulted stays `running`,
  so `none_pending` and `no_worker_errors` report false, `all_invariants_ok` is false and the exit code is 1
  (errors are printed to stderr). Exit 2 means invalid configuration.
- `--admin-url` accepts a URI (with query) or a keyword DSN; the created database name is substituted through
  psycopg conninfo parsing and cleanup drops only that generated database.

These are failure-handling guarantees only; no throughput or performance change is claimed and the measured matrix
above was not re-run for them.

## Reproduce

```
PYTHONPATH=src python tools/benchmark_queue.py --trials 1000 --runs 5 --workers 4 --concurrency 8 --seed 1 \
    --repeat 3 --out artifacts/benchmarks/final
```

Needs Docker (for the throwaway Postgres) or `--admin-url` to a Postgres you own. Smoke tests:
`pytest tests/test_benchmark_queue.py` (small, deterministic, bounded).

## Measured evidence

Commit `e9e77ac3b28fac3bbab7d530d6ad8abeb97b4a9c` (clean tree), seed 1, 1000 trials per run, max_attempts 3,
fixture work 0 ms, lease 60 s. Python 3.14.6 CPython; PostgreSQL 17.12 (Alpine, in Docker Desktop's Linux VM);
Windows 11 (10.0.26300), Intel64 Family 6 Model 186, 20 logical CPUs, 16.9 GB RAM. The machine was shared with
other agents' containers, so absolute numbers are noisy.

| workers | per-run conc. | runs | reps | throughput (trials/s) | schedule-to-start p50 / p95 / p99 (s) | claim call p50 (ms) | claim p99 (ms) | claims returning None while queued |
|---|---|---|---|---|---|---|---|---|
| 2 | 8 | 5 | 3 | 35.3–39.2 | 13.5–15.3 / 24.2–26.8 / 25.4–28.0 | 15.6–18.8 | 65–77 | 659–761 |
| 4 | 8 | 5 | 3 | 28.6–35.9 | 15.0–21.0 / 26.6–33.9 / 27.6–35.0 | 21.9–31.4 | 78–135 | 3384–3501 |
| 8 | 8 | 5 | 3 | 35.8–37.9 | 14.1–15.1 / 24.4–26.7 / 25.3–27.8 | 19.7–23.7 | 92–103 | 8527–9193 |
| 8 | 1 | 5 | 1 | 23.5 | 25.3 / 42.9 / 45.4 | 40.2 | 142 | 12693 |
| 8 | 8 | 25 | 1 | 24.1 | 24.0 / 40.5 / 41.7 | 45.6 | 144 | 7369 |
| 4 (retry rate 0.1) | 8 | 5 | 1 | 22.9 (1121 claims) | 22.2 / 41.1 / 42.1 | 32.2 | 251 | 3692 |

Across all 12 final runs: every trial finished, 0 duplicates, 0 pending, 0 worker errors, all invariants OK, max
observed running per run never above its concurrency limit. The retry row injected 121 retries and still finished
all 1000 trials. Raw output: `artifacts/benchmarks/final/` (`*.raw.json`, `*.attempts.csv`, `summary.csv`,
`summary.json`; local, git-ignored).

### How to read it

- Throughput is roughly flat from 2 to 8 workers (about 29–39 trials/s here). That points at the claim path
  (per-run row locks plus a per-run count under lock) rather than worker count as the limit in this setup. Throughput
  fell with the single-concurrency, 25-run and retry cases, which were run later while the machine was busier.
- **Variance is large.** An earlier matrix, run while the machine was less loaded, reached about 43–57 trials/s; it is
  kept in `artifacts/benchmarks/prelim-superseded/` and is not used in the table. Same code, same seed. Treat these
  numbers as an order of magnitude on one laptop, not a capacity figure, and compare only runs from the same session.
- No speedup or scaling claim is made.

### Observation for the scheduler owner

`leases.claim` returns `None` while trials are still queued whenever other claimers hold the row locks
(`FOR UPDATE OF r SKIP LOCKED` skips busy runs). A separate probe with 400 queued trials and N simultaneous claimers
released by a barrier (20 rounds each) gave: N=2: 20 of 40 calls returned work; N=4: 20 of 80; N=8: 21 of 160. The real
`Worker.run_once` returns `False` on `None` and the loop then sleeps `poll_s`, so with several workers and few runs a
worker can idle despite queued work. Not a correctness defect (invariants hold) and not changed here. It is a
throughput consideration to confirm with a real worker.

## Compose smoke

Documented path `docker compose up` on an isolated project: temp copy of `compose.yaml` with project name
`pgbench-smoke`, host ports 56432/58000, `.env` from `.env.example`. Result: all services healthy in about 44 s
including image build, migrations applied `[1, 2, 3, 4, 10, 20]`, `GET /healthz` returned 200 `{"status":"ok"}`.
Torn down with `down -v` for that project only; unrelated containers and networks were untouched.

Startup docs note: `compose.yaml` on `main` at the time fixed the agents network name `pg-agents`
(engine-global), so a second project collided with a running one; the smoke run renamed it in a temp copy. That is
addressed separately in PR #23 (`PG_AGENT_NETWORK`, default unchanged), which also demonstrates two projects with
distinct names, ports and volumes; the numbers here do not depend on it. `PG_DB_PORT`/`PG_API_PORT` must still be
changed manually when 5432/8000 are in use. `/readyz` and `/api/v1/suites` are not routes (404); `/healthz` is the
health check.

## Measured vs not yet measured

Measured here: queue-only claim/complete behaviour and invariants under bounded synthetic load; clean Compose start.

Not measured, no outcome claimed: end-to-end agent throughput (sandbox startup, model latency, scoring); real worker
loop timing including `poll_s`; Postgres tuned or on different hardware; multi-host workers; benchmark quality or
agreement with external leaderboards; bound execution and Anvil follow-ups. The project is **not** claimed complete
until those follow-ups merge.
