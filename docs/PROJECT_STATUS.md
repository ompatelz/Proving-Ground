# Implementation status — 6 December 2026

## Codex continuation: interrupted run evidence

Ownership returned from Claude to Codex by owner instruction. Claude stopped with no running
commands; its work was retained on `feat/run-store` at `604fe05`. PRs #2, #3, and #4 remain
stacked and unmerged; this slice is based on #4 and does not authorize their merges.

The controls CLI now registers the full trial plan before scoring and prints the persisted
run ID immediately. A scoring interruption leaves all unfinished trials visible as pending.
Added `summary --store PATH --run-id ID` to inspect stored counts and trial states without
executing work. Unknown runs and missing database files are rejected.

Validation: 61 local tests passed, 5 opt-in Docker tests excluded in the default run; Ruff and
strict mypy passed. Regression tests cover interruption after one result, immutable evidence
during inspection, unknown runs and avoiding accidental creation of a summary database.
This is inspection support, not automatic execution resume or a leased worker scheduler.

Implementation authorized by the owner's latest request; this supersedes the earlier learning-only next step. Source: supplied portfolio brief, with the Proving Ground section preserved in `resources/SOURCE_BRIEF.md`.

Repository: `https://github.com/ompatelz/Proving-Ground`. PR #1 merged by owner instruction at
`bfcdbc4` after all Windows/Linux quality and real Linux Docker controls passed.
The next slice uses review branch `feat/versioned-task-manifests`.

## Manifest slice

Added strict version-one JSON task import/export/validation, bounded reads, duplicate-key and
unknown-field rejection, canonical file ordering, and complete task inputs in control reports.
Output collision is checked before any scorer launches. Review hardening: pathologically nested JSON, lone surrogates and whitespace-padded IDs are now
validation errors, and an aborted `controls` run releases its empty output reservation.
Local validation: **32 passed, 3 skipped**;
Ruff lint/format and strict mypy passed. Docker integration remains unavailable locally, but
the previous slice's real controls passed in GitHub CI. No task scheduler or API is implemented.

The task identity format is otherwise unchanged; sorting paths makes reordered multi-file
manifests equivalent. Custom manifests can be validated but cannot yet be executed by the CLI.

## Structured scoring slice (branch `feat/structured-scoring`, stacked on PR 2)

The scorer now runs a harness-owned `_runner.py` (hash recorded in reports as
`scorer_runner_hash`, report `schema_version` 2) that loads the task's unittest scorer and emits
per-test outcomes (`passed`/`failed`/`error`/`skipped`) as one marker line. The host retains only
bounded marker lines and discards other output. A task is resolved only if the container exit code
is 0 and every case passed; skips, missing/duplicate/malformed results and oversize lines are
unresolved agent-side outcomes, never infrastructure errors. Launch failures (125-127) and engine
outages remain `infra_error`.

Limitation: submitted code runs in the same process as the runner and can read the per-run marker
nonce, so it can forge results. Per-test output is diagnostic evidence for cooperative or buggy
submissions, not a hostile-code guarantee. Fail-to-pass / pass-to-pass task metadata is not modeled.

Validation (local Windows, Docker Desktop, `python:3.12-slim`
`sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`):
46 passed, 5 skipped without Docker; 5 real container tests passed with `PG_DOCKER_TESTS=1`
(gold/empty/bad, per-test outcomes, import-error submission, 5 MB noisy scorer output);
Ruff and strict mypy pass. The CLI controls run succeeded end to end.

## Run/attempt evidence store (branch `feat/run-store`, stacked on structured scoring)

`store.py` adds a stdlib SQLite store: runs, trials (immutable task manifest + hash, agent version,
seed, `max_attempts`) and append-only attempts (outcome, per-test cases, image, runner hash,
timestamp). Rules are enforced both in code and by database triggers/constraints: attempts cannot
be updated or deleted, trial definitions are immutable, trials are never deleted, and a trial
becomes terminal exactly once. Agent-side outcomes (completed, scorer_timeout,
invalid_submission) are final on the first attempt; `infra_error` attempts are retried up to
`max_attempts` and then mark the trial `infra_failed`, which is reported separately and never
counted as unresolved. `summary()` is recomputable from stored rows. `controls --store PATH`
persists a run. Stored tasks are re-verified against their hash on load.

Validation: 57 passed, 5 skipped without Docker; 5 real container tests passed locally; a real
`controls --store` run stored 3 scored trials (1 resolved, 2 unresolved).

Limitations: single-process SQLite only; no leases, heartbeats, reaper or concurrent workers yet
(the transaction is `BEGIN IMMEDIATE`, but multi-worker behavior is untested). Attempt timestamps
are caller-clock evidence, not tamper-proof; the database file itself is not signed.

## Implemented

- Installable Python package and CLI, locked development dependencies, Ruff, strict mypy and pytest configuration.
- Immutable task and submission contracts, canonical task hashes and task/agent/seed trial identities.
- Synthetic addition task with gold, empty and bad mock submissions; protected-path, traversal, duplicate and replacement-size validation.
- Fresh Docker scorer: trusted scorer is mounted separately from patched workspace, network denied, non-root, read-only filesystem, capped CPU/memory/PIDs/time, no provider credentials. Submitted code is never executed on the host.
- CLI JSON report with synthetic label, input hash, trial IDs and explicit infrastructure statuses; existing reports are preserved.
- Cross-platform quality CI and Linux container-control CI prepared for a future repository.

## Verification performed

On Windows with isolated CPython 3.12.9: `uv run pytest -q` yielded **14 passed, 3 skipped**. `uv run ruff check .`, `uv run ruff format --check .`, and `uv run mypy src` passed. Three real Docker control cases are opt-in and were skipped because the Docker Linux engine pipe is absent.

The first CLI attempt exposed Docker connection failure misclassification (exit 1). Added an explicit readiness check; engine unavailability must report infrastructure failure, never an agent-quality outcome. The earlier report is retained locally as failed development evidence.

## Limitations and next work

No real container success, public benchmark, paid provider, Anvil adapter, database, worker lease/recovery, API, statistics, dashboard or CI execution is claimed. The initial slice is partial Phase 1; Gate A is not passed until real gold/negative container controls succeed.

Current adapter uses full-file replacement of allowlisted files, not general unified diff. Default Python image uses a mutable development tag. Untrusted process output is discarded except bounded marker lines. Cleanup is attempted after timeouts; an unavailable engine can prevent removal. Docker launch races after readiness remain a classification limitation to address with container inspect/structured exit metadata.

Next: leased work queue (claim, heartbeat, reaper; kill-worker-mid-trial gate), then API; pin CI actions and the default image by digest. Runtime hardening must be validated before hostile workloads are accepted.
