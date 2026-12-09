# Release audit: requirements F1-F25 against the code

Audited **2026-12-09**. This file does not change or remove any requirement in `docs/REQUIREMENTS.md`;
it records what exists, how it was checked, and what is missing. It is a plan, not a claim of completion.

## Audited commits and refs

| Tag | Ref | Commit | Contents |
|---|---|---|---|
| **[M]** | `origin/main` | `1e74d6b` | store, manifests, scorer controls, `analysis/` (pg-analysis/1), `importers/` (pg-importers/1) |
| **[P]** | PR #11 `ompatelz/pg-platform` | `88424ff` | PostgreSQL platform: API, leases, workers, budget proxy, sandboxes, `docs/PLATFORM.md`, `docs/ADAPTERS.md` |
| **[D]** | PR #10 `ompatelz/pg-integration` | `c94eca2` | dashboard, `action/`, dashboard dev server, live tests; contains [M] and [P] |

Platform billing/budget patches were still in progress when this was written. Re-audit F12, F18 and the
spending section after they land. Paths below are repository-relative; a tag says which ref holds the file.

## Status vocabulary

* **V** implemented and verified: code exists and a named test or command passed (command and result recorded below).
* **P** partial: some behaviour exists; the missing behaviour is stated.
* **A** absent.

Two different kinds of "done" are kept apart throughout:

* **Product capability**: the software can do it. Verifiable with synthetic data.
* **Measured outcome**: a number about a real agent, a public benchmark or human agreement (for example a
  resolve rate, a Cohen's kappa). **None exists, and none may be written into a README, résumé line or report
  until it is measured and its artifacts are retained.** Capability being V never implies a measured outcome.

## F1-F25

| ID | Requirement (short) | Implemented in | Verified by | Status | Missing behaviour |
|---|---|---|---|---|---|
| F1 | Suite immutable; update = new version | [P] `migrations/0001_platform.sql` (`suites_immutable`, `suite_tasks_immutable`, `runs_definition` triggers); `registry.import_suite` (conflict on changed tasks); [M] `importers/suite.py` `suite_hash` | [P] `tests/test_api.py::test_suite_import_is_validated_idempotent_and_immutable`; [M] `tests/test_importers.py` | **V** | None for synthetic/inline suites. |
| F2 | Complete task spec (repo, base commit, issue, image, setup, scorer, timeout, CPU/mem/proc, budget, tags) | [M] `contracts.Task` (files, writable paths, scorer, issue); [M] importers `pg-suite-task/1` carries repo, base commit, image, setup, limits, tags | [M] `tests/test_manifests.py`, `tests/test_importers*.py` | **P** | The executable task (`contracts.Task`) has no repo checkout, base commit, image, setup steps or tags: only whole-file Python snippets. Limits are per run (`registry.create_run`), not per task. Decision needed (below): extend the executable task or define the bridge from `pg-suite-task/1`. |
| F3 | Import provenance: source/version, date, terms review, selected ids, exclusion rationale | [M] `importers/` (`SourceInfo`, `TermsReview`, `SelectionSpec`, pins by SHA-256); [P] `registry.import_suite` stores `source` | [M] `tests/test_importers.py`; [P] `test_api.py` import test | **P** | API accepts only `source.kind` of `inline-manifests` or `synthetic` and free-form provenance; importer output (`pg-suite/1`) is not accepted or verified by the API, so reviewed provenance and `suite_hash` are not carried into runs. |
| F4 | Synthetic suite, small custom suite, pinned public-benchmark subset importer | [P] `synthetic_suite.py` (4 tasks); [M] `import_custom_suite`, `import_swebench` | [P] `tests/test_e2e.py`; [M] importer unit tests on synthetic fixtures | **P** | Synthetic: V. Custom suite: importer exists, **no authored suite** and custom `scoring.command` is never executed. Public subset: importer exists, **no run is possible** (no pinned image digests, no F2P/P2P binding, scorer is dataset input, not executable) and no real data was acquired or terms reviewed. |
| F5 | Gold passes, empty/bad fail, tampering and out-of-repo paths rejected before agent metrics are accepted | [M] `cli.py controls`, `contracts.Submission`, `scorer.py`; [P] mock adapter gold/empty | [M] `tests/test_controls.py` (14; Docker ones opt-in, run in CI job `container-controls`); [P] `test_worker.py::test_gold_mock_resolves_every_task_and_empty_resolves_none` | **P** | Controls are verified on the synthetic suite. Nothing prevents creating runs or comparisons on a suite that has not passed controls; no recorded "controls passed" evidence is attached to a suite version. Public-benchmark controls (Gate D) absent. |
| F6 | Adapter contract: task/workspace + limits in; patch, documented structured trace, process status out | [P] `docs/ADAPTERS.md`, `agent_runtime/run.py` | [P] `test_worker.py` | **P** | Output is whole-file replacements for declared paths, not a unified diff; trace is `{kind, summary}` only (no tool calls, file diffs or per-step usage schema as in the brief). Workspace is a JSON bundle on stdin, not a mounted repo. |
| F7 | Mock, naive, Anvil adapters share task/budget/artifact/scoring path | [P] `worker.py`, adapters `mock`/`naive`/`anvil` | [P] `test_worker.py`, `test_e2e.py` (mock, naive) | **P** | Anvil adapter is a command hook in a registered image; **no Anvil image or run exists**. |
| F8 | Non-root ephemeral sandboxes; CPU/mem/PID/disk/wall limits; network denied except proxy | [P] `sandbox.py` (read-only root, `--cap-drop=ALL`, no-new-privileges, memory/CPU/PID caps, 32 MB tmpfs, `--network=none` or one internal network) | [P] `test_agent_sandbox_is_isolated_and_holds_no_provider_secrets`, `test_agent_container_is_isolated_and_gone`; CI job `platform-runtime` | **V** (agent sandbox) | Disk is only a 32 MB tmpfs (no workspace quota). gVisor not used. Scorer container limits come from the older `DockerScorer`; re-check them against F8 for non-synthetic tasks. |
| F9 | Score patch in a fresh trusted container; reject test/scorer edits and paths outside the repo | [M] `scorer.py`, `_runner.py`, `contracts.Submission.apply` (writable-path allow-list, 100 KB cap) | [M] `test_controls.py::test_tampering_does_not_launch_docker`, `test_unsafe_paths_rejected` | **P** | Holds for cooperative/buggy submissions only: submitted code shares a process with the unittest runner and can forge results (`docs/PROJECT_STATUS.md`). No hostile-code guarantee. Unified-diff hygiene absent because diffs are not used. |
| F10 | Statuses completed, agent_timeout, agent_budget_exceeded, agent_error, scorer_error, infra_error, cancelled, retryable attempt state | [P] schema `CHECK` constraints; `leases.py`; `views.ui_status` | [P] `test_queue.py`, `test_worker.py::test_crash_and_timeout_are_agent_outcomes_not_infra` | **V** | Exit 137 not caused by our timeout is classed `agent_error` (decision documented in `PLATFORM.md`). |
| F11 | Lease renewal, safe retry, no duplicate authoritative result | [P] `leases.py` (fence token, heartbeat, reaper), `results` primary key | [P] `test_queue.py` (claim once, fenced, no revive, concurrent claims), `test_recovery.py::test_killed_worker_mid_trial_is_recovered_with_one_authoritative_result` | **V** | Worker is host-run, not containerized (`PLATFORM.md`). |
| F12 | Budget proxy: no master keys to agents; short-lived limited credentials; token/cost caps; usage log; cassette replay | [P] `proxy.py`, `budget.py` | [P] `test_proxy.py` (14 incl. caps under concurrency, credential races, overspend recorded, global cap), `test_e2e.py::test_runaway_agent_is_stopped_by_proxy_budget_not_by_the_worker` | **P** | Real provider path has only been run against a stub, never a real API. Per-provider rate limiting/retries not implemented. Billing/budget patch still in flight. Overspend beyond a reservation is recorded, not prevented (see Spending). |
| F13 | Store patch, redacted structured trajectory, logs, score, environment identity; never secrets or hidden reasoning | [P] `artifacts` table (bytea, 1 MB), `sandbox.redact`, `worker.py` provenance; [D] dashboard masks secret formats again | [P] `test_worker.py::test_artifacts_provenance_and_no_scorer_in_agent_bundle`, `test_api.py::test_artifact_kind_is_validated_and_infra_detail_is_redacted`; [D] `tests/live/xss_probe.py` run (inert test strings) | **P** | Redaction is a regex plus known secrets, not a proof. Trace holds summaries only. Artifact access is "any valid bearer token"; **no retention or deletion** exists. No test asserts that a trace cannot contain model reasoning text. |
| F14 | Resolved = all F2P pass and all P2P still pass; pinned scorer command and version | [M] `_runner.py` (exit 0 and every case passed), `scorer.RUNNER_HASH`; image recorded in provenance | [M] `test_controls.py` (per-test outcomes) | **P** | F2P/P2P are not modeled; "resolved" means every collected test passed. The importer keeps F2P/P2P as unverified dataset input. |
| F15 | Paired comparison: same task/seed pairs, 2x2 table, changed tasks, per-task links | [M] `analysis/compare.py`; [P] `comparisons.py`, `POST/GET /v1/comparisons`; [D] dashboard compare view | [M] `test_analysis_pairing.py`, `test_analysis_compare.py`; [P] `test_api.py::test_action_flow_comparison_and_gate`, `test_comparison_refuses_mismatched_suites_and_budgets`; [D] live check | **V** | None. |
| F16 | Single-run intervals; declared paired method | [M] `analysis/stats.py` (Wilson, exact McNemar, Newcombe 11, task-cluster t interval); `docs/STATS.md` | [M] `test_analysis_stats.py`; `python -m proving_ground.analysis.validation [--full]` | **V** | Differs from the proposed default (bootstrap is descriptive only); the decision and its simulation evidence are in `STATS.md`. The primary interval is flagged `design_support.supported=false` below 40 tasks. |
| F17 | MDE shown with assumptions | [M] `analysis/power.py`, `mde_for_comparison`; [P] returned in comparison; [D] shown or "unavailable" | [M] `test_analysis_power.py`; [D] `dashboard/tests/real-shapes.test.mjs` | **P** | For repeated-seed designs the API reports `unavailable` unless `task_concentration` and `effect_sd` are supplied, so a default comparison shows **no** MDE. Decision needed on who supplies assumptions (pilot data, policy, request). |
| F18 | Cost per trial/resolved, latency, tokens, infra and agent failures, retries, flakiness | [P] `registry.run_view` summary; [M] `analysis/flakes.consistency_summary`; [D] run page seed consistency | [P] `test_api.py`; [D] live | **P** | No latency aggregate (only per-trial `wall_s`). Flakiness endpoint not wired (`PLATFORM.md`); scorer-rerun flake detection (brief E) not implemented; dashboard consistency is seed-based only. |
| F19 | Human-reviewed labels and heuristic tags; classifier reports version and calibration vs human labels | [M] `analysis/failures.py` (`tag_trajectory`, `cohens_kappa`, `calibrate`, `FailureJudge`); [P] `views.failure_tags` (status-derived tags, `calibrated=false`) | [M] `test_analysis_failures.py` | **P** | No storage or API for human labels; no judge implemented; platform tags come only from trial status. **Measured outcome absent:** no human-labeled set exists, so no agreement figure may be claimed. |
| F20 | Versioned gate; pass/fail/inconclusive with thresholds, uncertainty, sample size, cost, exclusions, reason; no universal default | [M] `analysis/gate.py`; [P] `POST /v1/policies`, `POST /v1/gates/check` | [M] `test_analysis_gate.py` (14); [P] `test_api.py::test_action_flow_comparison_and_gate`; live run: 4-task comparison returned `inconclusive` with `design_unsupported` | **V** | None. |
| F21 | Aggregates regenerable from task-level results and pinned analysis version | [P] `views.results_export` (`GET /v1/runs/{id}/results`), `comparisons.result_rows`, stored comparison params and `analysis_version` | none dedicated | **P** | No test or command that exports task-level rows, re-runs `compare`, and checks it equals the stored comparison. |
| F22 | CLI/API: create/list suites and agents, start/inspect runs, fetch trials/artifacts, create comparisons, evaluate gates | [P] `api.py` (import/get suite, register/get agent, create/list/get runs, trials, artifacts, comparisons, gates); [P] `platform_cli.py`; [M] `cli.py` | [P] `test_api.py` | **P** | No list-suites or list-agents endpoint. CLI has no run/comparison/gate/artifact commands (only `migrate`, `serve`, `proxy`, `worker`, `demo`, and SQLite `controls`). |
| F23 | Review surface | [D] `dashboard/` (runs, run, trial, comparison, consistency, cost-quality plot) | [D] `dashboard/tests/*.test.mjs` (10), `tests/test_dashboard_server.py` (67), browser checks desktop and 390 px | **V** (after #10 merges) | Not in `main` yet. Cross-run hard-task view, search and export absent. |
| F24 | Reusable action: base vs candidate on a fixed suite, paired evidence and gate; cache only immutable base results | [D] `action/action.yml`, `action/pg_action.py` (cache identity, invocation-scoped candidate IDs, event boundary, rendering, opt-in comment) | [D] `tests/test_action.py` (offline), `tests/live/test_live.py` against the real API: base reused, fresh candidate | **P** | Never executed inside a real GitHub workflow; comment posting never exercised against GitHub; `action.yml` not linted. Cache correctness depends on the backend's `reuse_completed` rules (tested in [P]). Run creation with real image digests and real agent revisions untested. |
| F25 | Run progress reconciles with persisted trials | [P] `GET /v1/runs/{id}/events` (SSE), `run_view.progress`; [D] bounded polling of run and trials | [P] `test_api.py::test_lists_trials_events_and_auth` | **V** (API stream); UI polls | Dashboard does not consume SSE (see decision D2). |

## Non-functional requirements (section 4)

| Item | Status | Evidence / gap |
|---|---|---|
| Reproducibility | **P** | Provenance stores runner hash, scorer image, pricing table name, code commit when set (`worker.py`). Gaps: image digests are whatever the registrant supplies (not enforced as digests); pricing-table *date* is a name string; seed and budgets recorded. |
| Durability | **V** | Lease tests above; artifacts are rows (upload completeness is transactional). |
| Least privilege | **P** | API/proxy/worker use separate processes and the proxy alone holds provider keys; but API, worker and proxy share one database credential, tokens are static (`PG_API_TOKEN`, `PG_READ_TOKEN`), no object-store split. |
| Privacy | **P** | Redaction yes; retention/deletion/access policy absent (see F13). |
| Resource bounds | **V** | Concurrency 1-64, trial and run budgets, sandbox caps (tests in F8, F12). |
| Auditability | **P** | Immutable rows and hashes; no stored "controls passed" or gate-input snapshot per verdict beyond `gate_checks`. |
| Usability (no paid credentials) | **V** | Cassette provider default; `proving-ground demo`; live run in this audit. |
| Portability (synthetic vs real kept apart) | **V** | Runs and results carry `synthetic`; dashboard and action refuse to present synthetic data as real. |

## Acceptance gates (section 6)

| Gate | State | Basis |
|---|---|---|
| A trustworthy scorer | **Met for the synthetic suite only** | `tests/test_controls.py` real-Docker cases, CI `container-controls` (green at `c94eca2`). Not met for any public benchmark. |
| B safe, recoverable worker | **Met for synthetic harness** | `test_recovery.py`, `test_e2e.py`, CI `platform-runtime`. Secret and network denial are tested for the agent sandbox. Hostile-scoring resistance is explicitly not claimed. |
| C validated statistics | **Met as simulation evidence** | `docs/STATS.md`, `analysis/validation.py`, `test_analysis_*`. Labelled simulation; says nothing about any agent. Re-run `--full` after any analysis change. |
| D real agent and benchmark slice | **Not started (measured outcome)** | Needs a real agent, a public subset with reviewed terms, pinned images and passing gold/negative controls. |
| E CI and portfolio release | **Partial** | Action and report links exist (V on synthetic via the live API); no real PR has received a comment and gate; no fresh-clone timing; résumé claims must wait for Gate D artifacts. |

## Threat model

* **Cooperative or buggy agent and scorer inputs (supported).** Agents run non-root, read-only, no
  capabilities, memory/CPU/PID capped, with no network except the budget proxy; they hold only a short-lived
  trial token. Their patch is applied only to declared writable paths and scored in a fresh container.
  Infrastructure failures never count as agent failures.
* **Hostile submission (not supported).** The scored code runs in the same process as the unittest runner and
  can read the per-run marker, so it can forge a pass. Closing this needs the scorer to run in a separate
  process or user that the submission cannot read (design decision D4). Until then, public wording must say
  "scores are reliable for cooperative agents".
* **Hostile network clients.** Static bearer tokens: read token cannot write (tested live); no per-user
  identity, rate limiting or token rotation. The dashboard never holds a token (dev server proxies six read
  routes, exact Host only, no redirects); artifact bytes are served as attachments, never rendered.
* **Pull requests.** The action never runs repository code, refuses privileged events and fork PRs, forwards no
  token on redirects, and posts only when explicitly enabled.

## Spending guarantees (tied to provider configuration)

* **`PG_PROVIDER=cassette` (default):** no provider credential exists in any process, so spend is zero by
  construction. A cassette miss returns an error and does not spend (`test_bad_requests_and_cassette_miss_do_not_spend`).
* **`openai_compatible`:** the proxy refuses to start without `PG_REAL_SPEND_CAP_MICRO_USD > 0`. Each call
  reserves its worst case against trial, run and global caps in one transaction, so the caps bound
  *reserved* spend under concurrency (`test_trial_cap_is_a_hard_bound_under_concurrency`,
  `test_global_cap_applies_across_runs`). The provider's reported usage is recorded even if it exceeds the
  reservation (`test_actual_overspend_is_recorded_not_clamped`), so the guarantee is "bounded by caps plus any
  provider overshoot", and cost figures depend on the pricing table in use. **Only tested against a stub**; no
  real provider was called. Treat any real-spend run as unverified until one capped, supervised run is recorded.
* The guarantees apply only to model calls routed through the proxy.

## Design decisions needed (owner: project owner; none changes a requirement)

| # | Decision | Recommendation |
|---|---|---|
| D1 | PostgreSQL `bytea` instead of S3 for artifacts | Acceptable for v1 if bounded (1 MB now) and **retention/deletion with an authorization rule is implemented** (e.g. per-run delete by write token, documented retention days). Without that, F13 stays P. |
| D2 | Polling UI instead of SSE | Acceptable: the SSE endpoint exists and is tested; keep polling bounded; add SSE only if latency matters. |
| D3 | MDE assumptions source (F17) | Require a stated assumption set per policy (pilot-derived `task_concentration`, `effect_sd`), shown with the MDE; never default silently. |
| D4 | Hostile-scoring boundary (F9) | Either document "cooperative agents only" for the portfolio release, or run the unittest runner as a separate unprivileged process the submission cannot read. |
| D5 | Executable task model (F2, F14) | Extend `Task` with repo/base commit/image/setup/F2P/P2P, or keep synthetic Python-snippet tasks and scope the public claim to the harness. |
| D6 | Patch format (F6) | Keep whole-file replacements for v1 and say so, or add unified-diff application with the hygiene checks. |
| D7 | Token model (least privilege) | Static read/write tokens are acceptable for a single-org release; add rotation notes and a separate DB role per component. |

## Completion plan (ordered; behaviour, not praise)

1. **Platform owner:** add list-suites and list-agents endpoints and CLI commands to create runs, comparisons and
   gates and to fetch artifacts (F22); artifact retention/delete (D1, F13); latency aggregate and a flakiness
   endpoint backed by `consistency_summary` (F18); accept `pg-suite/1` importer output and persist its verified
   hashes (F3); enforce or record "controls passed" per suite version (F5); an export-and-recompute test (F21);
   regression test that traces never include reasoning text (F13); finish billing patch, then re-run F12.
2. **Analysis owner:** supply MDE assumption flow (D3); label-set storage format and `calibrate` driver for
   human labels (F19).
3. **UI/action (this audit's author):** after #10 merges, run the action inside a real workflow on a throwaway
   branch (F24), exercise comment posting against the GitHub API, add SSE consumption only if D2 changes.
4. **Measured outcomes (not capabilities; each needs retained artifacts):** (a) pin a public subset with reviewed
   terms and pass gold/empty controls on its images (Gate D); (b) one real agent run under a capped budget;
   (c) a human-labeled set of failed trajectories and the resulting kappa; (d) a real PR with a posted gate
   comment (Gate E). Until each exists, README and résumé text must say "harness validated on a synthetic suite"
   and nothing more.

## Clean start, demo and evidence

Requires Docker, `uv`, Python 3.12, Node 22 (tests). Commands below are the documented ones; the ones marked
(run) were executed during this audit.

```
uv sync --locked --python 3.12
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -q          # (run, [D]+[P] merged: 575 passed, 56 skipped)
node --test "dashboard/tests/*.test.mjs"                                                            # (run: 10 passed)
docker pull python:3.12-slim postgres:17-alpine && docker build -t proving-ground:dev .
PG_PLATFORM_TESTS=1 uv run pytest -q                                                                # [P]; CI job platform-runtime green at c94eca2
```
Demo on this machine (not the compose file): PostgreSQL via `docker run postgres:17-alpine`, then
`proving-ground migrate`, `serve --port 8110`, `worker --slots 4`, `python tests/live/seed_live.py <api> <tag>`,
`python dashboard/tools/serve.py --api <api> --port 8770`, and
`PG_LIVE_API=<api> PG_API_TOKEN=... PG_READ_TOKEN=... uv run pytest tests/live` (run: 3 passed). The compose path
in `PLATFORM.md` (`docker compose up`, `proving-ground demo`) was **not** run by this audit.

Evidence locations: CI runs for #10 head `c94eca2` (quality ubuntu/windows, node, container-controls,
platform-runtime all green); `dashboard/tests/captured/` (real API responses, synthetic harness data);
`artifacts/platform-demo.json` and `artifacts/controls.json` (default outputs of `demo` and `controls`, git-ignored);
`docs/STATS.md` simulation tables; browser screenshots of the real dashboard are kept locally by the auditing
worker (`pgint-run/screens`, not committed). All data above is synthetic harness output: no real agent,
benchmark or provider call is represented.
