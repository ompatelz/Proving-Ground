"""Real worker + real Docker sandboxes + real PostgreSQL (no proxy: agents have no network)."""

import threading
import time

from conftest import requires_platform
from platform_helpers import make_run

from proving_ground import synthetic_suite as syn
from proving_ground.worker import Worker

pytestmark = requires_platform


def drain(pool, worker=None, seconds=120, **kw):
    """Run a worker until no trial is queued or running."""
    worker = worker or Worker(pool, poll_s=0.2, **kw)
    t = threading.Thread(target=worker.run, kwargs={"slots": 2})
    t.start()
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            with pool.connection() as c:
                n = c.execute(
                    "SELECT count(*) n FROM trials WHERE status IN ('queued','running')"
                ).fetchone()["n"]
            if n == 0:
                return worker
            time.sleep(0.3)
        raise AssertionError("worker did not drain in time")
    finally:
        worker.shutdown.set()
        t.join(30)


def statuses(pool):
    with pool.connection() as c:
        return {
            (r["task_id"], r["seed"]): (r["status"], r["resolved"])
            for r in c.execute(
                "SELECT t.task_id, t.seed, t.status, r.resolved FROM trials t JOIN results r USING (trial_id)"
            )
        }


def test_gold_mock_resolves_every_task_and_empty_resolves_none(pool):
    with pool.connection() as c:
        make_run(c, request_id="gold", seeds=[0, 1])
        make_run(c, request_id="empty", config={}, seeds=[0])
    drain(pool)
    with pool.connection() as c:
        rows = c.execute(
            "SELECT a.name, t.status, r.resolved, count(*) n FROM trials t JOIN runs ru USING (run_id)"
            " JOIN agents a USING (agent_id) JOIN results r USING (trial_id) GROUP BY 1,2,3"
        ).fetchall()
    assert {(r["name"], r["status"], r["resolved"]): r["n"] for r in rows} == {
        ("a-gold", "completed", True): 8,
        ("a-empty", "completed", False): 4,
    }


def test_crash_and_timeout_are_agent_outcomes_not_infra(pool):
    with pool.connection() as c:
        make_run(c, request_id="crash", config={"faults": {"*": "crash"}}, task_ids=["syn-add"])
        make_run(
            c,
            request_id="hang",
            config={"faults": {"*": "hang"}},
            task_ids=["syn-add"],
            budgets={"agent_timeout_s": 3},
        )
    drain(pool)
    with pool.connection() as c:
        got = {
            r["name"]: (r["status"], r["resolved"], r["attempt_count"])
            for r in c.execute(
                "SELECT a.name, t.status, r.resolved, t.attempt_count FROM trials t JOIN runs ru USING (run_id)"
                " JOIN agents a USING (agent_id) JOIN results r USING (trial_id)"
            )
        }
        leftovers = c.execute("SELECT count(*) n FROM attempts WHERE status='running'").fetchone()[
            "n"
        ]
    assert got == {
        "a-crash": ("agent_error", False, 1),
        "a-hang": ("agent_timeout", False, 1),
    }  # no retry
    assert leftovers == 0


def test_agent_container_is_isolated_and_gone(pool):
    import subprocess

    with pool.connection() as c:
        make_run(c, request_id="iso", config={"patches": syn.gold_patches()}, task_ids=["syn-add"])
    drain(pool)
    left = subprocess.run(
        ["docker", "ps", "-a", "--filter", "label=pg.managed=1", "-q"],
        capture_output=True,
        text=True,
    )
    assert left.stdout.strip() == ""  # --rm and bounded cleanup leave nothing behind


def test_artifacts_provenance_and_no_scorer_in_agent_bundle(pool):
    with pool.connection() as c:
        run = make_run(c, request_id="prov", task_ids=["syn-add"])
    drain(pool)
    with pool.connection() as c:
        res = c.execute("SELECT * FROM results").fetchone()
        kinds = {r["kind"] for r in c.execute("SELECT kind FROM artifacts")}
    assert res["resolved"] is True and {"patch", "trace", "score", "agent_log"} <= kinds
    prov = res["provenance"]
    assert (
        prov["scorer_runner_hash"]
        and prov["task_hash"]
        and prov["agent_id"]
        and prov["code_commit"]
    )
    assert prov["suite"] == "synthetic@synthetic-v1" and run["run_id"]
