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

## Use it with the service
Serve this folder from the same origin as the API (or behind a proxy that adds the token), leave
`config.json` as is, and open `index.html`. Not yet verified against a running backend; see the
gaps in CONTRACT.md.

## Checks
`node --test dashboard/tests/lib.test.mjs` (needs Node 20+). Not yet run by the repository's CI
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
