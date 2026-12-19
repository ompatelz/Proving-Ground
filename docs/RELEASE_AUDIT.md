# Release audit: requirements F1-F25 against the code

Final re-audit **2026-12-10** against `origin/main` **6871d8c**. Evidence in section "Commands and what was
actually run" was gathered on **5955ad4** (PR #18 merge; #27 is a test-teardown change merged after) except where a
row names another commit. First audit: 1e74d6b (PR #12). This file does not change or remove any requirement in
`docs/REQUIREMENTS.md`. It records what exists, how it was checked and what is missing.
**Verdict: the platform is implemented and verified on synthetic data; the project is NOT claimed fully complete**
because required features remain partial (F4, F5, F6, F7, F9, F12, F13, F17, F18, F19) and no measured outcome
exists (Gate D). Exact gaps and which are implementable now are listed under "Remaining work".

## Audited refs

| Tag | Ref | Commit | Notes |
|---|---|---|---|
| **[M]** | `origin/main` | `6871d8c` | #8 analysis, #9 importers, #10 dashboard/action, #11 platform, #13 client CLI, #14 artifacts, #15 binding/controls, #16 Anvil mock adapter, #17 annotations, #18 bound execution, #19 recompute export, #21 queue-only benchmark, #22 Anvil smoke names, #23 Compose agent network, #24-#26 real-runner action integration, #27 owned-container teardown |
| pending | PR #28 | `d5c5dba` | top-level `--help` lists platform subcommands; reviewed, CI still running when this was written; not counted |

## Status vocabulary

* **V** implemented and verified: code exists and a named test or command passed.
* **P** partial: some behaviour exists; the missing behaviour is stated.
* **A** absent. (None of F1-F25 is wholly absent now.)

Two kinds of "done" are never mixed:

* **Product capability**: the software can do it; checkable with synthetic data.
* **Measured outcome**: a number about a real agent, a public benchmark or human agreement (a resolve rate, a
  kappa). **None exists, and none may be written into a README, résumé line or report until it is measured
  and its artifacts are retained.** A V below never implies a measured outcome.

## What changed since the first audit (1e74d6b -> 6871d8c)

Platform, dashboard, action (#11, #10); client CLI (#13); artifact lifecycle (#14); suite binding and controls
(#15); Anvil mock adapter (#16); failure annotations (#17); **image-bound task execution with hidden-test
scoring, enforced F2P/P2P case sets, server-created gold/empty controls and bounded scorer limits (#18)**;
recompute-from-export (#19); queue-only benchmark (#21); Compose agent-network override (#23); the action run
on a real GitHub runner (#24-#26). Net effect on rows: F2, F8, F14, F21, F22, F23, F24 up to V; F5 is V for
bound suites only; F4, F13, F18, F19 improved but stay partial. No gate moved to "met" beyond synthetic scope.

## F1-F25

| ID | Requirement (short) | Implemented in (main) | Verified by | Status | Missing behaviour |
|---|---|---|---|---|---|
| F1 | Suite immutable; update = new version | `migrations/0001_platform.sql` (immutability triggers); `registry.import_suite`; `importers/suite.py` `suite_hash` | `tests/test_api.py::test_suite_import_is_validated_idempotent_and_immutable`, `test_importers.py` | **V** | None for synthetic/inline suites. |
| F2 | Complete task spec (repo, base commit, issue, image, setup, scorer, timeout, limits, budget, tags) | `binding.py` stores one immutable plan per task (repo, base/setup commit, issue, digest-pinned image, setup steps, tags, limits, F2P/P2P, scorer identity); `bound_exec.py` and `agent_runtime/bound_runner.py` execute it | `test_binding.py`, `test_bound_exec.py`, `test_bound_hardening.py`; real run recorded below | **V** | Verified only on a locally built synthetic repo image. No real repository image exists. The legacy executable `Task` is still whole-file Python snippets. |
| F3 | Import provenance: source/version, date, terms review, selected ids, exclusions | `importers/` (`SourceInfo`, `TermsReview`, `SelectionSpec`, SHA-256 pins); `binding.bind_suite` verifies `pg-suite/1` against the caller's `expected_suite_hash` and stores import provenance | `test_importers.py`; `test_binding.py` (bind; rejects unpinned/unknown/untrusted) | **V** (capability) | No real dataset was acquired and no real terms review exists (a human decision, see `IMPORTERS.md`). Hashes prove consistency, not authorship; the write token is the trust anchor. |
| F4 | Synthetic suite, small custom suite, pinned public-subset importer | `synthetic_suite.py`; `import_custom_suite`, `import_swebench`; custom and imported suites bind and run (#18) | `test_e2e.py`; `test_importers*.py`; `test_bound_exec.py` (custom suite, real Docker) | **P** | Synthetic: V. A custom suite is executed, but only on a synthetic repo image. Public subset: importer and execution path exist; **no real dataset, image digests or terms review exist, so no public task has run.** A pytest scorer adapter (`scorers/pg_pytest_score.py`) is proven in Docker on a locally authored repo (`examples/pytest-bound/`); other harnesses have none. |
| F5 | Gold passes, empty/bad fail, tampering rejected before agent metrics are accepted | `cli.py controls`, `scorer.py`; `POST /v1/suites/{id}/controls/run` creates server-controlled gold and empty runs; `POST /v1/suites/controls` sets `controls_verified` only from those; a bound suite returns 409 for other agents until verified | `test_controls.py`; `test_bound_exec.py::test_controls_gate_then_agents_are_scored_by_hidden_tests`; live run below | **P** | **V for bound suites and for unbound suites with `controls_policy: required`** (runs, comparisons and gate passes fail closed; `waived` is explicit and never verified, legacy suites read as waived). Gold is writer-supplied. Controls on a public benchmark (Gate D) absent. |
| F6 | Adapter contract: task/workspace + limits in; patch, documented structured trace, process status out | `docs/ADAPTERS.md`, `agent_runtime/run.py`, `bound_runner.py` | `test_worker.py`, `test_bound_runner.py` | **P** | Submissions are **full-file replacements** (no unified diff; at most 2000 text files / 8 MB of the repo is shown); trace is `{kind, summary}` only; workspace is a JSON bundle on stdin. |
| F7 | Mock, naive and Anvil adapters share the task/budget/artifact/scoring path | `worker.py`; adapters `mock`/`naive`/`anvil`; `adapters/anvil/` | `test_worker.py`, `test_e2e.py`; `test_anvil_adapter.py` (unit + real-container smoke, auto-runs when the local image exists) | **P** | Anvil ran only as the **local, mock-mode** CLI (no model, cannot edit, always an empty unresolved patch). No model call through the proxy, so budget integration with a real Anvil is unproven. The image is local-only (no license file); the smoke is skipped in CI. |
| F8 | Non-root ephemeral sandboxes; CPU/mem/PID/disk/wall limits; network denied except proxy | `sandbox.py`; scorer container in `bound_exec.py` (read-only root, caps dropped, uid 65534, memory/CPU/PID caps, `/work` tmpfs sized from the memory cap, `VOLUME` images rejected, agent limits clamped to the task plan, `rm -fv` of exactly-owned containers) | `test_agent_sandbox_is_isolated_and_holds_no_provider_secrets`, `test_agent_container_is_isolated_and_gone`, `test_bound_hardening.py`, `test_bound_exec.py` (noisy/endless output, read-only root, capped scratch); `platform-runtime` CI | **V** | Scratch disk is RAM-backed tmpfs, not a quota on a real disk. gVisor unused. The scorer container is not a security boundary against hostile code (see F9). |
| F9 | Score in a fresh trusted container; reject test/scorer edits and out-of-repo paths | `scorer.py`, `_runner.py`, `contracts.Submission.apply`; bound path: fresh container per score, hidden tests restored after the submission, unsafe/`.git`/symlink paths are `agent_error` | `test_controls.py::test_tampering_does_not_launch_docker`, `test_unsafe_paths_rejected`; `test_bound_exec.py` (tamper run: overwritten hidden test gains nothing) | **P** | Cooperative/buggy submissions only: scored code shares a container (and, for unittest runs, a process) with the scoring command and can forge the case report. Needs a separate unprivileged runner (decision D4). |
| F10 | Status taxonomy with retryable attempts | schema `CHECK`s; `leases.py`; `views.ui_status` | `test_queue.py`, `test_worker.py::test_crash_and_timeout_are_agent_outcomes_not_infra` | **V** | Exit 137 not caused by our timeout is `agent_error` (documented decision). |
| F11 | Lease renewal, safe retry, no duplicate authoritative result | `leases.py` (fence token, heartbeat, reaper) | `test_queue.py`, `test_recovery.py::test_killed_worker_mid_trial_is_recovered_with_one_authoritative_result` | **V** | Worker is host-run, not containerized. |
| F12 | Budget proxy: no master keys to agents; short-lived credentials; caps; usage log; cassette replay | `proxy.py`, `budget.py` | `test_proxy.py` (caps under concurrency, credential races, overspend recorded, unknown-billing charged at the reserved maximum, global cap); `test_e2e.py` runaway agent | **P** | The real-provider path has only run against a stub. The ledger is conservative accounting, not a billing guarantee (see Spending). No provider-side attestation, no per-provider rate limiting. |
| F13 | Store patch, redacted structured trajectory, logs, score, environment identity; never secrets or hidden reasoning | `artifacts` rows + `artifact_lifecycle.py` (quotas, retention prune, tombstones, 410 on pruned), `sandbox.redact`, `worker.py` provenance | `test_artifact_lifecycle.py` (15), `test_artifact_api.py` (5), `test_worker.py::test_artifacts_provenance_and_no_scorer_in_agent_bundle` | **P** | Retention/deletion now exists (decision D1 met). Still: redaction is regex plus known secrets, not a proof; no test asserts a trace cannot carry model reasoning text; artifact reads accept any valid bearer token (no per-artifact access policy). |
| F14 | Resolved = all F2P pass and all P2P still pass; pinned scorer | `binding.evaluate_cases` (every F2P and P2P present and `passed`; nonzero exit, signal, missing/duplicate/skipped/malformed reports never succeed) called by the bound worker path | `test_binding.py::test_evaluate_cases_enforces_case_sets`; `test_bound_exec.py` (missing required case never resolves) | **V** | For bound tasks. Legacy synthetic tasks keep "every collected test passed". A real harness needs a log-parser scorer that writes `PG_CASES`; none exists. |
| F15 | Paired comparison, 2x2 table, changed tasks, per-task links | `analysis/compare.py`; `comparisons.py`; dashboard compare view | `test_analysis_pairing.py`, `test_analysis_compare.py`, `test_api.py::test_action_flow_comparison_and_gate`, `test_comparison_refuses_mismatched_suites_and_budgets` | **V** | None. |
| F16 | Single-run intervals; declared paired method | `analysis/stats.py`; `docs/STATS.md` | `test_analysis_stats.py`; `python -m proving_ground.analysis.validation [--full]` | **V** | Primary interval is flagged `design_support.supported=false` below 40 tasks. Simulation evidence only. |
| F17 | MDE with assumptions | `analysis/power.py`; `comparisons.create_comparison` accepts `mde_assumptions` | `test_analysis_power.py`; `dashboard/tests/real-shapes.test.mjs` | **P** | Repeated-seed designs report MDE `unavailable` unless the caller supplies `task_concentration`/`effect_sd`; there is no pilot-derived default (decision D3). Gate policies can now declare versioned `mde_assumptions` (labelled `assumption_source`); nothing is guessed. |
| F18 | Cost, latency, tokens, failures, retries, flakiness | `registry.run_view` summary; `GET /v1/runs/{id}/flakiness` (`consistency_summary`, p50/p95 latency); trial `analysis_tags` | `test_api.py` flakiness case (200, 404, 422); dashboard seed-consistency | **P** | Flakiness is seed-consistency only: scorer-rerun flake detection is optional (`scorer_reruns`, bounded, append-only, first result authoritative); tags are status-derived (traces have no tool events). Cost figures depend on the declared pricing table (synthetic: mock). |
| F19 | Human labels and heuristic tags; classifier reports version and calibration vs human labels | `annotations.py` (append-only labelsets, annotations, calibrations), `annotations_api.py`; `analysis/failures.py`; `views.failure_tags` | `test_annotations.py` (11, real PostgreSQL, fabricated fixture labels) | **P** | Mechanics are implemented and tested. **No human labels exist, so no agreement figure may be claimed** (`agreement_claim_allowed` needs a non-synthetic human reference, non-synthetic trials, at least 50 labels). No judge, no automatic heuristic labelling of platform trials; labeler identity is owner-attested (`provenance_verified: false`). |
| F20 | Versioned gate; pass/fail/inconclusive with thresholds and reasons | `analysis/gate.py`; `POST /v1/policies`, `/v1/gates/check` | `test_analysis_gate.py` (14); `test_api.py::test_action_flow_comparison_and_gate` | **V** | None. |
| F21 | Aggregates regenerable from task-level results and pinned analysis version | `views.results_export` (`GET /v1/runs/{id}/results`); stored comparison params and `analysis_version` | `tests/test_api.py::test_comparison_can_be_recomputed_from_exported_rows` (#19) | **V** | None for synthetic runs. |
| F22 | CLI/API: create/list suites and agents, start/inspect runs, fetch trials/artifacts, comparisons, gates | `api.py` (all routes incl. list suites/agents/policies); `client_cli.py` (`proving-ground-client`) | `test_api.py`; `test_client_cli.py` (29); `tests/live/test_client_cli_live.py` against a real stack | **V** | The CLI does not download artifact bytes, stream events or call annotation/artifact-prune endpoints (API only). |
| F23 | Review surface | `dashboard/` (runs, run, trial, comparison, consistency, cost-quality plot) | `dashboard/tests/*.test.mjs` (10/10), `test_dashboard_server.py`; **live browser pass on 2026-12-10**: runs, run, trial, compare, not-found, empty and error states, hostile text, at a real 390x844 @2x and 1280x800 viewport (CDP) | **V** | Cross-run hard-task view, search, export absent. The 390 px pass found clipped long text in suite-provenance cards; fixed in PR #31 (merged). |
| F24 | Reusable action: base vs candidate, paired evidence and gate; cache only immutable base results | `action/` (composite `action.yml`; `allow-synthetic-summary` is summary-only, default false) | `test_action.py`; `.github/workflows/action-integration.yml` on a real GitHub runner (#24-#26): two invocations reuse the base, start fresh candidates, store comparisons, expect `inconclusive`; `uses: ./action` over runner-only HTTPS refuses synthetic rendering by default and succeeds with the opt-in | **V** | Synthetic data and a runner-local API only. Comment posting was never exercised against GitHub (post still refuses synthetic data). `action.yml` is not linted by a dedicated tool. |
| F25 | Run progress reconciles with persisted trials | `GET /v1/runs/{id}/events` (SSE), `run_view.progress`; dashboard polling | `test_api.py::test_lists_trials_events_and_auth` | **V** (API stream) | Dashboard polls rather than consuming SSE (decision D2). |

Counts: **V** F1, F2, F3 (capability), F8, F10, F11, F14, F15, F16, F20, F21, F22, F23, F24, F25 (15); **P** F4, F5, F6, F7, F9, F12, F13, F17, F18, F19 (10); **A** none. Several V rows are scoped as stated (synthetic data, bound tasks only, etc.).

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
| A trustworthy scorer | **Met for the synthetic suite and a synthetic image-bound task** | `container-controls` CI; live gold/empty/tamper run below. Cooperative-submission guarantee only. Not met for any public benchmark. |
| B safe, recoverable worker | **Met for the synthetic harness** | `test_recovery.py`, `test_e2e.py`, CI `platform-runtime`. Hostile-scoring resistance not claimed. |
| C validated statistics | **Met as simulation evidence** | `docs/STATS.md`, `analysis/validation.py`. Says nothing about any agent. |
| D real agent and benchmark slice | **Not started (measured outcome)** | The execution machinery now exists (#18, #21). Still needs a reviewed public subset with real pinned images, a scorer adapter for the repository's harness (pytest exists, synthetic-proven only), passing gold/empty controls on them, and a real agent under a capped budget. |
| E CI and portfolio release | **Partial** | The action ran on a real GitHub runner against a runner-local API on synthetic data (#24-#26); a clean-checkout install and Compose demo were observed once (see commands table). No real PR has received a gate comment. Résumé claims wait for Gate D artifacts. |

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
| D5 | Executable task model (F2, F14) | **Resolved**: bound plans (#15) execute through #18; full-file replacements are the submission format (see D6). |
| D6 | Patch format (F6) | Open: whole-file replacements or unified diffs with hygiene checks. |
| D7 | Token model | Static read/write tokens acceptable for single-org use; add rotation notes and per-component DB roles. |

## Remaining work (exact gaps; none is hidden behind "done")

**Implementable now, no external dependency:**

1. F13: add a regression test that a trace can never carry model reasoning text; per-artifact access policy.
2. F5: make "controls verified" a policy input for unbound runs and comparisons (owner decision D-policy).
3. F6/D6: accept unified diffs with hygiene checks, or keep full-file replacements and say so in every claim.
4. F9/D4: run the scoring command as a separate unprivileged process so scored code cannot forge the case report.
5. F4/Gate D prerequisite: the pytest scorer adapter exists (`scorers/pg_pytest_score.py`, Docker-proven on a synthetic repo); scorer adapters for any non-pytest harness, and mapping public F2P/P2P ids to pytest node ids, remain.
6. F17/D3: a stated MDE assumption set per policy; F18: scorer-rerun flake detection.
7. F23: PR #31 (provenance wrapping + `viewport_check.mjs`) is merged; keep the 390 px check in release checks.
8. D7: token rotation notes and per-component database roles.

**Needs an owner decision or a human:** reviewing dataset terms (F3/F4), authorising the first capped real-provider
spend (F12), human labelling of failed trajectories (F19), posting a gate comment on a real pull request (F24).

**External dependencies not available here:** a paid provider key and budget for a real agent run; the public
dataset and its images; human labellers; Anvil with a model (and its license).

**Measured outcomes (each needs retained artifacts; none exists):** (a) gold/empty controls on a pinned public
subset's images; (b) one real agent run under a capped, supervised budget; (c) human-label agreement;
(d) a real PR with a posted gate comment. Until then public text says "harness validated on synthetic data".

## Commands and what was actually run

| Command / check | Result |
|---|---|
| Environment | Windows 11 (10.0.26300), Docker Desktop 29.10.1, Python 3.12 via uv, Node v24.18.0 `node --test`; local image `pg-anvil-adapter:local` sha256:c02c87c10dec present; paid provider: none |
| `ruff check .`, `ruff format --check .`, `mypy src` on 5955ad4 | pass (118 files formatted, 46 source files) |
| `uv run pytest -q` on 5955ad4 (default; Anvil smoke auto-runs because the local image exists) | **729 passed, 131 skipped, 0 failed** |
| `PG_PLATFORM_TESTS=1 PG_DOCKER_TESTS=1 uv run pytest -q` on 5955ad4 (own PostgreSQL container, real sandboxes) | **841 passed, 19 skipped, 0 failed** (13m02s). Skips: live-stack tests needing `PG_LIVE_API`, Windows symlink permission, one inapplicable fixture mutation |
| `tests/live` against a hand-started stack (own PostgreSQL, API, worker) | `test_live.py` 3 passed; `test_client_cli_live.py` 8 passed |
| `node --test "dashboard/tests/*.test.mjs"` | **10/10 passed** |
| Live image-bound run (synthetic repo image built locally, digest sha256:a9e192ff0724884b..., mock agents, real API/worker/PostgreSQL/Docker) | run before controls: **409 refused**; gold run: 2/2 resolved; empty run: 0/2 resolved; `controls_verified: true`; fixture-good agent: 2/2 resolved; tamper agent (overwrites the hidden test, escapes the repo): 0/2 resolved. Synthetic fixtures, not agent capability |
| Dashboard live data, desktop browser (Chrome, ~1700 px) | runs list, run, trial, comparison list and detail, not-found: render, no horizontal overflow; empty database shows "No runs yet"; unreachable API shows a 502 error message; hostile HTML in suite/agent/patch text did not execute and a fake `sk-` secret was never shown. Reached through a local header-stripping proxy because the dashboard server (correctly) rejects the browser tool's cross-site navigation; that guard is covered by `test_dashboard_server.py` |
| **390 px mobile** (CDP `Emulation.setDeviceMetricsOverride` 390x844 @2x, touch on; innerWidth 390 confirmed) | 7 routes: no page overflow, nav clicks work, hostile text inert. **Found** clipped long text in provenance cards (268 px in 175 px); fixed by PR #31 (merged) and re-run clean with the hardened helper (`dashboard/tools/viewport_check.mjs`: deadlines, owned-Chrome cleanup, no token in argv; failure test passes; PR head 9f7a4e2). Earlier `--window-size` screenshots were misleading (headless lays out wider) and are not evidence. The dashboard's cross-site guard stayed on: CDP `Page.navigate` is accepted, no proxy needed this time |
| Real GitHub runner, workflow `action-integration` (#24-#26) | green on each PR head: two evaluate invocations reuse the base and start fresh candidates; `uses: ./action` over runner-only HTTPS **refuses** synthetic rendering by default (exit 3, no summary) and **succeeds** with `allow-synthetic-summary: true` (labelled summary, same-invocation candidate reuse); no token in uploaded evidence |
| Queue-only benchmark (#21), `docs/BENCHMARKS.md` | 12 runs of 1000 synthetic trials: all finished, 0 duplicates, invariants OK; ~29-39 trials/s on one laptop. **Queue only, not agent throughput** |
| Clean-checkout verification of main 5955ad4 (platform worker, not repeated here) | `uv sync --locked` 6 s, `uv build` 3 s, wheel installed in a fresh venv with both entry points working, migrations 1,2,3,4,10,20,30, unique Compose project (ports 25432/28000, own agents network) healthy in 74 s, synthetic demo (3 agents x 8 trials) 56 s rc 0. One local observation, not a performance guarantee |
| Earlier Anvil failure on 92c7ff8 | `launch_failed` exit 125 = container-name conflict on a shared engine; fixed by #22, not by retries |
| Incident: silent API/worker exit | investigated: detached processes under a logging wrapper survive tool calls and a tool timeout-to-background; a deliberate hard kill gives a signature of the same shape (exit 4294967295, no traceback, no shutdown line); restart on the same database kept all runs. Conclusion: **consistent with** external hard termination; no product crash reproduced; original cause and terminating process **unknown** (a matching signature does not prove it, nor exclude a native or product crash). Incident: during the investigation one broad `Get-Process proving-ground \| Stop-Process` was issued against the exact-PID rule; it exited 255 and the investigator's own processes survived, so it most likely stopped nothing, but the effect is uncertain; the core worker (uninterrupted 812-pass tests) and the analysis worker (uninterrupted 873-pass tests, no long-lived services) confirmed no impact on their task-owned processes around 16:10 IST; that is not broader proof of no impact, and the original cause stays unknown |

Run artifacts: `artifacts/controls.json`, `artifacts/platform-demo.json` (git-ignored defaults),
`dashboard/tests/captured/`, `docs/STATS.md` tables. All data is synthetic harness or simulation output.

## Known doc drift

`docs/ADAPTERS.md` says the Anvil `config.command` defaults to `anvil-pg-adapter` while `sandbox.agent_command`
requires it. `docs/ROADMAP.md` and `docs/PROJECT_CONTEXT.md` carry a status banner and are otherwise historical.
PR #28 (help discoverability) is merged; top-level `--help` now lists the platform commands.
