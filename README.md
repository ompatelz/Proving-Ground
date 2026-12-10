# Proving Ground

**A self-hosted platform that runs coding agents in isolated sandboxes, records their trials, and
compares agent versions on the same tasks with paired statistics and a versioned regression gate.**

## Status (read first)

Audited at `main` **24b34ca** on 2026-12-09. The platform *machinery* is built and verified on
**synthetic harness data**: PostgreSQL queue with leases, sandboxed agent execution, a budget
proxy, paired statistics, a gate, a dashboard, a GitHub Action, a management CLI, artifact retention
and failure annotations. **Nothing here is a measured result about a real agent.** There is no real
agent benchmark, no public-benchmark run, no human-labelled agreement figure, no real provider call
and no real GitHub pull-request gate run. Do not quote any of those.

| Area | State | Where |
|---|---|---|
| Scorer + SQLite evidence store, controls CLI | implemented, verified (synthetic suite) | `scorer.py`, `store.py`, `cli.py`, `tests/test_controls.py` |
| PostgreSQL platform: API, leases, host worker, sandbox, budget proxy | implemented, verified (synthetic) | `api.py`, `leases.py`, `worker.py`, `sandbox.py`, `proxy.py`, `docs/PLATFORM.md` |
| Paired statistics, MDE, failure taxonomy, gate | implemented, simulation-validated | `analysis/`, `docs/STATS.md` |
| Suite importers (custom, SWE-bench file) and execution binding | implemented; **imported tasks cannot run yet** | `importers/`, `binding.py`, `docs/IMPORTERS.md` |
| Review dashboard and gate action | implemented; action never run in a real workflow | `dashboard/`, `action/` |
| Management CLI | implemented | `client_cli.py`, `docs/CLIENT_CLI.md` |
| Artifact quotas, retention, tombstones | implemented | `artifact_lifecycle.py`, `docs/ARTIFACTS.md` |
| Failure annotations and calibration | implemented; **no human labels exist** | `annotations.py`, `docs/ANNOTATIONS.md` |
| Anvil adapter | **local-only, mock mode** smoke (no model, cannot edit) | `adapters/anvil/` |

**Pending, not merged:** PR #18 (`ompatelz/pg-bound-exec`: run image-bound imported tasks, scorer
hardening for unbounded log/disk/exit/image identity; under scorer review) and a queue-only synthetic
1000-trial load tool with a clean Compose smoke (independent of bound execution). Until they land and the final gates pass, the project is **not complete**: see the
requirement-by-requirement [release audit](docs/RELEASE_AUDIT.md), which is the source of truth for
what is verified, partial or absent.

## Quickstart (Windows PowerShell; Linux/macOS: same commands, `export` instead of `$env:`)

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker with a **Linux engine**, Node 22 (only for dashboard
tests). No paid provider, API key or account is needed: the default provider is a recorded
**cassette** replay, so spend is zero by construction.

### 1. Install and check the repository

```powershell
uv sync --locked --python 3.12
uv run ruff check .; uv run ruff format --check .; uv run mypy src
uv run pytest -q                      # PostgreSQL/Docker suites skip unless enabled (step 8); the Anvil smoke runs automatically if a local pg-anvil-adapter:local image exists
```

### 2. Local controls (no database): do the scorer's gold/empty/bad controls behave?

```powershell
docker pull python:3.12-slim
uv run proving-ground controls --output artifacts/controls.json    # new file each time; never overwrites
uv run proving-ground controls --output artifacts/controls2.json --store artifacts/evidence.db
uv run proving-ground summary --store artifacts/evidence.db --run-id <RUN_ID printed on stderr>
```

These are synthetic controls. The scorer is a *cooperative-submission* guarantee (see Threat model).

### 3. Start the platform (Compose: PostgreSQL, migrations, API, budget proxy)

```powershell
Copy-Item .env.example .env       # development defaults; edit POSTGRES_PASSWORD and both tokens
docker compose up -d --build      # db, migrate, api (127.0.0.1:8000), budget-proxy
docker compose ps
```

`compose.yaml` publishes `127.0.0.1:${PG_DB_PORT:-5432}` and `127.0.0.1:${PG_API_PORT:-8000}` (both set in `.env.example`); change them in `.env` if those ports are taken (checked with `docker compose config`: 15432/18000 render as published ports). Point `PG_DATABASE_URL`, `--api` and `PG_API_URL` below at the ports you chose. Compose does not start the
worker: it needs the host Docker engine to launch agent sandboxes.

### 4. Run the host worker

```powershell
$env:PG_DATABASE_URL    = "postgresql://pg:<POSTGRES_PASSWORD from .env>@127.0.0.1:5432/pg"
$env:PG_AGENT_NETWORK   = "pg-agents"                 # internal network: the proxy is the only host reachable
$env:PG_AGENT_PROXY_URL = "http://budget-proxy:8081"
uv run proving-ground worker --slots 4                # leave running in its own terminal
```

### 5. Run the synthetic demo (three mock agents, four synthetic tasks)

The [end-to-end evaluation walkthrough](docs/evidence/synthetic-evaluation/README.md) includes
a recorded synthetic comparison and the exports needed to recompute it offline.

```powershell
$env:PG_API_TOKEN = "<PG_API_TOKEN from .env>"
uv run proving-ground demo --api http://127.0.0.1:8000     # writes artifacts/platform-demo.json
```

### 6. Management CLI (read-only unless you pass `--apply`)

```powershell
$env:PG_API_URL      = "http://127.0.0.1:8000"
$env:PG_CLIENT_TOKEN = "<PG_READ_TOKEN from .env>"       # the write token only for --apply verbs
New-Item -ItemType Directory -Force artifacts | Out-Null   # --out needs an existing directory
uv run python -m proving_ground.client_cli runs list
uv run python -m proving_ground.client_cli --out artifacts/results.json runs results <run_id>   # global options go before the command
```

Full command list, exit codes and safety rules: [docs/CLIENT_CLI.md](docs/CLIENT_CLI.md). Installed
as `proving-ground-client` too.

### 7. Dashboard, artifacts and annotations

```powershell
$env:PG_READ_TOKEN = "<PG_READ_TOKEN from .env>"
uv run python dashboard/tools/serve.py --api http://127.0.0.1:8000 --port 8770   # open http://127.0.0.1:8770/
# without a backend: cd dashboard; python -m http.server 8765  -> /index.html?fixtures=1 (labelled sample data)
$h = @{ Authorization = "Bearer $env:PG_READ_TOKEN" }
Invoke-RestMethod -Headers $h http://127.0.0.1:8000/v1/artifacts/usage                 # quota/usage counters
Invoke-RestMethod -Headers $h http://127.0.0.1:8000/v1/annotations/labelsets           # failure-label sets
```

Artifact bytes: `GET /v1/trials/{id}/artifacts/{kind}` (attachment; `410` with metadata once pruned or
quota-dropped). Retention/prune and annotation writes need the write token: see
[docs/ARTIFACTS.md](docs/ARTIFACTS.md) and [docs/ANNOTATIONS.md](docs/ANNOTATIONS.md). The CI
gate action: [action/README.md](action/README.md).

### 8. Run the full verification yourself

```powershell
docker pull python:3.12-slim postgres:17-alpine; docker build -t proving-ground:dev .
$env:PG_DOCKER_TESTS = "1"; $env:PG_PLATFORM_TESTS = "1"   # real containers, own PostgreSQL container
uv run pytest -q
node --test "dashboard/tests/*.test.mjs"
```

Stop everything with `docker compose down` (add `-v` to delete the database volume).

## What the evidence is (and is not)

* Synthetic suite and **mock/naive agents** only. A run's `synthetic` flag is carried through results
  and the dashboard/action refuse to present it as real.
* CI (`.github/workflows/checks.yml`: `quality` on Ubuntu and Windows, `container-controls`,
  `platform-runtime`; `dashboard-tests.yml`) runs on every PR; see the audit for the exact tests behind
  each requirement and `docs/STATS.md` for the statistical simulation tables (simulation, not agent data).
* Run artifacts you can inspect: `artifacts/controls.json`, `artifacts/platform-demo.json` (git-ignored
  defaults), `dashboard/tests/captured/` (real API responses from the synthetic harness), and
  `adapters/anvil/README.md` (the one local mock-Anvil run).
* **Anvil** (merged #16) is a local optional adapter: the real Anvil CLI in its default scripted mock mode
  inside the platform sandbox. It cannot edit files, calls no model and always yields an empty, unresolved
  patch. It proves the adapter boundary only; Anvil has no license file, so the image is never published.

## Threat model and trust assumptions

* **Supported: cooperative or buggy agents and inputs.** Agent containers are non-root, read-only, no
  capabilities, CPU/memory/PID/tmpfs capped, no host mounts, no network except the budget proxy, and hold only
  a short-lived trial credential. Infrastructure failures never count against an agent.
* **Not supported: hostile submissions.** Scored code shares a process with the unittest runner and can
  forge results. Public wording must say "reliable for cooperative agents".
* **Bound assumptions:** images and scorers are trusted inputs you register; a task is only as reproducible as
  its image digest and scorer. Imported-suite hashes prove consistency, not authorship: the write token is
  the trust anchor. Auth is static read/write bearer tokens (no rotation, no per-user identity).
* **Synthetic vs observed:** results carry which they are. A measured outcome (a real agent's resolve rate,
  human-label agreement) needs retained artifacts; none exists.
* **Budget accounting is a ledger, not a billing guarantee.** The proxy reserves each call's worst case against
  trial, run and global caps atomically; unknown-billing outcomes after dispatch (timeouts, 5xx, crashes) are
  charged at the reserved maximum and marked `uncertain`; provider-reported overspend is recorded, not
  clamped. The bound holds only if the listed models honour `max_tokens` and the configured prices are the real
  tariff; use provider-side limits too ([docs/PLATFORM.md](docs/PLATFORM.md)).
* **Providers:** `cassette` (default) spends nothing. `openai_compatible` is optional, refuses to start
  without an explicit spend cap, prices, and `PG_ASSERT_BOUNDED_COMPLETION=1`, and has **only been tested
  against a stub**. Treat any real-spend run as unverified until one capped, supervised run is recorded;
  provider attestation (an independent usage record) is optional and not implemented.

## Documentation map

[Release audit (F1-F25, gates, plan)](docs/RELEASE_AUDIT.md) · [Project status](docs/PROJECT_STATUS.md) ·
[Requirements](docs/REQUIREMENTS.md) · [Platform](docs/PLATFORM.md) · [Adapters](docs/ADAPTERS.md) ·
[Statistics](docs/STATS.md) · [Importers](docs/IMPORTERS.md) · [Client CLI](docs/CLIENT_CLI.md) ·
[Artifacts](docs/ARTIFACTS.md) · [Annotations](docs/ANNOTATIONS.md) · [Dashboard](dashboard/README.md) ·
[Action](action/README.md) · [Anvil adapter](adapters/anvil/README.md) · [Context](docs/PROJECT_CONTEXT.md) ·
[Roadmap](docs/ROADMAP.md) · [Portfolio and evidence rules](docs/PORTFOLIO.md) · [Contributing](CONTRIBUTING.md)
