# Proving Ground end-to-end evaluation demo

Recorded on 2026-12-10 from a clean checkout of `5955ad4927f531cb8b5fb3e4bc88eed7dcbac667`.
The API, host worker, and Docker scorer completed **24 synthetic trials**. The offline verifier reproduced **12 paired outcomes** and detected a change to one exported result.

## What was run
Isolated Compose project `pgevid` (PostgreSQL 17, migrate, API, budget proxy; ports 25432/28000; own
network `pgevid-agents`, own volume) plus a host worker (4 slots, Docker sandbox, scorer
`docker-unittest-runner`, image `python:3.12-slim@sha256:5b5fe805…ec15016`). Provider: cassette replay (no paid calls).
Suite `synthetic/synthetic-v1` (4 tasks) x seeds 0,1,2. Base = `naive-baseline/1`, candidate = `mock-gold/1`.
Both runs completed 12/12 agent-side trials, no exclusions. Comparison created through `POST /v1/comparisons`
(confidence 0.9, 2000 bootstrap resamples, seed 0).

## Results

| Metric | Recorded result |
|---|---|
| Base resolved / candidate resolved | 6/12 vs 12/12 |
| Paired table (12 pairs) | both 6, only-candidate 6, only-base 0, neither 0 |
| Task-mean difference | +0.50, 90% CI [-0.179, 1.179] (task-cluster t interval, `pg-analysis/1`) |
| Flips | `syn-reverse` fixed, `syn-clamp` fixed (3 of 3 seeds each) |
| Design support | **not supported**: `unvalidated_small_sample: 4 tasks < 40` |
| MDE | unavailable (`assumption_required: task_concentration and effect_sd`) |
| Cost delta per resolved task | -$0.0005115 (cassette-priced mock cost) |
| Gate | none registered or evaluated |

The confidence interval includes zero and extends beyond [-1, 1]. Proving Ground flags the four-task design as unsupported for inference.

[Outcome summary](outcome.json) · [Stored comparison](raw/comparison.stored.json) · [Base export](raw/results.base.json) · [Candidate export](raw/results.candidate.json)

## Independent reproduction
`scripts/reproduce_comparison.py` needs only `raw/` (no API, no DB). Check A re-runs
`proving_ground.analysis.compare` on the exported `analysis_rows` with the stored parameters and requires byte-equal
JSON to the stored analysis, plus equal matched-set hash. Check B recomputes the paired table, pair count, task-mean
difference and flip count with the stdlib only. Result: 6/6 checks pass. Negative control: flipping one exported
`resolved` value makes 3 checks fail (exit 1).

## Reproduce

Keep this evidence directory separate from the checkout so the scripts stay available when you switch to the recorded source revision. In the commands below, set `$evidence` to its absolute path. Run from the Proving Ground checkout.

```powershell
git switch --detach 5955ad4927f531cb8b5fb3e4bc88eed7dcbac667
uv sync --locked --python 3.12
docker pull python:3.12-slim
docker pull postgres:17-alpine
Copy-Item "$evidence/scripts/evid.env.example" "$evidence/evid.env"
# Fill the three placeholders in evid.env with distinct random hex values.
docker compose -p pgevid --env-file "$evidence/evid.env" up -d --build
```

In a separate PowerShell terminal in the checkout, use the password you set and run this demo's worker in the foreground.

```powershell
$env:PG_DATABASE_URL = 'postgresql://pg:<POSTGRES_PASSWORD>@127.0.0.1:25432/pg'
$env:PG_AGENT_NETWORK = 'pgevid-agents'
$env:PG_AGENT_PROXY_URL = 'http://budget-proxy:8081'
uv run --locked proving-ground worker --slots 4
```

In the first terminal, supply the write token you set and run the demo.

```powershell
$env:PG_API_TOKEN = '<PG_API_TOKEN>'
uv run --locked python "$evidence/scripts/run_evaluation.py" --api http://127.0.0.1:28000 --out "$evidence/reproduced"
uv run --locked python "$evidence/scripts/reproduce_comparison.py" --raw "$evidence/reproduced"
# Stop the worker you started with Ctrl+C in its own terminal.
docker compose -p pgevid --env-file "$evidence/evid.env" down -v
```
IDs, timestamps, and trial hashes differ between runs. The table, difference, and matched-set hash for the same suite should match.

## 90-second demo walkthrough
1. (0-15s) `docker compose -p pgevid ps`: isolated stack, own ports; show the worker log.
2. (15-35s) Run `run_evaluation.py`: two runs (naive vs gold) over 4 tasks x 3 seeds execute in sandboxed containers.
3. (35-55s) Open `raw/comparison.stored.json`: 2x2 table, +0.50 difference, two flipped tasks, wide CI.
4. (55-70s) Point at `design_support.supported=false` and MDE `unavailable`: the tool refuses to oversell.
5. (70-90s) Run `reproduce_comparison.py`: 6/6 pass; edit one `resolved` and rerun to show it fail.

## Limits
- Synthetic, 4 tasks, mock/naive agents: no real-agent, benchmark or provider evidence; no human labels; no gate run;
  no real GitHub CI gate.
- Scorer guarantees hold for cooperative agents only (README threat model). Fixtures are trusted and benign.
- Check A reuses the platform's own analysis code, so it proves determinism and storage fidelity, not statistical
  correctness; Check B covers only table/difference/flips, not the CI or bootstrap.
- Single run, single machine (Windows 11, Docker 29.10.1, uv 0.12.7); `uv sync` and `docker build` fetched
  packages from public registries (free). `raw/` was scanned for the generated secrets and the local username: none found.
- Run IDs identify local ephemeral data; the stack was torn down after export.
