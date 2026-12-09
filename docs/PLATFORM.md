# Platform runtime (API, leased workers, budget proxy)

Everything here is verified only on **synthetic harness data**. No benchmark result, real provider
spend, Anvil run or hosted deployment is claimed.

## Architecture and decisions
- **PostgreSQL 17** is the durable platform store and queue (decision: the SQLite store stays the
  evidence foundation for the `controls` CLI; leases/concurrency need a server DB). Migrations:
  `src/proving_ground/migrations/*.sql`, applied by `proving-ground migrate` (advisory lock,
  checksum-verified, forward-only). Suites, agents, results, artifacts, events, comparisons are
  immutable by trigger; a terminal trial status can never change.
- **Lease protocol** (`leases.py`): claim -> random fence token -> heartbeat -> fenced complete.
  Expired leases are reaped (attempt recorded `lease_expired`, trial requeued or `infra_error` after
  `max_attempts`); late completions are rejected; `results.trial_id` primary key = one authoritative
  result. Heartbeats cannot revive an expired lease; completion is accepted from the token holder
  until requeued.
- **Statuses**: `completed`, `agent_timeout`, `agent_budget_exceeded`, `agent_error` count against the
  agent; `infra_error`, `scorer_error`, `cancelled` are excluded and reported separately. Exit 137
  not caused by our timeout is `agent_error` (agent-side resource kill).
- **Sandbox** (`sandbox.py`): non-root, read-only root, no host mounts (task bundle on stdin), tmpfs
  32 MB, caps on memory/CPU/PIDs, no capabilities, network `none` or the single internal network where
  only the budget proxy listens. Output is read through a bounded reader (1 MB result line, 16 KB log tail).
  Containers carry `pg.deployment` so several platforms can share one engine.
- **Scoring** reuses the fresh-container `DockerScorer`. Threat model is unchanged: submitted code
  shares a process with the unittest runner and can forge results; this is a *cooperative/buggy
  submission* guarantee, not hostile-code resistance (see PROJECT_STATUS structured-scoring note).
- **Budget proxy** (`proxy.py`, `budget.py`): trial-scoped short-lived tokens (hash stored). Each call
  reserves worst case against trial, run and (real provider) global caps in one transaction with the
  credential re-verified under a row lock; settle records actual usage (overspend recorded, not
  clamped); unsettled reservations are charged in full when the attempt closes or is reaped. Provider
  keys exist only in the proxy environment. Providers: `cassette` replay (default, no spend) and
  `openai_compatible` (refuses to start without `PG_REAL_SPEND_CAP_MICRO_USD > 0`; only tested against a stub).
- **Artifacts** are bounded (1 MB) `bytea` rows in PostgreSQL, served as attachments by the API
  (decision: S3 not needed for v1 function; retention/deletion not yet implemented).
- **Adapters**: `mock` (canned patches/faults), `naive` (single-shot rewrite via the proxy), `anvil`
  (runs the registered `config.command` in the registered image; see `docs/ADAPTERS.md`).

## Run it (Windows/Linux, Docker required)
```
cp .env.example .env            # set PG_DB_PORT if 5432 is taken
docker compose up -d --build    # db, migrate, api, budget-proxy
export PG_DATABASE_URL=postgresql://pg:pg-dev-password@127.0.0.1:${PG_DB_PORT:-5432}/pg \
       PG_AGENT_NETWORK=pg-agents PG_AGENT_PROXY_URL=http://budget-proxy:8081 \
       PG_API_TOKEN=dev-write-token-change-me
uv run proving-ground worker --slots 4 &
uv run proving-ground demo --api http://127.0.0.1:8000     # synthetic suite, 3 agents
```
The worker runs on the host (it needs the Docker engine); a containerized worker is not built.

## Reproduce the verification
```
docker pull python:3.12-slim postgres:17-alpine && docker build -t proving-ground:dev .
PG_PLATFORM_TESTS=1 uv run pytest -q      # starts its own PostgreSQL container
# or use an existing server: PG_TEST_DATABASE_URL=postgresql://pg:pg@localhost:5432/postgres
```
Coverage: `test_queue` (leases, fencing, reaping), `test_proxy` (caps under concurrency, credential
races, malformed upstream), `test_recovery` (hard-killed worker subprocess, graceful stop, cancel),
`test_worker`, `test_api` (idempotency, reuse, comparisons/gates), `test_e2e` (API + workers +
proxy container on an internal network, isolation probe, runaway agent). CI job `platform-runtime`.

## Budget enforcement vs. billing guarantee

The proxy **enforces a ledger**; it does not guarantee what a provider invoices.

- Before each upstream call it reserves a worst case: prompt bytes (an upper bound on input tokens)
  times the configured input price, plus the requested `max_tokens` (clamped to
  `PG_MAX_REQUEST_TOKENS`) times the output price. The reservation is atomic across trial, run
  and global caps, so concurrent calls cannot jointly exceed them.
- Only definite non-billable failures (connect error; HTTP 400/401/403/404/413/422/429, 429 being an
  assumption that rate-limited requests are not billed) release the reservation. Anything
  after dispatch with an unknown billing result (timeout, lost connection, 5xx, malformed 200, proxy
  or settlement DB failure) is **charged at the reserved maximum** with status `charged_unsettled`
  and an `uncertain: <reason>` detail. A crash or reaped attempt is closed the same way.
- Provider-reported usage above the reservation is charged in full and recorded as overspend.
- The bound holds only under the declared contract: the listed models honour `max_tokens` as a hard
  limit on all billed output (no hidden reasoning tokens) and the configured prices are the real
  tariff. The real provider refuses to start unless models, prices, pricing table, a spend cap and
  `PG_ASSERT_BOUNDED_COMPLETION=1` are set explicitly. Beyond that contract, or for caching or
  batch discounts and provider-side changes, nothing is guaranteed: use provider-side limits too.
- Verification uses mock transports and cassettes only; no real provider was called.

## Known gaps
No task execution for imported SWE-bench-shaped tasks (pinned images/F2P-P2P binding pending);
failure-label and flakiness endpoints not wired; artifact retention/deletion absent; static bearer
tokens only; real-provider path never run against a real API; worker not containerized.
