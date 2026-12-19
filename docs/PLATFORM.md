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
- **Artifacts** are bounded (1 MB) `bytea` rows in PostgreSQL, served as attachments by the API.
  [Quotas, retention pruning, and tombstones](ARTIFACTS.md) bound and track stored payloads.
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

### Several projects on one Docker engine
Container, volume and default network names are prefixed by the Compose project, but the agents network is
engine-global (`pg-agents` by default), so a second project would collide with the first. Give each project its
own project name (`-p`), host ports, `PG_AGENT_NETWORK` and its own env file; each project gets its own `pgdata`
volume. The worker must use the same `PG_AGENT_NETWORK` (and database credentials) as the project it serves.

Shell: bash/zsh (on Windows use Git Bash; PowerShell needs equivalent commands). The env files hold secrets, so
keep them outside the repository and never print them. Replace each `<...>` placeholder with a value you choose;
the example uses `$EDITOR` so no secret appears on a command line or in the output.
```bash
ENVDIR="$HOME/.config/proving-ground"; mkdir -p "$ENVDIR"
# 1) create both env files from the template (they then differ in name, ports and network)
cp .env.example "$ENVDIR/alpha.env"
sed -e 's/^PG_DB_PORT=.*/PG_DB_PORT=5433/' -e 's/^PG_API_PORT=.*/PG_API_PORT=8001/'     -e 's/^PG_AGENT_NETWORK=.*/PG_AGENT_NETWORK=pg-agents-beta/' .env.example > "$ENVDIR/beta.env"
# 2) set your own POSTGRES_PASSWORD=<password>, PG_API_TOKEN=<write-token>, PG_READ_TOKEN=<read-token>
#    in each file (the template's development defaults work for a throwaway local trial)
"${EDITOR:-vi}" "$ENVDIR/alpha.env"; "${EDITOR:-vi}" "$ENVDIR/beta.env"
# 3) start both projects (alpha: ports 5432/8000, network pg-agents; beta: 5433/8001, pg-agents-beta)
docker compose -p alpha --env-file "$ENVDIR/alpha.env" up -d --build
docker compose -p beta  --env-file "$ENVDIR/beta.env"  up -d --build
# 4) run a worker for beta using the values configured in its env file (nothing is echoed)
( set -a; . "$ENVDIR/beta.env"; set +a
  export PG_DATABASE_URL="postgresql://pg:${POSTGRES_PASSWORD}@127.0.0.1:${PG_DB_PORT}/pg"          PG_AGENT_PROXY_URL=http://budget-proxy:8081
  uv run proving-ground worker --slots 4 )          # PG_AGENT_NETWORK comes from beta.env
# 5) remove only beta and its volume
docker compose -p beta --env-file "$ENVDIR/beta.env" down -v
```
Use the same `--env-file` and `-p` on every later `docker compose` command for a project.
Leaving `PG_AGENT_NETWORK` unset keeps the previous behaviour (`pg-agents`).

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

## Imported-suite binding, execution, controls, flakiness

**Binding.** `POST /v1/suites/bind` takes a verified `pg-suite/1` suite, the `expected_suite_hash`
the caller trusts, digest-pinned `images` (where the importer left `image` null) and a trusted
`scorer` {id, digest-pinned image, command}. It stores one immutable plan per task (repo, base and
setup commit, issue text, image digest, setup steps, tags, limits, F2P/P2P sets, scorer identity),
registers an executable suite version, and keeps gold/test material in `task_hidden`, which no read
model selects. Unkeyed hashes prove consistency, not authorship: the write token is the trust anchor.

**Execution of bound tasks** (`bound_exec.py`, `agent_runtime/bound_runner.py`). Image contract:
the task image has `python3`, the repository at `/repo` checked out at the plan's base commit, and
the label `pg.base_commit=<sha>`; the trusted scoring command and its tooling must live *outside*
the repo (agents can overwrite repo files) and must locate the repository via the `PG_REPO`
environment variable / current directory, not a hard-coded `/repo`. The image reference must resolve locally (never pulled)
to the pinned digest and label, otherwise the trial is `scorer_error`, not an agent failure.
1. Export: a no-network container (non-root, read-only, caps dropped, plan limits) lists the repo's
   text files (<=2000 files, <=8 MB, <=256 KB each) and the worker builds the agent bundle from them
   plus `issue_text`. Hints, gold and tests are never sent.
2. Agent: unchanged sandbox and budget proxy. The submission is full-file replacements of existing
   or new paths (`replacements`), or a strict `pg-unified-diff/1` patch that the host applies to the
   exported baseline (see `docs/ADAPTERS.md`, *Submission formats*). Paths that are
   unsafe, under `.git`, symlinks or outside the repo, and any invalid diff, make the trial `agent_error`.
3. Score: a *fresh* container from the same image: no network, no host mounts, all caps dropped,
   non-root (uid 65534), **read-only root filesystem**, memory/CPU/PID caps from the plan. The only
   writable places are a 32 MB `/tmp` and a `/work` tmpfs of `memory_mb/2 - 32` MB, so all scratch
   stays within half the memory cap (RAM-backed) and runaway writes hit ENOSPC while the runtime
   keeps the other half. The runner copies the repo into
   `/work/repo` (a repo that does not fit is a `scorer_error`), applies the replacements, restores
   the files the hidden tests touch, writes the hidden `test_files`/applies `test_patch`, runs the
   setup steps (workspace-local only: the root is read-only) and the trusted command with
   `PG_REPO`, `PG_CASES` set. Output is drained into a fixed 6 KB tail and the command's process
   group is killed on timeout. The command must write a JSON list of `{name, status}` to
   `$PG_CASES`; names must equal the plan's F2P/P2P identifiers (a log parser for a real harness
   is the scorer's job; `scorers/pg_pytest_score.py` is one for pytest, see `docs/ADAPTERS.md`).
4. Verdict: resolved only if the scoring command exited 0 **and** `binding.evaluate_cases` finds
   every F2P and P2P case present and `passed`. A nonzero exit or signal kill, and missing,
   skipped, errored, duplicate or malformed reports, are never success.
Images (task and agent) that declare a Docker `VOLUME` are rejected (`scorer_error`): anonymous
volumes are writable, uncapped and bypass `--read-only`. Agent containers run with
`min(run limits, task limits)` for memory/CPU/PIDs/time, and each result's provenance records
`agent_effective_limits` and `scorer_effective_limits`. Containers are removed with
`docker rm -fv <exact name>` (their anonymous volumes included); nothing here ever runs a
prune or engine-wide cleanup. Export size is bounded on JSON-encoded UTF-8 bytes (10 MB).
Scoring always runs in the task image. A binding may omit `scorer.image` or set it equal to the task
image (bind otherwise returns 422); the plan records the effective image. Task limits below the
supported minimum (memory 128 MB, 8 PIDs, 0.1 CPU, 1 s) are rejected at bind time and again at
execution (`scorer_error`); limits above the server ceilings (4096 MB, 4 CPUs, 1024 PIDs) are
lowered and the effective limits are stored in each result's provenance. Hostile repository code
shares the container with the scoring command and could forge the case report: the threat model is
cooperative or merely buggy agents, not an adversary that has code execution in the scorer. The
unified-diff submission applier (`patching.py`) and the hidden-test `test_patch` applier in the runner are both strict
(text only, exact context, no renames or binary hunks).

**Controls.** `POST /v1/suites/{id}/controls/run?version=` creates (idempotently) a gold and an empty
run using server-created agents (adapter `control_gold` / `control_empty`, which `POST /v1/agents`
cannot register): gold submits the hidden gold patch, empty submits nothing, both are scored by the
same path with no agent container. `POST /v1/suites/controls` records an append-only attempt;
`controls_verified` is true only when the latest passing attempts used those control adapters, while
`controls_attested` also covers writer-chosen runs. Only the newest attempt per kind counts, so a
later failing attempt revokes verification. A suite whose `controls_policy` is `required` refuses
runs from any other agent (409) until controls are verified.

**Controls policy for unbound suites (F5).** `POST /v1/suites/import` takes an optional
`controls_policy`: `required` (the default when omitted) or `waived`. `required` must carry
`controls: {"gold": {task_id: [[path, content], ...]}}` for every task (full-file replacements on
writable paths; validated at import, stored write-once, never returned by read models). The same
`controls/run` endpoint then runs the server-created `control_gold` agent (submits the stored gold)
and `control_empty` agent (submits nothing) through the normal fresh-container scorer, and
`POST /v1/suites/controls` verifies them exactly as for bound suites. `waived` is an explicit,
immutable writer choice kept for backward compatibility: such a suite (and every suite imported
before migration 0040) reports `controls_policy: waived`, cannot start control runs and can never be
`controls_verified`; a writer pointing `POST /v1/suites/controls` at ordinary mock runs is
"attested" only. Re-importing a version with a different policy or gold is a 409.

**Controls are bound to the scorer environment.** Each control attempt records, per task hash, the
scorer identity that actually scored it (image, resolved image ID, runner hash). A run pair verifies
only if gold and empty were scored in the same environment; `controls_verified` is evidence per
environment (`controls_environments`), and within an environment the newest attempt per kind decides
(a later failing generation revokes it). Comparison and gate eligibility is checked against the
environment that scored every completed trial of the compared runs, so a pass for runner A / image A
never authorises metrics produced under runner B / image B (409 at comparison creation, pass withheld
at gate time). Run creation cannot know the environment yet and only needs some verified environment.
After an environment change request fresh controls with
`POST /v1/suites/{id}/controls/run?version=&generation=<id>`: the same generation is idempotent,
a new one creates new runs and never rewrites history. Attempts recorded before this change carry no
environment and therefore request a fresh generation.
Claims fail closed: `POST /v1/comparisons` returns 409 when a `required` suite lacks verified
controls, comparison and gate responses carry `controls: {verified, waived, suites}`, and a gate
`pass` is withheld (`inconclusive`, with a reason) whenever the compared suites are not verified,
evaluated at read time so later verification or revocation is honored. The synthetic `demo` and the
action smoke import with `required` and run the real controls first; the fixture default
(`synthetic_suite.import_body`) is `waived`. Limits: the gold is writer-supplied (as for bound
suites), so verified controls show the scorer separates the supplied gold from an empty submission,
not that the gold is a correct fix.

**MDE assumptions (F17).** A gate policy may declare `mde_assumptions` (`discordance` for single-seed
designs; `task_concentration` and `effect_sd` for repeated-seed designs). They are part of the policy
digest, so changing them is a new policy version, and `POST /v1/gates/check` computes the MDE from
them and pins it in the stored check; responses label it with `mde.assumption_source`
(`policy:<name>@<digest prefix>` or `comparison_request` for per-comparison `mde_assumptions`). A policy
that declares none leaves the MDE `unavailable` ("assumption_required"): nothing is guessed or derived
from the data. The numbers are only as good as the declared assumptions; there is no pilot-derived default.

**Scorer reruns (F18).** `POST /v1/runs` accepts `scorer_reruns` (integer 0-3, default 0). When set,
the worker scores each completed trial's frozen submission up to that many extra times in fresh
containers. The observations are returned to the caller and written append-only to `scorer_reruns`
in the same transaction as the authoritative result under the lease fence, so a fenced, cancelled or
retried attempt leaves none and can inherit none. The first score stays authoritative and is never
changed. Each observation records its outcome, resolution, redacted case list plus the digest of the
unredacted canonical (name, status) set, a `redacted` flag, and the scorer environment (image, resolved
image id, runner hash) at scoring time. Wall time: all reruns of a trial share one extra
`score_timeout_s` (so scorer wall time is at most twice the normal budget plus container start);
control runs and infra failures are not rerun, and no provider spend is involved.
`GET /v1/runs/{id}/flakiness` returns a `scorer_reruns` block. A trial is `flaky` only if a rerun in
the same environment and with the same normal outcome differs from the first result in resolution or
case set; reruns in another environment (moved tag, new runner) or ending in infra/scorer errors make
the trial `not_comparable`, fewer observations than configured make it `incomplete`; neither is ever
counted as `stable`. This is evidence about the scorer, not a correction to metrics; a hostile
submission can still make every pass agree. The unbound scorer image is resolved to its immutable ID once, before the first score, and the first score and every rerun execute that ID (`docker run <id>`), so a tag that moves mid-trial neither changes what ran nor misreports it; provenance keeps the configured tag (`scorer_image`) and the executed ID (`scorer_image_id`, empty when nothing was scored). Bound images are digest-pinned.

**Flakiness.** `GET /v1/runs/{id}/flakiness` returns `analysis.consistency_summary` and p50/p95
latency; trial detail carries `analysis_tags` (status-derived; traces have no tool events yet).

## Recompute a comparison

`GET /v1/runs/{id}/results` includes `analysis_rows`, the same task-level inputs used by the
platform comparison. Fetch the base and candidate rows in that order. With the recorded
`analysis.analysis_version`, pass those rows to `proving_ground.analysis.compare` using
`analysis.confidence`, `analysis.bootstrap.resamples` as `bootstrap_resamples`, and
`analysis.bootstrap.seed` as `bootstrap_seed` from the comparison response. The returned
object can be compared directly with the stored `analysis` object. The existing `results`
field retains its trial detail format.

## Known gaps
No SWE-bench result has been produced: execution is tested only on a locally built synthetic repo image, the only log-free scorer adapter is `scorers/pg_pytest_score.py` for pytest (run on a synthetic repo only; no public repo or harness other than pytest), and the scorer shares a container with the code under test. Agents see at most 8 MB / 2000 text files of a repo, submit full-file replacements only and receive no diff of the original in trial detail. Static bearer
tokens only; real-provider path never run against a real API; worker not containerized.

Known limitation: `leases.claim` uses `FOR UPDATE SKIP LOCKED` on the run row, so simultaneous claimers
can get `None` while work is queued (a worker then waits `poll_s`). Invariants hold; throughput with
few runs and many workers is lower than ideal.
