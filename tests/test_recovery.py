"""Stop/restart, worker kill, cancellation: real subprocess workers, containers and PostgreSQL."""

import os
import subprocess
import sys
import threading
import time

from conftest import requires_platform
from platform_helpers import make_run
from test_worker import drain

from proving_ground import leases
from proving_ground.worker import Worker

pytestmark = requires_platform


def _wait(pool, sql, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with pool.connection() as c:
            row = c.execute(sql).fetchone()
        if row and row["n"]:
            return
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for: {sql}")


def _managed(pool):
    from proving_ground import sandbox
    from proving_ground.db import deployment_id

    with pool.connection() as c:
        dep = deployment_id(c)
    return sandbox.list_managed_containers(dep)


def test_killed_worker_mid_trial_is_recovered_with_one_authoritative_result(pool, db_url):
    with pool.connection() as c:
        make_run(
            c,
            request_id="kill",
            config={
                "faults": {"1": "hang"},
                "patches": __import__(
                    "proving_ground.synthetic_suite", fromlist=["x"]
                ).gold_patches(),
            },
            task_ids=["syn-add"],
        )
    env = {**os.environ, "PG_DATABASE_URL": db_url}
    cmd = [sys.executable, "-m", "proving_ground.cli", "worker", "--lease-seconds", "3"]
    first = subprocess.Popen(cmd, env=env, stderr=subprocess.DEVNULL)
    try:
        _wait(pool, "SELECT count(*) n FROM attempts WHERE status='running'")
        _wait_container = time.monotonic() + 60
        while not _managed(pool) and time.monotonic() < _wait_container:
            time.sleep(0.3)
        assert _managed(pool), "agent container should be running when the worker dies"
        first.kill()  # hard kill: no cleanup, container and lease are orphaned
        first.wait()
    finally:
        first.kill()
    assert _managed(pool), (
        "orphaned container survives the worker (this is what recovery must handle)"
    )
    second = subprocess.Popen(cmd, env=env, stderr=subprocess.DEVNULL)
    try:
        _wait(pool, "SELECT count(*) n FROM trials WHERE status='completed'", 120)
        end = time.monotonic() + 40
        while _managed(pool) and time.monotonic() < end:  # periodic sweep removes the orphan
            time.sleep(1)
    finally:
        second.kill()
        second.wait()
    with pool.connection() as c:
        attempts = [
            (r["attempt_no"], r["status"])
            for r in c.execute("SELECT * FROM attempts ORDER BY attempt_no")
        ]
        results = c.execute("SELECT status, resolved, attempt_no FROM results").fetchall()
    assert attempts == [(1, "lease_expired"), (2, "finished")]
    assert results == [{"status": "completed", "resolved": True, "attempt_no": 2}]
    assert _managed(pool) == []


def test_graceful_shutdown_requeues_and_restart_finishes(pool):
    with pool.connection() as c:
        make_run(c, request_id="stop", config={"faults": {"1": "hang"}}, task_ids=["syn-add"])
    worker = Worker(pool, poll_s=0.2, lease_s=3)
    thread = threading.Thread(target=worker.run)
    thread.start()
    _wait(pool, "SELECT count(*) n FROM attempts WHERE status='running'")
    time.sleep(2)  # let the heartbeat thread observe the shutdown flag
    worker.shutdown.set()
    thread.join(60)
    with pool.connection() as c:
        row = c.execute(
            "SELECT t.status, a.status AS astatus, a.detail FROM trials t JOIN attempts a USING (trial_id)"
        ).fetchone()
    assert row == {"status": "queued", "astatus": "infra_error", "detail": "worker shutdown"}
    drain(pool, lease_s=3)  # restart: attempt 2 has no fault
    with pool.connection() as c:
        assert c.execute("SELECT status FROM trials").fetchone()["status"] == "completed"
        assert c.execute("SELECT count(*) n FROM results").fetchone()["n"] == 1
    assert _managed(pool) == []


def test_cancel_stops_running_agent_and_queued_trials(pool):
    with pool.connection() as c:
        run = make_run(
            c,
            request_id="cancel",
            config={"faults": {"*": "hang"}},
            seeds=[0, 1],
            task_ids=["syn-add"],
            concurrency=1,
        )
    worker = Worker(pool, poll_s=0.2, lease_s=3)
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        _wait(pool, "SELECT count(*) n FROM attempts WHERE status='running'")
        with pool.connection() as c:
            leases.cancel_run(c, run["run_id"])
        _wait(pool, "SELECT (count(*) = 2) AS n FROM trials WHERE status='cancelled'", 60)
    finally:
        worker.shutdown.set()
        thread.join(60)
    with pool.connection() as c:
        statuses = {r["status"] for r in c.execute("SELECT status FROM results")}
        view = c.execute("SELECT count(*) n FROM attempts WHERE status='running'").fetchone()["n"]
    assert statuses == {"cancelled"} and view == 0 and _managed(pool) == []
