# Proving Ground

**A self-hosted platform that runs coding agents in isolated sandboxes, records their trials, and
compares agent versions on the same tasks with paired statistics and a versioned regression gate.**

## Status (read first)

Final audit 2026-12-10 at `main` **6871d8c** (test evidence on 5955ad4). The platform *machinery* is built and
verified end to end on **synthetic harness data**. **Nothing here is a measured result about a real agent.** There
is no real-agent benchmark, no public-benchmark run, no human-labelled agreement figure, no real provider call and
no real pull-request gate comment; do not quote any of those. The project is **not claimed complete**: ten
requirements are partial (F4, F5, F6, F7, F9, F12, F13, F17, F18, F19). The source of truth is the
[release audit](docs/RELEASE_AUDIT.md); the short narrative is [PROJECT_STATUS](docs/PROJECT_STATUS.md).

Three things are never mixed: **implemented** (code plus a passing test or command), **measured outcome** (a
number about a real agent or dataset; none exists) and **unavailable external dependency** (a paid provider key,
the public dataset and its terms review, human labellers, Anvil with a model).

| Area | State | Where |
|---|---|---|
| Scorer + SQLite evidence store, controls CLI | implemented, verified (synthetic suite) | `scorer.py`, `store.py`, `cli.py`, `tests/test_controls.py` |
| PostgreSQL platform: API, leases, host worker, sandbox, budget proxy | implemented, verified (synthetic) | `api.py`, `leases.py`, `worker.py`, `sandbox.py`, `proxy.py`, `docs/PLATFORM.md` |
| Image-bound task execution: hidden-test scoring, F2P/P2P rule, gold/empty controls, bounded scorer limits | implemented; run live on a **locally built synthetic repo image** only; no real repo image or log-parser scorer | `bound_exec.py`, `agent_runtime/bound_runner.py`, `binding.py` |
| Paired statistics, MDE, failure taxonomy, gate | implemented, simulation-validated | `analysis/`, `docs/STATS.md` |
| Suite importers (custom, SWE-bench file) | implemented; no real dataset acquired | `importers/`, `docs/IMPORTERS.md` |
| Review dashboard | implemented; live check on synthetic data at a **real 390 px and 1280 px viewport** (CDP); a clipping defect found there was fixed in PR #31 (merged) | `dashboard/`, `dashboard/tools/viewport_check.mjs` |
| Gate action | implemented; ran on a real GitHub runner (synthetic data, runner-local API); no real PR comment | `action/`, `.github/workflows/action-integration.yml` |
| Management CLI, artifact quotas/retention, failure annotations | implemented; **no human labels exist** | `client_cli.py`, `artifact_lifecycle.py`, `annotations.py` |
| Queue-only benchmark | measured on one laptop, **queue only, not agent throughput** | `tools/benchmark_queue.py`, `docs/BENCHMARKS.md` |
| Anvil adapter | **local-only, mock mode** smoke (no model, cannot edit) | `adapters/anvil/` |

Real limitations that remain true: scored code shares a container with the scoring command (cooperative threat
model only); agents submit **full-file replacements** (they see at most 2000 text files / 8 MB of a repo); a real
benchmark needs a log-parser scorer that writes `PG_CASES`; static bearer tokens; a host-run worker; claims can
return empty while work is queued (`SKIP LOCKED`).

## Prerequisites (beginner checklist, do these once)

You need four tools and about 10 GB of free disk. No paid provider, API key or account is needed: the default
provider replays a recorded **cassette**, so spend is zero by construction.

| Tool | Why | Install (Windows PowerShell) | Check |
|---|---|---|---|
| Git | get the code | `winget install Git.Git` | `git --version` |
| uv (Python manager) | installs Python 3.12 and the locked dependencies | `winget install astral-sh.uv` | `uv --version` |
| Docker Desktop (Linux containers) | sandboxes, PostgreSQL, scorer | `winget install Docker.DockerDesktop`, then start it | `docker info` prints a Server section |
| Node 22 or newer (dashboard tests only) | `node --test` | `winget install OpenJS.NodeJS.LTS` | `node --version` |

Linux/macOS: use your package manager or the vendors' installers; every command below works with `export` in place of `$env:`.
New to the concepts (queues, leases, paired statistics)? [docs/PREREQUISITES.md](docs/PREREQUISITES.md) is a learning plan.

Ordered path: **(1)** clone and install, **(2)** run the local checks, **(3)** start the Compose platform,
**(4)** start the host worker, **(5)** run the synthetic demo, **(6)** use the CLI, **(7)** open the dashboard,
**(8)** optionally run the full verification and the image-bound controls demo (9).

```powershell
git clone <your-fork-or-the-repo-url> Proving-Ground; cd Proving-Ground
```

## Quickstart (Windows PowerShell; Linux/macOS: same commands, `export` instead of `$env:`)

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

### 9. Image-bound controls demo (synthetic)

`tests/test_bound_exec.py` builds a tiny buggy repo image locally, binds a suite to it, runs the **gold and empty
controls**, then scores a fixture agent and a tampering agent with hidden tests. Nothing is pulled but
`python:3.12-slim`; no provider is called:

```powershell
$env:PG_DOCKER_TESTS = "1"; $env:PG_PLATFORM_TESTS = "1"
uv run pytest tests/test_bound_exec.py -q
```

The queue-only benchmark (not agent throughput) is `tools/benchmark_queue.py`; see [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

Stop everything with `docker compose down` (add `-v` to delete the database volume).

## What the evidence is (and is not)

* Synthetic suite and **mock/naive agents** only. A run's `synthetic` flag is carried through results
  and the dashboard/action refuse to present it as real.
* CI (`checks.yml`: `quality` on Ubuntu and Windows, `container-controls`, `platform-runtime`; `dashboard-tests.yml`;
  `action-integration.yml`: the gate action on a real GitHub runner with an ephemeral PostgreSQL and runner-only HTTPS)
  runs on every PR; see the audit for the exact tests behind
  each requirement and `docs/STATS.md` for the statistical simulation tables (simulation, not agent data).
* Run artifacts you can inspect: `artifacts/controls.json`, `artifacts/platform-demo.json` (git-ignored
  defaults), `dashboard/tests/captured/` (real API responses from the synthetic harness), and
  `adapters/anvil/README.md` (the one local mock-Anvil run).
* Final local evidence (counts, the live image-bound run, the dashboard pass) is tabulated in
  [RELEASE_AUDIT](docs/RELEASE_AUDIT.md#commands-and-what-was-actually-run); it is one machine's observation.
* **Anvil** (merged #16) is a local optional adapter: the real Anvil CLI in its default scripted mock mode
  inside the platform sandbox. It cannot edit files, calls no model and always yields an empty, unresolved
  patch. It proves the adapter boundary only; Anvil has no license file, so the image is never published.

## Threat model and trust assumptions

* **Supported: cooperative or buggy agents and inputs.** Agent containers are non-root, read-only, no
  capabilities, CPU/memory/PID/tmpfs capped, no host mounts, no network except the budget proxy, and hold only
  a short-lived trial credential. Infrastructure failures never count against an agent.
* **Not supported: hostile submissions.** Scored code shares a container (and, for unittest runs, a process) with the
  scoring command and can forge the case report; hidden tests are restored after a submission, which stops
  accidental tampering, not an adversary. Public wording must say "reliable for cooperative agents".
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

[Release audit (F1-F25, gates, remaining work)](docs/RELEASE_AUDIT.md) · [Project status](docs/PROJECT_STATUS.md) ·
[Requirements](docs/REQUIREMENTS.md) · [Platform](docs/PLATFORM.md) · [Adapters](docs/ADAPTERS.md) ·
[Statistics](docs/STATS.md) · [Benchmarks](docs/BENCHMARKS.md) · [Importers](docs/IMPORTERS.md) · [Client CLI](docs/CLIENT_CLI.md) ·
[Artifacts](docs/ARTIFACTS.md) · [Annotations](docs/ANNOTATIONS.md) · [Dashboard](dashboard/README.md) ·
[Action](action/README.md) · [Anvil adapter](adapters/anvil/README.md) · [Context](docs/PROJECT_CONTEXT.md) ·
[Roadmap](docs/ROADMAP.md) · [Portfolio and evidence rules](docs/PORTFOLIO.md) · [Contributing](CONTRIBUTING.md)
