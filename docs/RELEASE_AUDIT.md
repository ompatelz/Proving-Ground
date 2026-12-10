# Release audit: requirements F1-F25 against the code

Re-audited **2026-12-09** against `origin/main` **24b34ca** (first audit: 1e74d6b, PR #12). This file does not
change or remove any requirement in `docs/REQUIREMENTS.md`. It records what exists, how it was checked and
what is missing. **It is not a completion claim: the project is not complete until the final gates pass.**

## Audited refs

| Tag | Ref | Commit | Notes |
|---|---|---|---|
| **[M]** | `origin/main` | `24b34ca` | includes #8 analysis, #9 importers, #10 dashboard/action, #11 platform, #13 client CLI, #14 artifacts, #15 binding/controls/flakiness, #16 Anvil adapter, #17 annotations |
| pending | PR #18 `ompatelz/pg-bound-exec` | `0785a59` | executes image-bound imported tasks; **under scorer review; reviewer-requested fixes (unbounded log output, disk use, exit-code handling, image identity) not merged. Not audited here: nothing in it is counted below.** |
| pending | queue-benchmark worker | none | queue-only synthetic 1000-trial load tool (registry/lease/complete) plus clean Compose smoke; independent of #18; not a bound benchmark |
| [M] | PR #19 (merged 24b34ca) | `c0e35a7` | recompute-from-export path (F21); also #22 Anvil smoke unique names (420ee8b) |

After #18 merges and its scorer fixes land, rows F2, F4, F5, F8 (scorer limits), F9, F14 and the gates must be
re-audited; the list of pending edits is at the end of this file.

## Status vocabulary

* **V** implemented and verified: code exists and a named test or command passed.
* **P** partial: some behaviour exists; the missing behaviour is stated.
* **A** absent. (None of F1-F25 is wholly absent now.)

Two kinds of "done" are never mixed:

* **Product capability**: the software can do it; checkable with synthetic data.
* **Measured outcome**: a number about a real agent, a public benchmark or human agreement (a resolve rate, a
  kappa). **None exists, and none may be written into a README, résumé line or report until it is measured
  and its artifacts are retained.** A V below never implies a measured outcome.

## What changed since the first audit (1e74d6b -> 24b34ca)

Platform, dashboard, action (#11, #10); client CLI (#13); artifact lifecycle (#14); suite binding, controls
attestation, flakiness endpoint (#15); Anvil mock adapter (#16); failure annotations (#17). Net effect on
rows: F22 and F23 up to V; F13 retention gap closed; F3, F5, F7, F18, F19 improved but F5, F7, F18, F19 remain
partial. No gate moved to "met" beyond the synthetic scope.

## F1-F25

| ID | Requirement (short) | Implemented in (main) | Verified by | Status | Missing behaviour |
|---|---|---|---|---|---|
| F1 | Suite immutable; update = new version | `migrations/0001_platform.sql` (immutability triggers); `registry.import_suite`; `importers/suite.py` `suite_hash` | `tests/test_api.py::test_suite_import_is_validated_idempotent_and_immutable`, `test_importers.py` | **V** | None for synthetic/inline suites. |
| F2 | Complete task spec (repo, base commit, issue, image, setup, scorer, timeout, limits, budget, tags) | executable `contracts.Task`; importer `pg-suite-task/1`; `binding.py` stores per-task plans (repo, base/setup commit, image digest, setup, tags, limits, F2P/P2P) | `test_manifests.py`, `test_importers*.py`, `test_binding.py::test_bind_stores_plans_and_hides_gold_and_tests` | **P** | Plans are stored and verified but **not executable**: `POST /v1/runs` on a bound suite returns 501 (`test_runs_on_bound_suites_are_501_not_faked`). Executing them is PR #18 (pending, unaudited). The executable `Task` is still whole-file Python snippets. |
| F3 | Import provenance: source/version, date, terms review, selected ids, exclusions | `importers/` (`SourceInfo`, `TermsReview`, `SelectionSpec`, SHA-256 pins); `binding.bind_suite` verifies `pg-suite/1` against the caller's `expected_suite_hash` and stores import provenance | `test_importers.py`; `test_binding.py` (bind; rejects unpinned/unknown/untrusted) | **V** (capability) | No real dataset was acquired and no real terms review exists (a human decision, see `IMPORTERS.md`). Hashes prove consistency, not authorship; the write token is the trust anchor. |
| F4 | Synthetic suite, small custom suite, pinned public-subset importer | `synthetic_suite.py`; `import_custom_suite`, `import_swebench` | `test_e2e.py`; importer tests on synthetic fixtures | **P** | Synthetic: V. Custom suite importer exists, no authored suite, custom commands never executed. Public subset: importer and binding exist; **no run is possible until #18** and no real data, image digests or terms review exist. |
| F5 | Gold passes, empty/bad fail, tampering rejected before agent metrics are accepted | `cli.py controls`, `scorer.py`; `POST /v1/suites/controls` attests from two finished runs | `test_controls.py` (Docker ones run in CI `container-controls`); `test_binding.py::test_controls_gate_suite_versions`; `test_worker.py` gold/empty | **P** | Attestation is appended and reported as `controls_attested`, but `controls_verified` is always false (nothing proves the "gold" run used the real gold patch) and **nothing blocks runs or comparisons on an unattested suite**. Public-benchmark controls (Gate D) absent. |
| F6 | Adapter contract: task/workspace + limits in; patch, documented structured trace, process status out | `docs/ADAPTERS.md`, `agent_runtime/run.py` | `test_worker.py` | **P** | Whole-file replacements, not a unified diff; trace is `{kind, summary}` only (no tool-call/diff/usage schema); workspace is a JSON bundle on stdin. |
| F7 | Mock, naive and Anvil adapters share the task/budget/artifact/scoring path | `worker.py`; adapters `mock`/`naive`/`anvil`; `adapters/anvil/` wrapper + image builder | `test_worker.py`, `test_e2e.py`; `test_anvil_adapter.py` (unit + real-container smoke, local image) | **P** | Anvil ran only as the **local, mock-mode** CLI (no model, cannot edit, always an empty unresolved patch). It exercised the sandbox and scoring path but makes no model call through the proxy, so budget integration with a real Anvil is unproven. The image is local-only (Anvil has no license file) and the smoke is skipped in CI. |
| F8 | Non-root ephemeral sandboxes; CPU/mem/PID/disk/wall limits; network denied except proxy | `sandbox.py` | `test_agent_sandbox_is_isolated_and_holds_no_provider_secrets`, `test_agent_container_is_isolated_and_gone`; CI `platform-runtime` | **V** (agent sandbox) | Disk is a 32 MB tmpfs, no workspace quota. gVisor unused. Scorer container limits (older `DockerScorer`) must be re-checked for non-synthetic tasks (#18 scorer fixes pending). |
| F9 | Score in a fresh trusted container; reject test/scorer edits and out-of-repo paths | `scorer.py`, `_runner.py`, `contracts.Submission.apply` | `test_controls.py::test_tampering_does_not_launch_docker`, `test_unsafe_paths_rejected` | **P** | Cooperative/buggy submissions only: scored code shares a process with the runner and can forge results. Needs a separate unprivileged runner process (decision D4). |
| F10 | Status taxonomy with retryable attempts | schema `CHECK`s; `leases.py`; `views.ui_status` | `test_queue.py`, `test_worker.py::test_crash_and_timeout_are_agent_outcomes_not_infra` | **V** | Exit 137 not caused by our timeout is `agent_error` (documented decision). |
| F11 | Lease renewal, safe retry, no duplicate authoritative result | `leases.py` (fence token, heartbeat, reaper) | `test_queue.py`, `test_recovery.py::test_killed_worker_mid_trial_is_recovered_with_one_authoritative_result` | **V** | Worker is host-run, not containerized. |
| F12 | Budget proxy: no master keys to agents; short-lived credentials; caps; usage log; cassette replay | `proxy.py`, `budget.py` | `test_proxy.py` (caps under concurrency, credential races, overspend recorded, unknown-billing charged at the reserved maximum, global cap); `test_e2e.py` runaway agent | **P** | The real-provider path has only run against a stub. The ledger is conservative accounting, not a billing guarantee (see Spending). No provider-side attestation, no per-provider rate limiting. |
| F13 | Store patch, redacted structured trajectory, logs, score, environment identity; never secrets or hidden reasoning | `artifacts` rows + `artifact_lifecycle.py` (quotas, retention prune, tombstones, 410 on pruned), `sandbox.redact`, `worker.py` provenance | `test_artifact_lifecycle.py` (15), `test_artifact_api.py` (5), `test_worker.py::test_artifacts_provenance_and_no_scorer_in_agent_bundle` | **P** | Retention/deletion now exists (decision D1 met). Still: redaction is regex plus known secrets, not a proof; no test asserts a trace cannot carry model reasoning text; artifact reads accept any valid bearer token (no per-artifact access policy). |
| F14 | Resolved = all F2P pass and all P2P still pass; pinned scorer | `_runner.py` (exit 0 and every case passed); `binding.evaluate_cases` (strict case-set rule) | `test_controls.py`; `test_binding.py::test_evaluate_cases_enforces_case_sets` | **P** | The enforced F2P/P2P rule exists but **no worker calls it yet**; executable tasks still use "every collected test passed". Wiring is PR #18 (pending). |
| F15 | Paired comparison, 2x2 table, changed tasks, per-task links | `analysis/compare.py`; `comparisons.py`; dashboard compare view | `test_analysis_pairing.py`, `test_analysis_compare.py`, `test_api.py::test_action_flow_comparison_and_gate`, `test_comparison_refuses_mismatched_suites_and_budgets` | **V** | None. |
| F16 | Single-run intervals; declared paired method | `analysis/stats.py`; `docs/STATS.md` | `test_analysis_stats.py`; `python -m proving_ground.analysis.validation [--full]` | **V** | Primary interval is flagged `design_support.supported=false` below 40 tasks. Simulation evidence only. |
| F17 | MDE with assumptions | `analysis/power.py`; `comparisons.create_comparison` accepts `mde_assumptions` | `test_analysis_power.py`; `dashboard/tests/real-shapes.test.mjs` | **P** | Repeated-seed designs report MDE `unavailable` unless the caller supplies `task_concentration`/`effect_sd`; there is no pilot-derived default (decision D3). |
| F18 | Cost, latency, tokens, failures, retries, flakiness | `registry.run_view` summary; `GET /v1/runs/{id}/flakiness` (`consistency_summary`, p50/p95 latency); trial `analysis_tags` | `test_api.py` flakiness case (200, 404, 422); dashboard seed-consistency | **P** | Flakiness is seed-consistency only: no scorer-rerun flake detection; tags are status-derived (traces have no tool events). Cost figures depend on the declared pricing table (synthetic: mock). |
| F19 | Human labels and heuristic tags; classifier reports version and calibration vs human labels | `annotations.py` (append-only labelsets, annotations, calibrations), `annotations_api.py`; `analysis/failures.py`; `views.failure_tags` | `test_annotations.py` (11, real PostgreSQL, fabricated fixture labels) | **P** | Mechanics are implemented and tested. **No human labels exist, so no agreement figure may be claimed** (`agreement_claim_allowed` needs a non-synthetic human reference, non-synthetic trials, at least 50 labels). No judge, no automatic heuristic labelling of platform trials; labeler identity is owner-attested (`provenance_verified: false`). |
| F20 | Versioned gate; pass/fail/inconclusive with thresholds and reasons | `analysis/gate.py`; `POST /v1/policies`, `/v1/gates/check` | `test_analysis_gate.py` (14); `test_api.py::test_action_flow_comparison_and_gate` | **V** | None. |
| F21 | Aggregates regenerable from task-level results and pinned analysis version | `views.results_export` (`GET /v1/runs/{id}/results`); stored comparison params and `analysis_version` | `tests/test_api.py` (export + recompute), `docs/PLATFORM.md` recompute section | **V** | Verified by the merged #19 tests on main 24b34ca; I did not independently re-derive them beyond the full-suite pass. |
| F22 | CLI/API: create/list suites and agents, start/inspect runs, fetch trials/artifacts, comparisons, gates | `api.py` (all routes incl. list suites/agents/policies); `client_cli.py` (`proving-ground-client`) | `test_api.py`; `test_client_cli.py` (29); `tests/live/test_client_cli_live.py` against a real stack | **V** | The CLI does not download artifact bytes, stream events or call annotation/artifact-prune endpoints (API only). |
| F23 | Review surface | `dashboard/` (runs, run, trial, comparison, consistency, cost-quality plot) | `dashboard/tests/*.test.mjs` (10), `test_dashboard_server.py` (67), earlier browser checks (desktop/390 px) | **V** | Cross-run hard-task view, search, export absent. Browser checks were not re-run for this audit. |
| F24 | Reusable action: base vs candidate, paired evidence and gate; cache only immutable base results | `action/` | `test_action.py` (offline); `tests/live/test_live.py` against a real API (base reused, fresh candidate) | **P** | Never executed in a real GitHub workflow; comment posting never exercised against GitHub; `action.yml` not linted. |
| F25 | Run progress reconciles with persisted trials | `GET /v1/runs/{id}/events` (SSE), `run_view.progress`; dashboard polling | `test_api.py::test_lists_trials_events_and_auth` | **V** (API stream) | Dashboard polls rather than consuming SSE (decision D2). |

Counts: **V** F1, F3 (capability), F8 (agent sandbox), F10, F11, F15, F16, F20, F22, F23, F25; **P** F2, F4, F5, F6, F7, F9,
F12, F13, F14, F17, F18, F19, F21, F24; **A** none. Several V rows are scoped as stated.

## Non-functional requirements

| Item | Status | Evidence / gap |
|---|---|---|
| Reproducibility | **P** | Provenance stores runner hash, scorer image, pricing table *name*, code commit when set. Images are whatever the registrant supplies unless bound by digest (`binding.py` enforces digests for bound suites only). |
| Durability | **V** | Lease and recovery tests; artifact writes transactional. |
| Least privilege | **P** | API, proxy and worker are separate processes and only the proxy holds provider keys; but they share one database credential, tokens are static, and there is no object-store split. |
| Privacy | **P** | Redaction plus retention/quotas; no access policy per artifact. |
| Resource bounds | **V** | Concurrency 1-64, trial/run budgets, sandbox caps, artifact quotas (`test_artifact_lifecycle.py`). |
| Auditability | **P** | Immutable rows, append-only controls/annotations/prunes/calibrations; `controls_verified` is false by design. |
| Usability (no paid credentials) | **V** | Cassette default; `proving-ground demo`; no provider key needed. |
| Portability (synthetic vs real apart) | **V** | `synthetic` carried through results; annotation calibration also checks synthetic evidence. |

## Acceptance gates

| Gate | State | Basis |
|---|---|---|
| A trustworthy scorer | **Met for the synthetic suite only** | Real-Docker controls in CI `container-controls`. Not met for any public benchmark; scorer hardening in #18 pending. |
| B safe, recoverable worker | **Met for the synthetic harness** | `test_recovery.py`, `test_e2e.py`, CI `platform-runtime`. Hostile-scoring resistance not claimed. |
| C validated statistics | **Met as simulation evidence** | `docs/STATS.md`, `analysis/validation.py`. Says nothing about any agent. |
| D real agent and benchmark slice | **Not started (measured outcome)** | Needs #18, a queue-benchmark worker, a real agent, a reviewed public subset with pinned images and passing controls. |
| E CI and portfolio release | **Partial** | Action works against a real API on synthetic data; no real PR has received a comment and gate; no fresh-clone timing. Résumé claims wait for Gate D artifacts. |

## Threat model

* **Supported: cooperative or buggy agents and inputs.** Agents run non-root, read-only, no capabilities, capped,
  no network except the budget proxy, holding only a short-lived trial token. Patches apply only to declared
  writable paths and are scored in a fresh container. Infrastructure failures never count against an agent.
* **Not supported: hostile submissions.** Scored code shares a process with the unittest runner and can forge a
  pass (D4). Wording until fixed: "scores are reliable for cooperative agents".
* **Bound image/scorer assumptions.** Images and scorers are trusted inputs. Bound suites require
  digest-pinned images and a digest-pinned scorer, but a digest proves identity, not safety. Gold patches and
  hidden tests live in tables no read model selects; `bound_by` is the write token.
* **Hostile network clients.** Static bearer tokens, read token cannot write (tested live), no rotation, per-user
  identity or rate limiting. The dashboard never holds a token (dev proxy, six read routes, exact Host, no
  redirects). Artifact bytes are attachments, never rendered.
* **Pull requests.** The action never runs repository code, refuses privileged events and fork PRs, forwards no
  token on redirects, and comments only when enabled.

## Spending guarantees (by provider configuration)

* **`PG_PROVIDER=cassette` (default):** no provider credential exists in any process; spend is zero by
  construction; a cassette miss errors without spending.
* **`openai_compatible` (optional):** refuses to start without `PG_REAL_SPEND_CAP_MICRO_USD > 0`, explicit models,
  prices, pricing-table name and `PG_ASSERT_BOUNDED_COMPLETION=1`. Each call reserves its worst case against
  trial, run and global caps atomically, so *reserved* spend is bounded under concurrency. Definite
  non-billable failures release the reservation; unknown-billing outcomes after dispatch are **charged at the
  reserved maximum** and marked `uncertain`; reported usage above the reservation is recorded as overspend.
  The bound assumes models honour `max_tokens` for all billed output and the configured prices are the real
  tariff. **Tested only against a stub.** An independent provider usage record (attestation) would close the
  gap and is not implemented; use provider-side limits as well.
* Guarantees apply only to calls routed through the proxy.

## Design decisions (owner: project owner; none changes a requirement)

| # | Decision | State |
|---|---|---|
| D1 | `bytea` artifacts instead of S3 | **Resolved**: bounded 1 MB per artifact with quotas, retention prune with preview digest and tombstones (#14). |
| D2 | Polling UI instead of SSE | Acceptable: the API stream works and is tested. |
| D3 | MDE assumption source (F17) | Open. Recommend a stated assumption set per policy, never defaulted silently. |
| D4 | Hostile-scoring boundary (F9) | Open: document "cooperative only" or run the runner as a separate unprivileged process. |
| D5 | Executable task model (F2, F14) | In flight: bound plans stored (#15); execution is #18. |
| D6 | Patch format (F6) | Open: whole-file replacements or unified diffs with hygiene checks. |
| D7 | Token model | Static read/write tokens acceptable for single-org use; add rotation notes and per-component DB roles. |

## Completion plan (ordered)

1. **Merge #18 after scorer review** (bounded logs, disk, exit handling, image identity), then re-audit F2, F4, F5, F8,
   F9, F14 and Gates A/D. Land the queue-only load tool and Compose smoke (independent of #18; it does not close Gate D).
2. Wire "controls attested" into run/comparison policy if the owner wants a block (F5); decide D4.
3. F21: export-and-recompute test (PR #19 or equivalent). F13: trace-has-no-reasoning regression test.
4. F24: run the action in a real workflow on a throwaway branch; exercise comment posting.
5. **Measured outcomes (each needs retained artifacts):** (a) pin a public subset with reviewed terms and pass
   gold/empty controls on its images; (b) one real agent run under a capped, supervised budget (also the first
   real-provider check); (c) human labels for failed trajectories and the resulting agreement; (d) a real PR with
   a posted gate comment. Until then public text says "harness validated on a synthetic suite" and nothing more.

## Commands and what was actually run

| Command | Result in this audit |
|---|---|
| `uv run pytest -q` on `main` 24b34ca (Anvil smoke auto-runs: image sha256:c02c87c10dec present) | **701 passed, 108 skipped, 0 failed** |
| `PG_PLATFORM_TESTS=1 PG_DOCKER_TESTS=1 uv run pytest -q` on `main` 24b34ca | **791 passed, 18 skipped, 0 failed** (7m51s; skips: live-stack env unset, Windows symlinks, one inapplicable mutation) |
| Earlier Anvil failure on 92c7ff8 | `launch_failed` exit 125 = container-name conflict on a shared engine; fixed by #22 (420ee8b), not by retries |
| `docker compose --env-file .env.example config` | parses; stack **not started** (avoided duplicating shared services) |
| `node --test "dashboard/tests/*.test.mjs"`, live API/action/dashboard flow, desktop/mobile browser checks | **not re-run here**; pending PR #18 integration; last evidence: CI `dashboard-tests` green at each merged PR head |
| Live demo, client-CLI live flow, Anvil smoke | run earlier by their PR authors on hand-started stacks (see `docs/CLIENT_CLI.md`, `adapters/anvil/README.md`); not repeated |

Run artifacts: `artifacts/controls.json`, `artifacts/platform-demo.json` (git-ignored defaults),
`dashboard/tests/captured/`, `docs/STATS.md` tables. All data is synthetic harness or simulation output.

## Known doc drift (owned elsewhere, not edited here)

`docs/PLATFORM.md` "Known gaps" still says artifact retention is "in PR14" (merged). `docs/ADAPTERS.md` says the
Anvil `config.command` defaults to `anvil-pg-adapter` but `sandbox.agent_command` requires it (reported to the platform
owner). `docs/ROADMAP.md` and `docs/PROJECT_CONTEXT.md` predate the platform and are historical.

## Pending edits when #18 and the final gates land

Re-audit F2, F4, F5, F8, F9, F14, Gates A/D; update the README status table and `PROJECT_STATUS.md` pending
list; replace the pytest counts with the post-merge run; record #18's head and CI; re-check PLATFORM.md drift.
