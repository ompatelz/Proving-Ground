"""PostgreSQL work queue: leases, heartbeats, fencing, retry and one authoritative result.

Protocol (all clocks are the database's ``now()``, so worker clock skew is irrelevant):

* ``claim`` atomically moves one queued trial to ``running``, bumps ``attempt_count`` and issues a
  random ``lease_token``. That token is the fence: every later mutation (heartbeat, complete,
  fail) must present it and only the current holder's token matches.
* A worker that stops heartbeating loses the lease in ``reap``: the attempt is recorded as
  ``lease_expired`` and the trial is requeued (or terminally ``infra_error`` after
  ``max_attempts``). The old token no longer matches, so a late "zombie" completion is rejected.
* A heartbeat cannot revive an expired lease (it returns ``fenced`` even if ``reap`` has not run
  yet); ``complete`` is accepted from the current token holder until the trial is actually
  requeued, because finished work is valid and the token plus the results key prevent duplicates.
* ``results.trial_id`` is the primary key, so a trial has at most one authoritative result even
  under duplicate delivery; re-delivery of the *same* attempt's completion is idempotent.
"""

import hashlib
import secrets
from typing import Any

from psycopg.types.json import Jsonb

from proving_ground import budget
from proving_ground.db import Conn, emit

TERMINAL = (
    "completed",
    "agent_timeout",
    "agent_budget_exceeded",
    "agent_error",
    "scorer_error",
    "infra_error",
    "cancelled",
)
# Statuses that say something about agent quality; the rest are excluded from agent pass rates.
AGENT_SIDE = ("completed", "agent_timeout", "agent_budget_exceeded", "agent_error")


class Fenced(RuntimeError):
    """The caller no longer holds the lease for this trial."""


def claim(conn: Conn, worker_id: str, lease_s: int) -> dict[str, Any] | None:
    reap(conn)
    runs = conn.execute(
        "SELECT run_id, concurrency FROM runs r WHERE NOT cancel_requested AND EXISTS"
        " (SELECT 1 FROM trials t WHERE t.run_id=r.run_id AND t.status='queued')"
        " ORDER BY created_at FOR UPDATE OF r SKIP LOCKED"
    ).fetchall()
    for run in runs:
        # Counted after the run row lock, so concurrent claimers cannot exceed the run's limit.
        count = conn.execute(
            "SELECT count(*) AS n FROM trials WHERE run_id=%s AND status='running'",
            (run["run_id"],),
        ).fetchone()
        assert count is not None
        if count["n"] >= run["concurrency"]:
            continue
        trial = conn.execute(
            "SELECT trial_id FROM trials WHERE run_id=%s AND status='queued'"
            " ORDER BY queued_at, trial_id LIMIT 1 FOR UPDATE SKIP LOCKED",
            (run["run_id"],),
        ).fetchone()
        if trial is None:
            continue
        token = secrets.token_hex(16)
        row = conn.execute(
            "UPDATE trials SET status='running', attempt_count=attempt_count+1, lease_token=%s,"
            " worker_id=%s, lease_expires_at=now()+make_interval(secs => %s) WHERE trial_id=%s"
            " RETURNING trial_id, run_id, task_id, seed, attempt_count",
            (token, worker_id, lease_s, trial["trial_id"]),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO attempts (trial_id, attempt_no, worker_id) VALUES (%s,%s,%s)",
            (row["trial_id"], row["attempt_count"], worker_id),
        )
        emit(
            conn,
            row["run_id"],
            row["trial_id"],
            "attempt_started",
            attempt=row["attempt_count"],
            worker=worker_id,
        )
        ctx = conn.execute(
            "SELECT r.spec, r.timeout_s, r.max_attempts, r.agent_id, r.suite_id, r.suite_version,"
            " st.manifest, st.task_hash FROM runs r JOIN suite_tasks st ON st.suite_id=r.suite_id"
            " AND st.version=r.suite_version AND st.task_id=%s WHERE r.run_id=%s",
            (row["task_id"], row["run_id"]),
        ).fetchone()
        assert ctx is not None
        return {
            "trial_id": row["trial_id"],
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "seed": row["seed"],
            "attempt_no": row["attempt_count"],
            "token": token,
            "worker_id": worker_id,
            **ctx,
        }
    return None


def heartbeat(conn: Conn, trial_id: str, token: str, lease_s: int) -> str:
    """Return 'ok', 'cancel' (stop work and report cancelled) or 'fenced' (stop, discard)."""
    row = conn.execute(
        "UPDATE trials SET lease_expires_at=now()+make_interval(secs => %s) WHERE trial_id=%s"
        " AND status='running' AND lease_token=%s AND lease_expires_at > now() RETURNING run_id",
        (lease_s, trial_id, token),
    ).fetchone()
    if row is None:
        return "fenced"
    cancel = conn.execute(
        "SELECT cancel_requested FROM runs WHERE run_id=%s", (row["run_id"],)
    ).fetchone()
    return "cancel" if cancel and cancel["cancel_requested"] else "ok"


def _terminal(
    conn: Conn,
    trial: dict[str, Any],
    attempt_no: int,
    status: str,
    resolved: bool | None,
    detail: str,
    cases: Any = (),
    ledger: dict[str, int] | None = None,
    provenance: dict[str, Any] | None = None,
    duration_ms: int = 0,
) -> None:
    ledger = (
        ledger
        or conn.execute(
            "SELECT spent_micro AS cost, tokens_in, tokens_out FROM trial_budgets WHERE trial_id=%s",
            (trial["trial_id"],),
        ).fetchone()
        or {"cost": 0, "tokens_in": 0, "tokens_out": 0}
    )
    conn.execute(
        "INSERT INTO results (trial_id, attempt_no, status, resolved, cases, detail, cost_micro,"
        " tokens_in, tokens_out, duration_ms, provenance) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            trial["trial_id"],
            attempt_no,
            status,
            resolved,
            Jsonb(list(cases)),
            detail[:2000],
            ledger["cost"],
            ledger["tokens_in"],
            ledger["tokens_out"],
            duration_ms,
            Jsonb(provenance or {}),
        ),
    )
    conn.execute(
        "UPDATE trials SET status=%s, lease_token=NULL, lease_expires_at=NULL WHERE trial_id=%s",
        (status, trial["trial_id"]),
    )
    emit(
        conn, trial["run_id"], trial["trial_id"], "trial_finished", status=status, resolved=resolved
    )


def complete(
    conn: Conn,
    trial_id: str,
    attempt_no: int,
    token: str,
    status: str,
    resolved: bool | None,
    detail: str,
    cases: Any,
    provenance: dict[str, Any],
    artifacts: dict[str, bytes],
    duration_ms: int,
) -> str:
    """Fenced, idempotent completion. Returns 'recorded' or 'duplicate'; raises Fenced."""
    if status not in TERMINAL or status == "infra_error":
        raise ValueError(f"not a completable status: {status}")
    trial = conn.execute(
        "SELECT * FROM trials WHERE trial_id=%s FOR UPDATE", (trial_id,)
    ).fetchone()
    if trial is None:
        raise Fenced("unknown trial")
    if trial["status"] not in ("queued", "running"):
        prior = conn.execute(
            "SELECT attempt_no FROM results WHERE trial_id=%s", (trial_id,)
        ).fetchone()
        if prior and prior["attempt_no"] == attempt_no:
            return "duplicate"
        raise Fenced("trial already has an authoritative result from another attempt")
    if (
        trial["status"] != "running"
        or trial["lease_token"] != token
        or trial["attempt_count"] != attempt_no
    ):
        raise Fenced("lease lost")
    for kind, content in artifacts.items():
        conn.execute(
            "INSERT INTO artifacts VALUES (%s,%s,%s,%s,%s,%s)",
            (
                trial_id,
                attempt_no,
                kind,
                hashlib.sha256(content).hexdigest(),
                len(content),
                content,
            ),
        )
    conn.execute(
        "UPDATE attempts SET status='finished', ended_at=now(), detail=%s"
        " WHERE trial_id=%s AND attempt_no=%s",
        (detail[:500], trial_id, attempt_no),
    )
    _terminal(
        conn,
        trial,
        attempt_no,
        status,
        resolved,
        detail,
        cases,
        provenance=provenance,
        duration_ms=duration_ms,
    )
    return "recorded"


def _retire(conn: Conn, trial: dict[str, Any], attempt_status: str, detail: str) -> None:
    """End the current attempt without an agent outcome; requeue or give up.

    Also revokes the attempt's proxy credentials and conservatively charges any reservation its
    (possibly dead) proxy call left open, so a lost worker can never strand budget."""
    budget.close_attempt(conn, trial["trial_id"], trial["attempt_count"])
    conn.execute(
        "UPDATE attempts SET status=%s, ended_at=now(), detail=%s WHERE trial_id=%s AND attempt_no=%s",
        (attempt_status, detail[:500], trial["trial_id"], trial["attempt_count"]),
    )
    run = conn.execute(
        "SELECT max_attempts, cancel_requested FROM runs WHERE run_id=%s", (trial["run_id"],)
    ).fetchone()
    assert run is not None
    if run["cancel_requested"]:
        _terminal(conn, trial, trial["attempt_count"], "cancelled", None, "cancelled before retry")
    elif trial["attempt_count"] >= run["max_attempts"]:
        _terminal(
            conn,
            trial,
            trial["attempt_count"],
            "infra_error",
            None,
            f"exhausted {run['max_attempts']} attempts; last: {detail}",
        )
    else:
        conn.execute(
            "UPDATE trials SET status='queued', lease_token=NULL, lease_expires_at=NULL,"
            " worker_id=NULL, queued_at=now() WHERE trial_id=%s",
            (trial["trial_id"],),
        )
        emit(
            conn,
            trial["run_id"],
            trial["trial_id"],
            "attempt_retry",
            attempt=trial["attempt_count"],
            reason=attempt_status,
        )


def fail_attempt(conn: Conn, trial_id: str, attempt_no: int, token: str, detail: str) -> None:
    """Fenced report of a retryable infrastructure failure."""
    trial = conn.execute(
        "SELECT * FROM trials WHERE trial_id=%s FOR UPDATE", (trial_id,)
    ).fetchone()
    if (
        trial is None
        or trial["status"] != "running"
        or trial["lease_token"] != token
        or trial["attempt_count"] != attempt_no
    ):
        raise Fenced("lease lost")
    _retire(conn, trial, "infra_error", detail)


def reap(conn: Conn) -> int:
    """Expire overdue leases. Safe to call concurrently from any worker."""
    rows = conn.execute(
        "SELECT * FROM trials WHERE status='running' AND lease_expires_at < now()"
        " FOR UPDATE SKIP LOCKED"
    ).fetchall()
    for trial in rows:
        _retire(conn, trial, "lease_expired", "worker stopped heartbeating")
    return len(rows)


def cancel_run(conn: Conn, run_id: str) -> int:
    """Cancel queued trials now; running ones are told to stop via heartbeat. Idempotent."""
    if conn.execute("SELECT 1 FROM runs WHERE run_id=%s FOR UPDATE", (run_id,)).fetchone() is None:
        raise KeyError("run")
    conn.execute("UPDATE runs SET cancel_requested=true WHERE run_id=%s", (run_id,))
    queued = conn.execute(
        "SELECT * FROM trials WHERE run_id=%s AND status='queued' FOR UPDATE", (run_id,)
    ).fetchall()
    for trial in queued:
        _terminal(conn, trial, trial["attempt_count"], "cancelled", None, "cancelled while queued")
    emit(conn, run_id, None, "run_cancel_requested", queued_cancelled=len(queued))
    return len(queued)
