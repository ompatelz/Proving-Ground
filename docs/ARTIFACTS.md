# Artifact lifecycle (F13)

Status: implemented and tested against real PostgreSQL (`tests/test_artifact_lifecycle.py`); not wired into
the API/worker yet (see "Integration contract"). Nothing here has been run against a paid provider.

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

Over quota never fails a trial: the artifact row is stored metadata-only (`quota_dropped`) with the **true**
sha256 and size plus a tombstone (`quota:artifact_bytes|trial_bytes|run_bytes|total_bytes`). `patch` and
`score` are essential evidence: counted, never dropped (bounded by the worker's 1 MB per artifact).
Lowering a quota does not prune what already exists. Immutable: `results`, `trials`, provenance and
comparisons are never touched; all references by sha256/size stay valid after pruning.

Known limit: the `total` counter row is a single hot row, so artifact inserts across all runs serialize
briefly at the end of each completion transaction. Fine at v1 scale; split or drop the total quota if
completion throughput ever needs it. The guard flag is defence in depth, not an access-control boundary:
use database roles for that.

## Python API (`proving_ground.artifact_lifecycle`)

All mutating calls take an `Actor` and run in the caller's transaction (the caller commits).

```python
Actor(name, can_write=False)              # build from the VERIFIED token; can_write only for the write token
get_quota_policy(conn) -> (policy_id, QuotaPolicy)
set_quota_policy(conn, actor, QuotaPolicy(max_artifact_bytes, max_trial_bytes, max_run_bytes, max_total_bytes)) -> policy_id
usage(conn, run_id=None, trial_id=None) -> {"total": {...}, "run": {...}, "trial": {...}}   # O(1)
plan_prune(conn, PrunePolicy(cutoff, kinds=("agent_log","trace"), run_id=None, limit=500)) -> PrunePlan   # dry run, read-only
execute_prune(conn, actor, policy, reason, confirm_digest=None) -> PruneResult                          # explicit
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

## Integration contract for the platform (not done here: api.py, worker.py, views.py are not mine)

1. **Required before pruning or quotas are enabled in production**: two existing readers assume `content` is
   never NULL and raise `TypeError` today (reproduced with a pruned `patch`):
   `views.trial_detail` (`json.loads(bytes(arts["patch"]["content"]))`) and the artifact endpoint in `api.py`
   (`bytes(row["content"])`). Use `read_artifact`; return **410 Gone** with `state`, `sha256`, `size`, `reason`
   when `content is None`, and have `trial_detail` skip/mark the patch diff when its payload is gone.
   With the default policy only `agent_log`/`trace` are prunable and `patch`/`score` are never dropped, so
   this only bites if someone passes `allow_essential=True`, but a `quota_dropped` custom kind will also hit
   the endpoint.
2. Suggested endpoints (all use the existing bearer dependencies; map `LifecycleError` 422, `NotAuthorized` 403,
   `PlanChanged` 409):
   `GET /v1/artifacts/usage?run_id=` (reader), `PUT /v1/artifacts/quota` (writer),
   `POST /v1/artifacts/prune/preview` (reader or writer; read-only) and `POST /v1/artifacts/prune` (writer,
   body carries `cutoff`, `kinds`, `reason` and the preview `digest`). Build `Actor("api", can_write=True)` only
   inside the writer dependency.
3. The worker needs no change: `leases.complete` inserts artifacts exactly as before; the trigger enforces
   quotas and never fails the completion.
4. Run the migration as usual (`migrate`); the backfill scans `artifacts` once.

## Tests (real PostgreSQL)

Guard and flag behaviour, hash/size admission, strict policy types, authorization, quota degrade without
failing results, 12 concurrent completions across two runs never exceeding trial/run/total limits with
counters equal to real sums, dry run read-only and deterministic with an exact cutoff, execution with
tombstones/audit and untouched results and trials, idempotent re-run, batching and run scope, 3 readers x
3 pruners with no torn read, completions + prunes + policy changes without deadlock, no payload or secret in
audit surfaces, and the upgrade backfill from schema 0003.
