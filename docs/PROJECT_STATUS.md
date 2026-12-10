# Project status

**Current state as of 2026-12-09, `main` 92c7ff8.** The platform machinery is implemented and verified
on synthetic harness data. The project is **not complete**: imported-task execution (PR #18) is
unmerged, real-agent and public-benchmark measurements do not exist, and the final gates have not
passed. The requirement-by-requirement truth is [RELEASE_AUDIT.md](RELEASE_AUDIT.md); this file is the
short narrative. Historical notes are at the end and are superseded by everything above them.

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
| #12 | First release audit (superseded by this update) | `docs/RELEASE_AUDIT.md` | none |

## Verification on `main` 92c7ff8 (this machine, Windows, Docker Desktop)

* `uv run pytest -q` (default: no PostgreSQL or `PG_DOCKER_TESTS` opt-ins; **but the Anvil smoke runs automatically whenever a local `pg-anvil-adapter:local` image exists**, so the result depends on this machine's Docker state): **700 passed, 107 skipped, 1 failed.** The
  failure was `test_anvil_adapter.py::test_real_anvil_in_real_sandbox_gives_valid_unresolved_result`, a
  Docker `launch_failed` (exit 125) during the full run; the same test passed when re-run alone. It needs the
  locally built Anvil image and is not part of CI. This is **not a clean pass**: root cause reproduced: fixed container names `pg-anvil-smoke-N` collide (`docker run` exit 125, name conflict) when another session shares the Docker engine; the test-only fix is PR #22 (unique names, unmerged).
* The skipped tests are the PostgreSQL (`PG_PLATFORM_TESTS`) and Docker (`PG_DOCKER_TESTS`) suites. They are
  **not re-run by this docs update**; their last recorded results are the CI jobs `container-controls` and
  `platform-runtime` on the merged PRs (green at each merge head). Run them with the commands in the README.
* The Compose file parses (`docker compose --env-file .env.example config`); the stack was not started here to
  avoid duplicating shared services. The documented demo was last run against a hand-started stack
  (own PostgreSQL, API, worker) rather than Compose.

## Pending and not done

* **PR #18 (`ompatelz/pg-bound-exec`, open, under scorer review):** execute image-bound imported tasks with
  isolated export, hidden-test scoring, enforced F2P/P2P case sets and verified controls. Reviewer-requested
  scorer fixes (unbounded log output, disk use, exit-code handling, image identity) are **not merged**. Until
  it merges, `POST /v1/runs` on a bound suite returns 501 and no public-benchmark task can run.
* **Queue-benchmark worker (pending, independent of #18):** a queue-only synthetic 1000-trial load tool that
  drives the registry, lease and complete paths, plus a clean Compose smoke. It does not execute bound or
  public-benchmark tasks; the real bound benchmark (Gate D) stays absent.
* PR #19 (reproducible export of stored comparison inputs, F21) is another contributor's open work and is
  not audited here.
* **Measured outcomes (none exist):** a real agent run under a capped budget; a pinned public subset passing
  gold/empty controls; human-labelled failures and their agreement; a real pull-request gate comment.
* Gaps in the platform itself: hostile-code resistance of the scorer, static tokens, no real provider call,
  worker not containerized, MDE assumptions must be supplied by the caller.

## Limitations that stay true

* Cooperative-agent threat model: scored code can forge results (shares a process with the runner).
* Budgets are a ledger with conservative accounting, not a billing guarantee; the real-provider path has only
  run against a stub.
* Everything measured so far is synthetic or simulation; the dashboard and action label it so.
* `docs/PLATFORM.md` still lists artifact retention under "Known gaps" although #14 merged; it is owned by the
  platform author and is flagged in the audit rather than edited here.

## Historical notes (superseded; kept short)

* Dec 6: first slices were stacked PRs (#1-#4: Docker scorer with fresh containers, strict task manifests,
  per-test structured scoring with a harness-owned runner, an append-only SQLite evidence store).
  The structured-scoring slice documented that submitted code can read the runner's marker nonce and forge
  results; that limitation still stands.
* Dec 6: an owner-authorised Codex continuation added interrupted-run evidence (`summary`, persisted plan).
  That SQLite store is single-process; multi-worker execution is the PostgreSQL platform's job.
* Early status text said "no API, database, worker lease, statistics, dashboard or CI execution"; all of
  those exist now (see table). Roadmap phases in `ROADMAP.md` predate the platform and are historical.
