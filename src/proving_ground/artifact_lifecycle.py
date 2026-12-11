"""Bounded artifact lifecycle: quotas, deterministic retention pruning, tombstones, safe reads.

Quotas are enforced inside PostgreSQL (migration 0010, trigger on ``artifacts``), so every writer is
covered and concurrent completions cannot race past a limit. This module holds the operator side:
reading and changing the quota policy, previewing and executing retention pruning, and reading an
artifact without confusing "pruned" with "never existed". It never deletes rows, never prunes on
read, and every query is a bounded index range scan. See docs/ARTIFACTS.md for the contract.
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from proving_ground.db import Conn
from proving_ground.sandbox import SECRET_RE

KIND_RE = re.compile(r"^[a-z_]{1,32}$")
ACTOR_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,64}$")
ESSENTIAL_KINDS = (
    "patch",
    "score",
)  # must match pg_artifact_admit(): 1/8 quota headroom, same hard limits
DEFAULT_PRUNE_KINDS = ("agent_log", "trace")
MAX_BATCH = 10_000
MAX_KINDS = 16
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 1024**4


class LifecycleError(ValueError):
    """Invalid policy or argument (map to HTTP 422)."""


class NotAuthorized(PermissionError):
    """The caller is not allowed to mutate artifact state (map to HTTP 403)."""


class PlanChanged(RuntimeError):
    """The data no longer matches the previewed plan (map to HTTP 409); preview again."""


@dataclass(frozen=True)
class Actor:
    """Who is asking. The HTTP layer builds this from the *verified* bearer token only:
    ``Actor(name="api", can_write=True)`` for the write token, ``can_write=False`` for read."""

    name: str
    can_write: bool = False


def _require_write(actor: Actor) -> None:
    if not isinstance(actor, Actor) or not actor.can_write:
        raise NotAuthorized("artifact lifecycle changes need the write role")
    if not ACTOR_RE.match(actor.name):
        raise LifecycleError(f"actor name must match {ACTOR_RE.pattern}")


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:  # bool and float are refused
        raise LifecycleError(f"{name} must be an integer in [{lo}, {hi}]")
    return value


def _reason(text: Any) -> str:
    if (
        not isinstance(text, str)
        or not 1 <= len(text) <= 200
        or not text.isprintable()
        or SECRET_RE.search(text)
    ):
        raise LifecycleError("reason must be 1-200 printable characters and contain no secrets")
    return text


# -- quota policy ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class QuotaPolicy:
    max_artifact_bytes: int
    max_trial_bytes: int
    max_run_bytes: int
    max_total_bytes: int

    def __post_init__(self) -> None:
        a = _int(self.max_artifact_bytes, "max_artifact_bytes", 1, MAX_ARTIFACT_BYTES)
        t = _int(self.max_trial_bytes, "max_trial_bytes", a, MAX_TOTAL_BYTES)
        r = _int(self.max_run_bytes, "max_run_bytes", t, MAX_TOTAL_BYTES)
        _int(self.max_total_bytes, "max_total_bytes", r, MAX_TOTAL_BYTES)


def get_quota_policy(conn: Conn) -> tuple[int, QuotaPolicy]:
    row = conn.execute(
        "SELECT policy_id, max_artifact_bytes, max_trial_bytes, max_run_bytes, max_total_bytes"
        " FROM artifact_quota_policy ORDER BY policy_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None  # migration 0010 seeds the first policy
    return row["policy_id"], QuotaPolicy(
        row["max_artifact_bytes"],
        row["max_trial_bytes"],
        row["max_run_bytes"],
        row["max_total_bytes"],
    )


def set_quota_policy(conn: Conn, actor: Actor, policy: QuotaPolicy) -> int:
    """Append a new immutable quota policy (effective for later inserts). Lowering a limit never
    prunes existing artifacts; use ``execute_prune`` for that."""
    _require_write(actor)
    if not isinstance(policy, QuotaPolicy):
        raise LifecycleError("policy must be a QuotaPolicy")
    row = conn.execute(
        "INSERT INTO artifact_quota_policy (max_artifact_bytes, max_trial_bytes, max_run_bytes,"
        " max_total_bytes, actor) VALUES (%s,%s,%s,%s,%s) RETURNING policy_id",
        (
            policy.max_artifact_bytes,
            policy.max_trial_bytes,
            policy.max_run_bytes,
            policy.max_total_bytes,
            actor.name,
        ),
    ).fetchone()
    assert row is not None
    return int(row["policy_id"])


def usage(conn: Conn, *, run_id: str | None = None, trial_id: str | None = None) -> dict[str, Any]:
    """Live (unpruned) payload bytes: total, plus the run and/or trial when given. O(1)."""
    scopes = [("total", "all")]
    if run_id is not None:
        scopes.append(("run", run_id))
    if trial_id is not None:
        scopes.append(("trial", trial_id))
    out: dict[str, Any] = {}
    for scope, key in scopes:
        row = conn.execute(
            "SELECT bytes, artifacts FROM artifact_usage WHERE scope=%s AND key=%s", (scope, key)
        ).fetchone()
        out[scope] = (
            {"bytes": row["bytes"], "artifacts": row["artifacts"]}
            if row
            else {
                "bytes": 0,
                "artifacts": 0,
            }
        )
    return out


def usage_drift(conn: Conn, run_id: str) -> int:
    """Counter minus the real sum of stored bytes for one run (0 when consistent). Bounded by the
    run's own artifacts; an audit helper, not for hot paths."""
    real = conn.execute(
        "SELECT coalesce(sum(size), 0)::bigint AS n FROM artifacts"
        " WHERE run_id=%s AND state='stored'",
        (run_id,),
    ).fetchone()
    counted = usage(conn, run_id=run_id)["run"]["bytes"]
    assert real is not None
    return int(counted - real["n"])


# -- retention ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PrunePolicy:
    """Which artifact payloads may be removed. ``cutoff`` is explicit (never "now - N days"), so a
    previewed plan means the same thing when it is executed later."""

    cutoff: datetime
    kinds: tuple[str, ...] = DEFAULT_PRUNE_KINDS
    run_id: str | None = None
    limit: int = 500
    allow_essential: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.cutoff, datetime) or self.cutoff.tzinfo is None:
            raise LifecycleError("cutoff must be a timezone-aware datetime")
        if not isinstance(self.kinds, tuple) or not 1 <= len(self.kinds) <= MAX_KINDS:
            raise LifecycleError(f"kinds must be a tuple of 1..{MAX_KINDS} artifact kinds")
        if any(not isinstance(k, str) or not KIND_RE.match(k) for k in self.kinds):
            raise LifecycleError(f"each kind must match {KIND_RE.pattern}")
        if len(set(self.kinds)) != len(self.kinds):
            raise LifecycleError("kinds must be unique")
        if type(self.allow_essential) is not bool:
            raise LifecycleError("allow_essential must be a boolean")
        if not self.allow_essential and set(self.kinds) & set(ESSENTIAL_KINDS):
            raise LifecycleError(
                f"{list(ESSENTIAL_KINDS)} back the trial detail view; pass allow_essential=True"
            )
        if self.run_id is not None and (not isinstance(self.run_id, str) or len(self.run_id) > 64):
            raise LifecycleError("run_id must be a string of at most 64 characters")
        _int(self.limit, "limit", 1, MAX_BATCH)

    def as_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["cutoff"] = self.cutoff.isoformat()
        out["kinds"] = sorted(self.kinds)
        return out


@dataclass(frozen=True)
class PrunePlan:
    policy: PrunePolicy
    candidates: tuple[dict[str, Any], ...]  # metadata only, never payload bytes
    total_bytes: int
    more: bool  # more eligible artifacts exist beyond ``policy.limit``
    digest: str


@dataclass(frozen=True)
class PruneResult:
    prune_id: int | None
    artifacts_pruned: int
    bytes_freed: int
    digest: str
    more: bool
    reason: str = field(default="")


def _check_cutoff(conn: Conn, policy: PrunePolicy) -> None:
    row = conn.execute("SELECT now() AS n").fetchone()
    assert row is not None
    if policy.cutoff > row["n"]:
        raise LifecycleError("cutoff must not be in the future (database clock)")


def _candidates(conn: Conn, policy: PrunePolicy, lock: bool) -> tuple[list[dict[str, Any]], bool]:
    """Oldest-first, per kind, each an index range scan of at most limit+1 rows."""
    merged: list[dict[str, Any]] = []
    if lock:  # the scan below may lock up to 2*(limit+1) rows; only the chosen ones are kept locked
        conn.execute("SAVEPOINT pg_prune_scan")
    for kind in sorted(policy.kinds):
        sql = (
            "SELECT trial_id, attempt_no, kind, size, sha256, created_at, run_id FROM artifacts"
            " WHERE kind=%s AND state='stored' AND created_at < %s"
        )
        params: list[Any] = [kind, policy.cutoff]
        if policy.run_id is not None:
            sql += " AND run_id=%s"
            params.append(policy.run_id)
        sql += " ORDER BY created_at, trial_id, attempt_no LIMIT %s"
        params.append(policy.limit + 1)
        if lock:
            sql += " FOR UPDATE SKIP LOCKED"
        merged += conn.execute(sql, params).fetchall()
    merged.sort(key=lambda r: (r["created_at"], r["trial_id"], r["attempt_no"], r["kind"]))
    chosen, more = merged[: policy.limit], len(merged) > policy.limit
    if lock:
        # Holding every scanned row until commit hid eligible artifacts from concurrent pruners
        # (SKIP LOCKED) and left them unpruned after a bounded number of rounds. Rolling back to the
        # savepoint releases those locks; re-lock exactly what will be pruned (a row a peer took in
        # between is skipped, never waited for).
        conn.execute("ROLLBACK TO SAVEPOINT pg_prune_scan")
        conn.execute("RELEASE SAVEPOINT pg_prune_scan")
        if chosen:
            got = {
                (r["trial_id"], r["attempt_no"], r["kind"])
                for r in conn.execute(
                    "SELECT a.trial_id, a.attempt_no, a.kind FROM artifacts a"
                    " JOIN unnest(%s::text[], %s::int[], %s::text[]) AS c(t, n, k)"
                    " ON a.trial_id=c.t AND a.attempt_no=c.n AND a.kind=c.k"
                    " WHERE a.state='stored' ORDER BY a.trial_id, a.attempt_no, a.kind"
                    " FOR UPDATE OF a SKIP LOCKED",
                    (
                        [r["trial_id"] for r in chosen],
                        [r["attempt_no"] for r in chosen],
                        [r["kind"] for r in chosen],
                    ),
                ).fetchall()
            }
            chosen = [r for r in chosen if (r["trial_id"], r["attempt_no"], r["kind"]) in got]
    return chosen, more


def _digest(policy: PrunePolicy, rows: list[dict[str, Any]]) -> str:
    body = {
        "policy": policy.as_json(),
        "rows": [[r["trial_id"], r["attempt_no"], r["kind"], r["sha256"], r["size"]] for r in rows],
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def plan_prune(conn: Conn, policy: PrunePolicy) -> PrunePlan:
    """Dry run: read-only, deterministic for a given database state, safe for any role."""
    _check_cutoff(conn, policy)
    rows, more = _candidates(conn, policy, lock=False)
    meta = tuple(
        {
            "trial_id": r["trial_id"],
            "attempt_no": r["attempt_no"],
            "kind": r["kind"],
            "size": r["size"],
            "sha256": r["sha256"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    )
    return PrunePlan(policy, meta, sum(r["size"] for r in rows), more, _digest(policy, rows))


def execute_prune(
    conn: Conn,
    actor: Actor,
    policy: PrunePolicy,
    reason: str,
    confirm_digest: str | None = None,
) -> PruneResult:
    """Explicitly remove payloads in one transaction (the caller's ``conn`` must commit).

    Rows stay: ``content`` becomes NULL, ``state`` 'pruned', hashes and sizes are untouched, and
    the audit row and one tombstone per artifact are appended. Pass ``confirm_digest`` from a
    preview to guarantee that exactly the previewed artifacts are pruned (else ``PlanChanged``)."""
    _require_write(actor)
    reason = _reason(reason)
    _check_cutoff(conn, policy)
    rows, more = _candidates(conn, policy, lock=True)  # SKIP LOCKED: never waits on writers
    digest = _digest(policy, rows)
    if confirm_digest is not None and confirm_digest != digest:
        raise PlanChanged("eligible artifacts differ from the previewed plan")
    if not rows:
        return PruneResult(None, 0, 0, digest, False, reason)
    freed = sum(r["size"] for r in rows)
    audit = conn.execute(
        "INSERT INTO artifact_prunes (actor, reason, policy, plan_digest, artifacts_pruned,"
        " bytes_freed) VALUES (%s,%s,%s::jsonb,%s,%s,%s) RETURNING prune_id",
        (actor.name, reason, json.dumps(policy.as_json()), digest, len(rows), freed),
    ).fetchone()
    assert audit is not None
    prune_id = int(audit["prune_id"])
    trials = [r["trial_id"] for r in rows]
    attempts = [r["attempt_no"] for r in rows]
    kinds = [r["kind"] for r in rows]
    conn.execute("SELECT set_config('pg.artifact_lifecycle', 'prune', true)")
    updated = conn.execute(
        "UPDATE artifacts a SET content=NULL, state='pruned'"
        " FROM unnest(%s::text[], %s::int[], %s::text[]) AS c(t, n, k)"
        " WHERE a.trial_id=c.t AND a.attempt_no=c.n AND a.kind=c.k AND a.state='stored'",
        (trials, attempts, kinds),
    )
    conn.execute("SELECT set_config('pg.artifact_lifecycle', '', true)")
    if updated.rowcount != len(rows):
        raise RuntimeError("prune lost rows it had locked")  # rolls the whole transaction back
    conn.execute(
        "INSERT INTO artifact_tombstones (trial_id, attempt_no, kind, state, reason, sha256, size,"
        " prune_id) SELECT a.trial_id, a.attempt_no, a.kind, 'pruned', %s, a.sha256, a.size, %s"
        " FROM artifacts a JOIN unnest(%s::text[], %s::int[], %s::text[]) AS c(t, n, k)"
        " ON a.trial_id=c.t AND a.attempt_no=c.n AND a.kind=c.k",
        (reason, prune_id, trials, attempts, kinds),
    )
    _release_usage(conn, rows)
    return PruneResult(prune_id, len(rows), freed, digest, more, reason)


def _release_usage(conn: Conn, rows: list[dict[str, Any]]) -> None:
    """Subtract freed bytes in the admission trigger's lock order: trials, runs, then total."""
    by_trial: dict[str, list[int]] = {}
    by_run: dict[str, list[int]] = {}
    for r in rows:
        for table, key in ((by_trial, r["trial_id"]), (by_run, r["run_id"])):
            acc = table.setdefault(key, [0, 0])
            acc[0] += r["size"]
            acc[1] += 1
    for scope, table in (("trial", by_trial), ("run", by_run)):
        keys = sorted(table)
        conn.execute(
            "SELECT 1 FROM artifact_usage WHERE scope=%s AND key=ANY(%s) ORDER BY key FOR UPDATE",
            (scope, keys),
        ).fetchall()
        conn.execute(
            "UPDATE artifact_usage u SET bytes=u.bytes-d.b, artifacts=u.artifacts-d.n"
            " FROM unnest(%s::text[], %s::bigint[], %s::bigint[]) AS d(k, b, n)"
            " WHERE u.scope=%s AND u.key=d.k",
            (keys, [table[k][0] for k in keys], [table[k][1] for k in keys], scope),
        )
    conn.execute(
        "UPDATE artifact_usage SET bytes=bytes-%s, artifacts=artifacts-%s"
        " WHERE scope='total' AND key='all'",
        (sum(r["size"] for r in rows), len(rows)),
    )


# -- reads ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ArtifactRead:
    trial_id: str
    attempt_no: int
    kind: str
    state: str  # stored | pruned | quota_dropped
    sha256: str
    size: int
    content: bytes | None
    reason: str | None  # tombstone reason when the payload is gone

    @property
    def essential(self) -> bool:
        return self.kind in ESSENTIAL_KINDS


def read_artifact(conn: Conn, trial_id: str, kind: str) -> ArtifactRead:
    """Latest attempt's artifact of ``kind``. Raises KeyError only when none was ever recorded;
    a pruned or quota-dropped one is returned with ``content=None`` (HTTP 410, not 404). Pure read:
    nothing is pruned, expired or rewritten here."""
    if not isinstance(kind, str) or not KIND_RE.match(kind):
        raise KeyError("artifact")
    row = conn.execute(
        "SELECT a.attempt_no, a.state, a.sha256, a.size, a.content, t.reason FROM artifacts a"
        " LEFT JOIN artifact_tombstones t USING (trial_id, attempt_no, kind)"
        " WHERE a.trial_id=%s AND a.kind=%s ORDER BY a.attempt_no DESC LIMIT 1",
        (trial_id, kind),
    ).fetchone()
    if row is None:
        raise KeyError("artifact")
    content = bytes(row["content"]) if row["content"] is not None else None
    if content is not None and (
        len(content) != row["size"] or hashlib.sha256(content).hexdigest() != row["sha256"]
    ):
        raise RuntimeError("stored artifact failed its integrity check")
    return ArtifactRead(
        trial_id,
        row["attempt_no"],
        kind,
        row["state"],
        row["sha256"],
        row["size"],
        content,
        row["reason"],
    )


def missing_evidence(conn: Conn, trial_id: str) -> list[dict[str, Any]]:
    """Artifacts of one trial whose payload is gone (quota-dropped or pruned), essential ones
    flagged, so a view can say "evidence missing" instead of silently showing nothing."""
    rows = conn.execute(
        "SELECT attempt_no, kind, state, reason, sha256, size FROM artifact_tombstones"
        " WHERE trial_id=%s ORDER BY attempt_no, kind LIMIT 100",
        (trial_id,),
    ).fetchall()
    return [{**r, "essential": r["kind"] in ESSENTIAL_KINDS} for r in rows]
