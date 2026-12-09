# Review dashboard

A static page (HTML, CSS and ES modules, no build step, no dependencies) for reading runs,
comparisons and trials. It reads the versioned API in [CONTRACT.md](CONTRACT.md).

## See it in 30 seconds (labeled sample data, no server needed)

```
cd dashboard
python -m http.server 8765
# open http://localhost:8765/index.html?fixtures=1
```

A banner says the numbers are samples. They come from `tools/make_fixtures.py` (seeded random
data, placeholder statistics) and are not evaluation results. Regenerate with
`python dashboard/tools/make_fixtures.py`.

## Run it against the real backend (verified on this machine, 2026-12-09)
The browser never holds an API token. `tools/serve.py` serves only the dashboard files and forwards six read routes (`/v1/runs`, `/v1/runs/{id}`, `/v1/runs/{id}/trials`, `/v1/trials/{id}`, `/v1/comparisons`, `/v1/comparisons/{id}`) with the read token. It answers only to its own Host (`127.0.0.1:PORT` or `localhost:PORT`, which blocks DNS rebinding), refuses cross-site Origins, never follows redirects, and the `--api` URL must be https (http only for localhost, no credentials, path or query).
```
docker run -d --name pg-db -e POSTGRES_USER=pg -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=pg -p 127.0.0.1:55433:5432 postgres:17-alpine
export PG_DATABASE_URL=postgresql://pg:pg@127.0.0.1:55433/pg PG_API_TOKEN=<write> PG_READ_TOKEN=<read>
uv run proving-ground migrate
uv run proving-ground serve --port 8110 &        # API
uv run proving-ground worker --slots 4 &         # needs Docker; image python:3.12-slim pulled
uv run python tests/live/seed_live.py http://127.0.0.1:8110 demo1   # synthetic harness runs via the action flow
python dashboard/tools/serve.py --api http://127.0.0.1:8110 --port 8770   # then open http://127.0.0.1:8770/
```
Everything shown is the platform's synthetic harness suite with mock agents: it checks the platform and says nothing about agent ability.
`PG_LIVE_API=http://127.0.0.1:8110 PG_API_TOKEN=... PG_READ_TOKEN=... uv run pytest tests/live` checks the endpoint fields the page reads and the action's base-reuse and fresh-candidate behaviour.

## Use it with the service (other setups)
Serve this folder from the same origin as the API (or behind a proxy that adds the token), leave
`config.json` as is, and open `index.html`. See the gaps in CONTRACT.md.

## Checks
`node --test "dashboard/tests/*.test.mjs"` (needs Node 20+). Not yet run by the repository's CI
workflow, which is outside this slice.
Rendering was checked in a real browser at desktop and 390 px width (dark and light colour schemes follow the system).

## Requirement coverage
| Requirement | State |
|---|---|
| Run list with agent, suite, status, resolve rate with 95% interval, cost per resolved task | Done |
| Uncertainty and MDE on comparisons, assumptions shown | Done, values come from the service |
| Paired outcome table, changed tasks, links to trajectories | Done |
| Per-trial scorer cases, attempts, redacted trajectory, patch | Done |
| Consistency (always/sometimes/never) and hard tasks per run | Done; scorer flake only if the service sends it |
| Cost against quality plot with intervals | Done; runs without a resolved task are listed, not plotted |
| Live status | Bounded polling; event stream not used |
| Empty, loading, error, inconclusive, unknown-version states | Done |
| Suite import provenance | Shown if the service supplies it; otherwise a warning. No importer here |
| Calibrated failure classifier | Labels show source and calibration flag only. No agreement figure is shown or invented; no human label set exists in this repo |
| Gate verdict | Displayed with policy, thresholds and reasons; computed elsewhere |
| Not done | Cross-run hard-task view, filtering and search, CSV export, authentication UI |
