"""Lease protocol against a real PostgreSQL: fencing, retry, idempotency, concurrency limits."""

import threading

import psycopg
import pytest
from conftest import requires_platform
from platform_helpers import make_run

from proving_ground import leases

pytestmark = requires_platform


def _claim(pool, worker="w1", lease=30):
    with pool.connection() as c:
        return leases.claim(c, worker, lease)


def _complete(pool, claim, status="completed", resolved=True):
    with pool.connection() as c:
        return leases.complete(
            c,
            claim["trial_id"],
            claim["attempt_no"],
            claim["token"],
            status,
            resolved,
            "ok",
            [],
            {"p": 1},
            {"patch": b"x"},
            5,
        )


def test_claim_complete_once(pool):
    with pool.connection() as c:
        make_run(c, seeds=[0], concurrency=1)
    claim = _claim(pool)
    assert claim and claim["attempt_no"] == 1 and _claim(pool, "w2") is None
    assert _complete(pool, claim) == "recorded"
    assert _complete(pool, claim) == "duplicate"  # same attempt re-delivered: idempotent
    with pool.connection() as c:
        n = c.execute("SELECT count(*) AS n FROM results").fetchone()["n"]
        a = c.execute("SELECT status FROM attempts").fetchall()
    assert n == 1 and [r["status"] for r in a] == ["finished"]


def test_expired_lease_is_fenced_and_retried(pool):
    with pool.connection() as c:
        make_run(c, seeds=[0], task_ids=["syn-add"], max_attempts=3)
    first = _claim(pool, "w1", lease=1)
    import time

    time.sleep(1.5)
    second = _claim(pool, "w2")  # claim() reaps first, so the expired lease is re-queued and taken
    assert second and second["attempt_no"] == 2 and second["token"] != first["token"]
    assert _complete(pool, second) == "recorded"
    with pytest.raises(
        leases.Fenced
    ):  # the zombie's late completion must not create a second result
        _complete(pool, first)
    with pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM results").fetchone()["n"] == 1
        statuses = [
            r["status"] for r in c.execute("SELECT status FROM attempts ORDER BY attempt_no")
        ]
        assert leases.heartbeat(c, first["trial_id"], first["token"], 30) == "fenced"
    assert statuses == ["lease_expired", "finished"]


def test_infra_attempts_exhaust_to_infra_error(pool):
    with pool.connection() as c:
        make_run(c, task_ids=["syn-add"], max_attempts=2)
    for n in (1, 2):
        claim = _claim(pool)
        assert claim["attempt_no"] == n
        with pool.connection() as c:
            leases.fail_attempt(
                c, claim["trial_id"], claim["attempt_no"], claim["token"], "docker down"
            )
    with pool.connection() as c:
        row = c.execute(
            "SELECT t.status, r.resolved FROM trials t JOIN results r USING (trial_id)"
        ).fetchone()
    assert row == {"status": "infra_error", "resolved": None}  # never counted as an agent failure
    assert _claim(pool) is None


def test_terminal_status_cannot_change(pool):
    with pool.connection() as c:
        make_run(c, task_ids=["syn-add"])
    claim = _claim(pool)
    _complete(pool, claim)
    with pytest.raises(psycopg.Error), pool.connection() as c:
        c.execute("UPDATE trials SET status='agent_error' WHERE trial_id=%s", (claim["trial_id"],))
    with pytest.raises(psycopg.Error), pool.connection() as c:
        c.execute("DELETE FROM results")


def test_concurrent_claims_never_double_assign_or_exceed_concurrency(pool):
    with pool.connection() as c:
        make_run(c, seeds=list(range(5)), concurrency=2)  # 4 tasks x 5 seeds = 20 trials
    got, lock = [], threading.Lock()

    def grab(i):
        claim = _claim(pool, f"w{i}")
        if claim:
            with lock:
                got.append(claim)

    threads = [threading.Thread(target=grab, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    # SKIP LOCKED may hand a claimer nothing while another holds the run row (documented
    # limitation), so the simultaneous round can yield fewer than 2; a quiet retry settles it.
    while len(got) < 2 and (claim := _claim(pool, "retry")):
        got.append(claim)
    assert len(got) == 2  # run concurrency=2: never more, however many claimers
    assert len({c["trial_id"] for c in got}) == 2


def test_cancel_queued_and_running(pool):
    with pool.connection() as c:
        run = make_run(c, seeds=[0, 1], concurrency=1, task_ids=["syn-add"])
    running = _claim(pool)
    with pool.connection() as c:
        assert leases.cancel_run(c, run["run_id"]) == 1  # the one queued trial
        assert leases.heartbeat(c, running["trial_id"], running["token"], 30) == "cancel"
    _complete(pool, running, status="cancelled", resolved=None)
    assert _claim(pool) is None
    with pool.connection() as c:
        counts = c.execute("SELECT status, count(*) n FROM trials GROUP BY status").fetchall()
    assert counts == [{"status": "cancelled", "n": 2}]


def test_expired_lease_cannot_be_revived_by_heartbeat(pool):
    import time

    with pool.connection() as c:
        make_run(c, task_ids=["syn-add"])
    claim = _claim(pool, lease=1)
    with pool.connection() as c:
        assert leases.heartbeat(c, claim["trial_id"], claim["token"], 1) == "ok"
    time.sleep(1.5)  # lease lapsed but nobody has reaped yet
    with pool.connection() as c:
        assert leases.heartbeat(c, claim["trial_id"], claim["token"], 30) == "fenced"
        assert leases.reap(c) == 1


def test_reaping_a_dead_workers_attempt_closes_its_budget(pool):
    import time

    from proving_ground import budget

    with pool.connection() as c:
        make_run(c, task_ids=["syn-add"])
    claim = _claim(pool, lease=1)
    with pool.connection() as c:
        token = budget.issue_credential(c, claim["trial_id"], 1, 600)
        assert isinstance(budget.reserve(c, token, 700, 50, "m", "h"), budget.Reservation)
    time.sleep(1.5)  # the worker and its proxy call died; only the lease timer remains
    with pool.connection() as c:
        assert leases.reap(c) == 1
        led = c.execute("SELECT * FROM trial_budgets").fetchone()
        run = c.execute("SELECT reserved_micro, spent_micro FROM runs").fetchone()
        status = c.execute("SELECT status FROM proxy_calls").fetchone()["status"]
        assert budget.authenticate(c, token) is None  # credential revoked with the attempt
    assert (led["reserved_micro"], led["spent_micro"]) == (0, 700)  # conservative, not forgiven
    assert (run["reserved_micro"], run["spent_micro"]) == (0, 700) and status == "charged_unsettled"
