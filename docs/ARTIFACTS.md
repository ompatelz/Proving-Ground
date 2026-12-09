# Artifact lifecycle (F13)

Status: implemented, wired into the API/views and tested end to end against real PostgreSQL
(`tests/test_artifact_lifecycle.py`, `tests/test_artifact_api.py`). Nothing here has been run against a paid provider.

## Decision: payloads stay in PostgreSQL `bytea` (bounded v1)

Artifacts (`agent_log`, `trace`, `patch`, `score`, ...) are written once per completed trial. The worker
already truncates each to 1 MB. v1 keeps them in `artifacts.content` because completion stays one atomic
transaction (result + artifacts + budget), there is no second store to lose or leak, and the quotas below
bound growth. Object storage (S3) is the upgrade when the total quota is routinely near its limit; the
tombstone model (hash and size kept, payload gone) already matches it.

## What migration `0010_artifact_lifecycle.sql` adds

| Object | Purpose |
|---|---|
| `artifacts.state` (`stored` / `pruned` / `quota_dropped`), `created_at`, `run_id` | lifecycle state; `content` is NULL exactly when state is not `stored` (CHECK). Existing rows are backfilled (`created_at` = their result's time). |
| `artifact_quota_policy` | append-only, immutable policy rows; the newest row applies. Seeded: 1 MB per artifact, 8 MB per trial, 2 GB per run, 50 GB total. |
| `artifact_usage` | O(1) live-byte counters per trial, run and total (maintained by the trigger and by prune). |
| `artifact_prunes`, `artifact_tombstones` | append-only audit (who, why, which policy, plan digest) and one tombstone per removed payload. Immutable (`pg_forbid`). |
| trigger `artifacts_admit` | on every insert: size/sha256 must match the content, then quotas are checked **inside the transaction** under row locks on the counters (order trial, run, total), so concurrent completions cannot race past a limit. |
| trigger `artifacts_guard` | DELETE is always refused. UPDATE is refused except the exact `stored -> pruned` transition (content removed, every identifying column unchanged) while `pg.artifact_lifecycle='prune'` is set by `execute_prune` in the same transaction. |
| two partial indexes | retention scans are bounded index range scans over `state='stored'` rows. |

### Quota and loss policy (every kind is bounded)

No artifact kind is exempt: `max_total_bytes` is a hard upper bound on live payload bytes in the table
(the counters are exact, updated in the same transaction as the insert; `usage_drift` audits them).
Over quota never fails a trial's completion. The artifact row is stored metadata-only
(`state='quota_dropped'`, `content` NULL) with the **true** sha256 and size, an append-only tombstone
(`quota:artifact_bytes|trial_bytes|run_bytes|total_bytes`) and an `artifact_quota_dropped` event in the run's
event stream (`kind`, `attempt_no`, `size`, `sha256`, `reason`, `essential`). So the loss is explicit:
reads answer **410 Gone** with that metadata, trial detail lists each artifact with `state`/`available`, and
`missing_evidence(conn, trial_id)` lists what is gone.
`patch` and `score` are *essential evidence*. They are held to the same hard limits, but every other kind may
only fill 7/8 of the trial, run and total limits, so 1/8 headroom is reserved for essential kinds: logs and
traces cannot crowd out a patch or score. When even that headroom is exhausted the essential artifact is
dropped like any other and shows up as `essential: true` in the 410 body and the event; a result with a
missing patch or score is still recorded, and consumers must treat it as "evidence missing", not as empty.
Lowering a quota does not prune what already exists. Immutable: `results`, `trials`, provenance and
comparisons are never touched; all references by sha256/size stay valid after pruning.

Known limit: the `total` counter row is a single hot row, so artifact inserts across all runs serialize
briefly at the end of each completion transaction. Fine at v1 scale; split or drop the total quota if
completion throughput ever needs it. The guard flag is defence in depth, not an access-control boundary:
use database roles for that.

## Python API (`proving_ground.artifact_lifecycle`)

The helper's `confirm_digest` is optional so a trusted in-process job (e.g. scheduled retention that
owns its policy) can prune without a human preview. The public HTTP endpoint never allows that: it requires
the preview digest (see Integration).

All mutating calls take an `Actor` and run in the caller's transaction (the caller commits).

```python
Actor(name, can_write=False)              # build from the VERIFIED token; can_write only for the write token
get_quota_policy(conn) -> (policy_id, QuotaPolicy)
set_quota_policy(conn, actor, QuotaPolicy(max_artifact_bytes, max_trial_bytes, max_run_bytes, max_total_bytes)) -> policy_id
usage(conn, run_id=None, trial_id=None) -> {"total": {...}, "run": {...}, "trial": {...}}   # O(1)
plan_prune(conn, PrunePolicy(cutoff, kinds=("agent_log","trace"), run_id=None, limit=500)) -> PrunePlan   # dry run, read-only
execute_prune(conn, actor, policy, reason, confirm_digest=None) -> PruneResult   # explicit; digest optional here
read_artifact(conn, trial_id, kind) -> ArtifactRead   # KeyError = never existed; content None + state/reason = gone
```

Policy rules (all strict, raise `LifecycleError`): `cutoff` is an explicit timezone-aware datetime that
must not be in the future (database clock); `kinds` is a tuple of 1-16 distinct `[a-z_]{1,32}` names;
`patch`/`score` need `allow_essential=True`; `limit` is an int in 1..10000 (booleans and floats refused);
quota values are ints with `artifact <= trial <= run <= total`, artifact at most 16 MiB, total at most 1 TiB.
`reason` is 1-200 printable characters and is rejected if it looks like a secret; payload bytes are never
copied into the audit tables or plans.

Retention semantics: candidates are the `stored` artifacts of the listed kinds with `created_at < cutoff`,
ordered oldest first, at most `limit` per call (`more=True` means call again). `plan_prune` is
deterministic for a database state and returns a `digest`; `execute_prune(..., confirm_digest=digest)` raises
`PlanChanged` if the eligible set differs. Execution takes `FOR UPDATE SKIP LOCKED` on the artifact rows, so
it never waits on writers or readers and two pruners never process the same row. A run with nothing eligible
writes no audit row. Reads never prune, expire or rewrite anything.

## Integration (done in this PR; the platform owner agreed to these exact edits)

- `api.py`: the artifact endpoint delegates to `artifact_api.artifact_http_response` (200 bytes, 410 JSON
  metadata, 404 never existed) and `create_app` ends with `artifact_api.register(app, pool, reader, writer)`.
- `views.trial_detail`: tolerates NULL `patch`/`trace` payloads (empty diff/trajectory) and reports `state`
  and `available` per artifact. These were the only readers of `artifacts.content`.
- New endpoints, authorization from the existing bearer tokens (`LifecycleError` 422, `NotAuthorized` 403,
  `PlanChanged` 409): `GET /v1/artifacts/usage?run_id=&trial_id=` (read), `PUT /v1/artifacts/quota` (write),
  `POST /v1/artifacts/prune/preview` (read, dry run) and `POST /v1/artifacts/prune` (write; body `cutoff`
  ISO-8601 with timezone, `kinds`, `run_id`, `limit`, `allow_essential`, `reason`, and a **required** preview
  `digest`: 64 lowercase hex from `/prune/preview` for the same body. Missing, null, wrong-type or malformed
  digests are 422 before anything is touched; a stale preview (eligible set changed) is 409).
- The worker and `leases.complete` are unchanged: the trigger enforces quotas without failing completion.
- Do not enable migration 0010 anywhere without the `api.py`/`views.py` changes: quota drops happen
  automatically, not only on explicit prune.

## Tests (real PostgreSQL)

Guard and flag behaviour, hash/size admission, patch/score held to every quota (single, concurrent, counters exact), 7/8 headroom, loss events, HTTP 410/404/200 and trial-detail behaviour with dropped and pruned payloads, endpoint authorization and validation, strict policy types, authorization, quota degrade without
failing results, 12 concurrent completions across two runs never exceeding trial/run/total limits with
counters equal to real sums, dry run read-only and deterministic with an exact cutoff, execution with
tombstones/audit and untouched results and trials, idempotent re-run, batching and run scope, 3 readers x
3 pruners with no torn read, completions + prunes + policy changes without deadlock, no payload or secret in
audit surfaces, and the upgrade backfill from schema 0003.
