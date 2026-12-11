# Project status

**Current state as of 2026-12-10, `main` 6871d8c.** The platform is implemented and verified end to end on
**synthetic harness data**: PostgreSQL queue with leases, sandboxed agents, budget proxy, image-bound task execution
with hidden-test scoring and gold/empty controls, paired statistics and a gate, a dashboard, the gate action (run on
a real GitHub runner), a management CLI, artifact retention and failure annotations. **The project is not claimed
complete**: ten requirements are partial and **no measured outcome exists** (no real agent run, no public
benchmark, no human-label agreement, no real PR gate comment). The requirement-by-requirement truth is
[RELEASE_AUDIT.md](RELEASE_AUDIT.md); this file is the short narrative. Historical notes are last.

Three kinds of statement are kept apart everywhere in these docs: **product implemented** (the code exists and a
test or command passed), **measured outcome** (a number about a real agent, public benchmark or human agreement;
none exists) and **unavailable external dependency** (a paid provider key, the public dataset and its terms
review, human labellers, Anvil with a model).

## What exists on main (merged slices)

| PR | Slice | Main modules | Main tests |
|---|---|---|---|
| #1-#4 | Scorer, task manifests, structured scoring, SQLite evidence store, `controls`/`summary` CLI | `scorer.py`, `_runner.py`, `manifests.py`, `store.py`, `cli.py` | `test_controls.py`, `test_manifests.py`, `test_store.py`, `test_interrupted_runs.py` |
| #8 | Statistics, comparison policy, failure taxonomy (`pg-analysis/1`) | `analysis/` | `test_analysis_*.py`, `analysis/validation.py` |
| #9 | Pinned SWE-bench/custom suite importers (`pg-importers/1`) | `importers/` | `test_importers*.py` |
| #11 | PostgreSQL platform: API, leased workers, budget proxy, sandboxes | `api.py`, `leases.py`, `worker.py`, `sandbox.py`, `proxy.py`, `budget.py`, `registry.py`, `comparisons.py`, `views.py` | `test_api.py`, `test_queue.py`, `test_recovery.py`, `test_proxy.py`, `test_worker.py`, `test_e2e.py` |
| #10 | Review dashboard and regression-gate action | `dashboard/`, `action/` | `dashboard/tests/*.test.mjs`, `test_dashboard_server.py`, `test_action.py`, `tests/live/` |
| #13 | Management client CLI | `client_cli.py` | `test_client_cli.py`, `tests/live/test_client_cli_live.py` |
| #14 | Bounded artifact lifecycle (quotas, prune, tombstones) | `artifact_lifecycle.py`, `artifact_api.py` | `test_artifact_lifecycle.py`, `test_artifact_api.py` |
| #15 | Imported-suite binding, suite controls attestation, flakiness endpoint | `binding.py` | `test_binding.py`, `test_api.py` |
| #16 | Optional Anvil adapter (local, mock mode only) | `adapters/anvil/` | `test_anvil_adapter.py` |
| #17 | Append-only failure annotations with gated calibration | `annotations.py`, `annotations_api.py` | `test_annotations.py` |
| #18 | Image-bound task execution: isolated export, hidden-test scoring, enforced F2P/P2P, server-created gold/empty controls, bounded scorer limits | `bound_exec.py`, `agent_runtime/bound_runner.py`, `binding.py`, `worker.py` | `test_bound_exec.py`, `test_bound_hardening.py`, `test_bound_runner.py`, `test_binding.py` |
| #19 | Recompute a comparison from exported task-level rows (F21) | `views.py`, `comparisons.py` | `test_api.py` |
| #21 | Queue-only Postgres microbenchmark with invariant checks | `tools/benchmark_queue.py`, `docs/BENCHMARKS.md` | `test_benchmark_queue.py` |
| #22, #27 | Anvil smoke unique names; exactly-owned container teardown (`rm -fv`) | tests, benchmark tool | `test_anvil_adapter.py`, `test_benchmark_queue.py` |
| #23 | Compose agents network is overridable (`PG_AGENT_NETWORK`) | `compose.yaml`, `.env.example` | Compose smoke in `docs/BENCHMARKS.md` |
| #24-#26 | Real GitHub-runner action integration: ephemeral PostgreSQL, real API and worker, runner-only HTTPS, `uses: ./action`, default refusal and `allow-synthetic-summary` opt-in | `.github/workflows/action-integration.yml`, `action/` | `tests/live/ci_action_smoke.py`, `tests/live/ci_composite_check.py`, `test_action.py`, `test_action_workflow.py` |
| #12, #20 | Release audit and docs syncs | `docs/RELEASE_AUDIT.md` | none |

## Verification (this machine: Windows 11, Docker Desktop 29.10.1, Python 3.12 via uv)

Evidence commit **5955ad4** (#18); #27 merged afterwards and only changes test/benchmark teardown.

* `ruff`, `ruff format --check`, `mypy src`: pass.
* `uv run pytest -q` (default; the Anvil smoke runs automatically when the local `pg-anvil-adapter:local` image exists, so
  the result depends on the machine's Docker state): **729 passed, 131 skipped, 0 failed.**
* `PG_PLATFORM_TESTS=1 PG_DOCKER_TESTS=1 uv run pytest -q` (own PostgreSQL container, real sandboxes):
  **841 passed, 19 skipped, 0 failed** (13m02s). Skips are live-stack tests, Windows symlink permission and one
  inapplicable mutation. `tests/live` against a hand-started stack: 3 and 8 passed.
* `node --test "dashboard/tests/*.test.mjs"`: **10/10**.
* **Real image-bound run** (locally built synthetic repo image, mock agents): a run before controls was refused (409);
  gold 2/2 resolved, empty 0/2 resolved, `controls_verified: true`; a fixture agent resolved 2/2 and a tamper agent
  0/2. These are fixtures proving the pipeline, not agent capability.
* **Dashboard on live API data, desktop browser:** runs, run, trial, comparison, not-found, empty and error states
  render; hostile HTML did not execute and a fake secret was not shown. A **real 390x844 @2x and 1280x800 viewport**
  (Chrome DevTools Protocol device-metrics override; `--window-size` alone is not enough) was then checked on all
  7 routes: no horizontal overflow and nav clicks worked, but long unbroken provenance text was **clipped** in the
  suite-provenance cards. Reproduced, fixed in dashboard PR #31 (`.facts` wrapping, merged) and re-checked clean. Reusable check: `dashboard/tools/viewport_check.mjs` (hardened in #31, merged, with deadlines and owned-Chrome cleanup; re-run live at 390 and 1280 px, clean).
* **Real GitHub runner** (#24-#26): two action invocations reuse the base and start fresh candidates; the composite
  refuses synthetic rendering by default and succeeds with `allow-synthetic-summary: true`.
* Earlier Anvil full-run failure (92c7ff8, `launch_failed` exit 125) was a container-name conflict on a shared
  Docker engine; fixed by #22, not by retries.
* One clean-checkout install and Compose demo was observed by the platform author on 5955ad4 (sync 6 s, build 3 s,
  Compose healthy in 74 s, demo 56 s); not repeated here and not a performance guarantee.
* **Silent API/worker exit (investigated; no product crash reproduced; cause unknown):** once, hand-started API and worker
  processes vanished with no traceback and no shutdown message. Controlled tests on 2026-12-10: processes started with
  `Start-Process` or a bash `( cmd & )` under a logging wrapper survived many tool calls and a tool call that was
  moved to the background after its 2-minute limit. A deliberate hard `Stop-Process` produced a signature of the same
  shape (wrapper logs exit code 4294967295, no traceback, no `Shutting down`), and a restart on the same database kept
  all 4 runs. This is **consistent with** an external hard termination, but a matching signature does not prove the
  original exit was external and does not exclude a native or product crash. The original cause and any terminating
  process are **unknown**, and nothing logged them. Recommendation: run long-lived services under a supervisor
  (`docker compose`, a service manager); the worker already exits cleanly on SIGINT/SIGTERM.
* **Investigation incident (by the investigating worker):** during that investigation one broad command,
  `Get-Process proving-ground | Stop-Process`, was issued, which violates the exact-PID rule. It exited 255 and the
  investigator's own processes were still alive afterwards, so it most likely stopped nothing, but its effect is
  **uncertain**: it could in principle have matched other agents' `proving-ground` processes. The coordinator asked the other workers about impacts around 16:10 IST: the core worker (an uninterrupted
  812-pass test run) and the analysis worker (an uninterrupted 873-pass test run, no long-lived services) both
  confirmed no impact on their task-owned processes. That is a report from two workers, not broader proof of no
  impact, and the original API/worker exit cause remains unknown. All later cleanup used exact PIDs.

## Remaining requirements

Partial (see the audit for each): F4 (no real public subset or images; the only scorer adapter is pytest, proven on a synthetic repo), F5 (controls block bound suites only),
F6 (full-file replacements), F7 (Anvil mock mode only), F9 (cooperative scorer), F12 (real provider never called),
F13 (no trace-reasoning test, no per-artifact policy), F17 (MDE assumptions supplied by the caller), F18 (no scorer-rerun
flake detection), F19 (no human labels).

* **Implementable now:** F13 test, F5 policy input, F6 diffs, F9 separate runner, scorer adapters for non-pytest harnesses, MDE default
  set, token rotation notes.
* **Needs an owner decision or a human:** dataset terms review, the first capped real-provider spend, human labelling,
  a gate comment on a real pull request.
* **Unavailable external dependencies:** paid provider key and budget, the public dataset and images, human labellers,
  Anvil with a model.
* PR #28 (top-level `--help` lists platform subcommands) is merged (#28).

## Limitations that stay true

* Cooperative-agent threat model: scored code shares a container with the scoring command and can forge results.
* Submissions are full-file replacements (an agent sees at most 2000 text files / 8 MB of a repository); a real harness needs reviewed data, pinned images and a scorer that writes `PG_CASES` (pytest: `scorers/pg_pytest_score.py`).
* Static bearer tokens, a host-run worker, and `FOR UPDATE SKIP LOCKED` claims that can return empty while work is queued (invariants hold; throughput with few runs and many workers is lower than ideal).
* Budgets are a ledger with conservative accounting, not a billing guarantee; the real-provider path has only
  run against a stub.
* Everything measured so far is synthetic or simulation; the dashboard and action label it so.

## Historical notes (superseded; kept short)

* Dec 6: first slices were stacked PRs (#1-#4: Docker scorer with fresh containers, strict task manifests,
  per-test structured scoring with a harness-owned runner, an append-only SQLite evidence store).
  The structured-scoring slice documented that submitted code can read the runner's marker nonce and forge
  results; that limitation still stands.
* Dec 6: an owner-authorised Codex continuation added interrupted-run evidence (`summary`, persisted plan).
  That SQLite store is single-process; multi-worker execution is the PostgreSQL platform's job.
* Early status text said "no API, database, worker lease, statistics, dashboard or CI execution"; all of
  those exist now (see table). Roadmap phases in `ROADMAP.md` predate the platform and are historical.
