"""Artifact lifecycle against a real PostgreSQL: quota races, retention, tombstones, readers."""

import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from conftest import requires_platform
from platform_helpers import make_run

from proving_ground import artifact_lifecycle as al
from proving_ground import leases
from proving_ground.db import make_pool, migrate

pytestmark = requires_platform
WRITER = al.Actor("tester", can_write=True)
MARK = b"SECRET-PAYLOAD-MARKER"


def _run(pool, n, rid="r1", **kw):
    with pool.connection() as c:
        make_run(
            c, request_id=rid, seeds=list(range(n)), task_ids=["syn-add"], concurrency=64, **kw
        )


def _finish(pool, artifacts):
    for _ in range(200):  # claim() skips a run another claimer holds, so contention can return None
        with pool.connection() as c:
            claim = leases.claim(c, "w", 60)
        if claim:
            break
        time.sleep(0.02)
    assert claim is not None
    with pool.connection() as c:
        leases.complete(
            c, claim["trial_id"], claim["attempt_no"], claim["token"], "completed", True, "ok",
            [], {"p": 1}, artifacts, 5,
        )  # fmt: skip
    return claim


def _db_now(pool):
    with pool.connection() as c:
        return c.execute("SELECT now() AS n").fetchone()["n"]


def _count(pool, sql, *args):
    with pool.connection() as c:
        return c.execute(sql, args).fetchone()["n"]


def test_immutability_guard_and_unchanged_insert_path(pool):
    _run(pool, 1)
    claim = _finish(pool, {"agent_log": b"hello", "patch": b"[]"})
    for sql in (
        "DELETE FROM artifacts",
        "UPDATE artifacts SET content=NULL, state='pruned'",  # right shape, flag not set
        "UPDATE artifacts SET size=1",
        "UPDATE artifact_quota_policy SET max_artifact_bytes=1",
    ):
        with pool.connection() as c, pytest.raises(psycopg.errors.RaiseException):
            c.execute(sql)
    # even with the flag, only the exact stored->pruned transition is accepted
    with pool.connection() as c:
        c.execute("SELECT set_config('pg.artifact_lifecycle','prune',true)")
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("UPDATE artifacts SET sha256='x', content=NULL, state='pruned'")
    with pool.connection() as c:
        c.execute("SELECT set_config('pg.artifact_lifecycle','prune',true)")
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("DELETE FROM artifacts")
    with pool.connection() as c:
        got = al.read_artifact(c, claim["trial_id"], "agent_log")
        assert got.state == "stored" and got.content == b"hello"
        assert al.usage_drift(c, claim["run_id"]) == 0


def test_admission_rejects_inconsistent_hash_or_size(pool):
    _run(pool, 1)
    with pool.connection() as c:
        claim = leases.claim(c, "w", 60)
    with pool.connection() as c, pytest.raises(psycopg.errors.RaiseException):
        c.execute(
            "INSERT INTO artifacts VALUES (%s,1,'agent_log',%s,5,%s)",
            (claim["trial_id"], "0" * 64, b"hello"),
        )


def test_quota_policy_is_strict_authorized_and_append_only(pool):
    for bad in (
        dict(max_artifact_bytes=0, max_trial_bytes=1, max_run_bytes=1, max_total_bytes=1),
        dict(max_artifact_bytes=5, max_trial_bytes=4, max_run_bytes=9, max_total_bytes=9),
        dict(max_artifact_bytes=True, max_trial_bytes=4, max_run_bytes=9, max_total_bytes=9),
        dict(max_artifact_bytes=1.5, max_trial_bytes=4, max_run_bytes=9, max_total_bytes=9),
        dict(max_artifact_bytes=1, max_trial_bytes=2, max_run_bytes=3, max_total_bytes=2**41),
        dict(max_artifact_bytes=2**30, max_trial_bytes=2**30, max_run_bytes=2**30, max_total_bytes=2**30),
    ):  # fmt: skip
        with pytest.raises(al.LifecycleError):
            al.QuotaPolicy(**bad)
    good = al.QuotaPolicy(100, 200, 300, 400)
    with pool.connection() as c:
        with pytest.raises(al.NotAuthorized):
            al.set_quota_policy(c, al.Actor("reader"), good)
        with pytest.raises(al.NotAuthorized):
            al.set_quota_policy(c, "write", good)  # type: ignore[arg-type]
        with pytest.raises(al.LifecycleError):
            al.set_quota_policy(c, al.Actor("bad name!", True), good)
        first_id, _ = al.get_quota_policy(c)
        new_id = al.set_quota_policy(c, WRITER, good)
    with pool.connection() as c:
        assert new_id > first_id and al.get_quota_policy(c) == (new_id, good)


def test_over_quota_artifacts_degrade_without_failing_the_result(pool):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(1000, 1500, 10_000, 100_000))
    _run(pool, 1)
    big = MARK + b"x" * 2000
    claim = _finish(pool, {"agent_log": big, "trace": b"t" * 800, "score": big, "patch": big})
    assert _count(pool, "SELECT count(*) n FROM results") == 1  # completion is never refused
    with pool.connection() as c:
        log = al.read_artifact(c, claim["trial_id"], "agent_log")
        trace = al.read_artifact(c, claim["trial_id"], "trace")
        score = al.read_artifact(c, claim["trial_id"], "score")
        assert (log.state, log.content, log.size) == ("quota_dropped", None, len(big))
        assert (
            log.sha256 == hashlib.sha256(big).hexdigest() and log.reason == "quota:artifact_bytes"
        )
        assert trace.state == "stored" and trace.content == b"t" * 800
        # essential evidence obeys the same hard limit and its loss is explicit, never silent
        assert (score.state, score.content, score.reason) == (
            "quota_dropped",
            None,
            "quota:artifact_bytes",
        )
        assert (
            score.essential and al.missing_evidence(c, claim["trial_id"])[0]["essential"] is False
        )
        events = c.execute(
            "SELECT payload FROM events WHERE kind='artifact_quota_dropped' ORDER BY event_id"
        ).fetchall()
        assert {(e["payload"]["kind"], e["payload"]["essential"]) for e in events} == {("agent_log", False), ("score", True), ("patch", True)}  # fmt: skip
        assert al.usage(c, trial_id=claim["trial_id"])["trial"]["bytes"] == 800
        assert al.usage_drift(c, claim["run_id"]) == 0


def test_quota_races_never_exceed_trial_run_or_total(pool):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(3000, 6000, 12_000, 18_000))
    _run(pool, 6, "ra")
    _run(pool, 6, "rb")
    barrier, errors = threading.Barrier(12), []

    def worker():
        try:
            barrier.wait()
            _finish(pool, {"agent_log": b"a" * 3000, "trace": b"b" * 3000, "agent_x": b"c" * 3000})
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(12)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert not errors and not any(t.is_alive() for t in threads)
    assert _count(pool, "SELECT count(*) n FROM results") == 12
    with pool.connection() as c:
        total = al.usage(c)["total"]["bytes"]
        per_run = {r["run_id"]: r["n"] for r in c.execute(
            "SELECT run_id, sum(size)::bigint n FROM artifacts WHERE state='stored' GROUP BY run_id")}  # fmt: skip
        per_trial = [r["n"] for r in c.execute(
            "SELECT sum(size)::bigint n FROM artifacts WHERE state='stored' GROUP BY trial_id")]  # fmt: skip
        stored = c.execute("SELECT count(*) n FROM artifacts WHERE state='stored'").fetchone()["n"]
        dropped = c.execute(
            "SELECT count(*) n FROM artifacts WHERE state='quota_dropped'"
        ).fetchone()["n"]
        tombs = c.execute(
            "SELECT count(*) n FROM artifact_tombstones WHERE state='quota_dropped'"
        ).fetchone()["n"]
        assert all(v <= 12_000 for v in per_run.values()) and max(per_trial) <= 6000  # fmt: skip
        assert total <= 18_000 and total == 3000 * stored
        assert stored + dropped == 36 and tombs == dropped and dropped > 0
        for rid in per_run:
            assert al.usage_drift(c, rid) == 0


def _seed_two_batches(pool, n_each=3):
    _run(pool, 2 * n_each)
    for _ in range(n_each):
        _finish(pool, {"agent_log": MARK + b"1", "trace": b"t1", "patch": b"[]", "score": b"{}"})
    time.sleep(0.05)
    cutoff = _db_now(pool)
    time.sleep(0.05)
    for _ in range(n_each):
        _finish(pool, {"agent_log": MARK + b"2", "trace": b"t2", "patch": b"[]", "score": b"{}"})
    return cutoff


def test_policy_validation_is_strict():
    ok = datetime.now(UTC)
    for kw in (
        dict(cutoff=datetime.now()),  # naive
        dict(cutoff="2026-01-01"),
        dict(cutoff=ok, kinds=()),
        dict(cutoff=ok, kinds=["agent_log"]),  # list, not tuple
        dict(cutoff=ok, kinds=("Agent-Log",)),
        dict(cutoff=ok, kinds=("trace", "trace")),
        dict(cutoff=ok, kinds=("patch",)),  # essential without opt-in
        dict(cutoff=ok, limit=0),
        dict(cutoff=ok, limit=10**9),
        dict(cutoff=ok, limit=True),
        dict(cutoff=ok, limit=1.5),
        dict(cutoff=ok, run_id=7),
    ):
        with pytest.raises(al.LifecycleError):
            al.PrunePolicy(**kw)
    al.PrunePolicy(ok, kinds=("patch",), allow_essential=True)


def test_dry_run_is_read_only_deterministic_and_cutoff_exact(pool):
    cutoff = _seed_two_batches(pool)
    policy = al.PrunePolicy(cutoff, limit=100)
    with pool.connection() as c:
        before = c.execute(
            "SELECT count(*) n, sum(size) s FROM artifacts WHERE state='stored'"
        ).fetchone()
        plan, again = al.plan_prune(c, policy), al.plan_prune(c, policy)
    assert plan == again and plan.digest == again.digest
    assert len(plan.candidates) == 6 and not plan.more  # 3 old trials x (agent_log, trace)
    assert {x["kind"] for x in plan.candidates} == {"agent_log", "trace"}
    assert all(datetime.fromisoformat(x["created_at"]) < cutoff for x in plan.candidates)
    assert MARK.decode() not in json.dumps(plan.candidates)  # metadata only, never payload
    assert plan.total_bytes == sum(x["size"] for x in plan.candidates)
    with pool.connection() as c:
        after = c.execute(
            "SELECT count(*) n, sum(size) s FROM artifacts WHERE state='stored'"
        ).fetchone()
        assert before == after
        assert c.execute("SELECT count(*) n FROM artifact_prunes").fetchone()["n"] == 0
        with pytest.raises(al.LifecycleError):  # future cutoff would sweep everything
            al.plan_prune(c, al.PrunePolicy(datetime.now(UTC) + timedelta(days=1)))
        limited = al.plan_prune(c, al.PrunePolicy(cutoff, limit=4))
    assert len(limited.candidates) == 4 and limited.more
    assert limited.candidates == plan.candidates[:4]  # oldest first, stable order


def test_execute_prunes_payload_keeps_evidence_and_audits(pool):
    cutoff = _seed_two_batches(pool)
    policy = al.PrunePolicy(cutoff, limit=100)
    with pool.connection() as c:
        plan = al.plan_prune(c, policy)
        results_before = c.execute("SELECT * FROM results ORDER BY trial_id").fetchall()
        runs_before = c.execute("SELECT * FROM trials ORDER BY trial_id").fetchall()
        run_id = c.execute("SELECT run_id FROM trials LIMIT 1").fetchone()["run_id"]
        usage_before = al.usage(c, run_id=run_id)
        with pytest.raises(al.NotAuthorized):
            al.execute_prune(c, al.Actor("reader"), policy, "nope")
        with pytest.raises(al.LifecycleError):
            al.execute_prune(c, WRITER, policy, "leaked sk-abcdefghijklmnop key")
        with pytest.raises(al.PlanChanged):
            al.execute_prune(c, WRITER, policy, "x", confirm_digest="0" * 64)
    with pool.connection() as c:
        assert (
            c.execute("SELECT count(*) n FROM artifacts WHERE state='pruned'").fetchone()["n"] == 0
        )
        res = al.execute_prune(c, WRITER, policy, "retention test", plan.digest)
    assert (res.artifacts_pruned, res.bytes_freed) == (6, plan.total_bytes) and res.prune_id
    with pool.connection() as c:
        assert c.execute("SELECT * FROM results ORDER BY trial_id").fetchall() == results_before
        assert c.execute("SELECT * FROM trials ORDER BY trial_id").fetchall() == runs_before
        rows = c.execute("SELECT * FROM artifacts WHERE state='pruned'").fetchall()
        assert len(rows) == 6 and all(r["content"] is None for r in rows)
        assert (
            c.execute("SELECT count(*) n FROM artifacts").fetchone()["n"] == 24
        )  # nothing deleted
        stored = {(r["kind"]) for r in c.execute("SELECT kind FROM artifacts WHERE state='stored' AND created_at < %s", (cutoff,))}  # fmt: skip
        assert stored == {"patch", "score"}  # essential kinds untouched
        tomb = c.execute(
            "SELECT * FROM artifact_tombstones WHERE prune_id=%s", (res.prune_id,)
        ).fetchall()
        assert len(tomb) == 6 and {t["reason"] for t in tomb} == {"retention test"}
        by = {(r["trial_id"], r["attempt_no"], r["kind"]): r for r in rows}
        assert all(by[(t["trial_id"], t["attempt_no"], t["kind"])]["sha256"] == t["sha256"] for t in tomb)  # fmt: skip
        audit = c.execute("SELECT * FROM artifact_prunes").fetchall()
        assert len(audit) == 1 and audit[0]["actor"] == "tester" and audit[0]["plan_digest"] == plan.digest  # fmt: skip
        trial = rows[0]["trial_id"]
        got = al.read_artifact(c, trial, rows[0]["kind"])
        assert got.state == "pruned" and got.content is None and got.reason == "retention test"
        assert got.sha256 == rows[0]["sha256"]
        usage_after = al.usage(c, run_id=run_id)
        assert usage_after["run"]["bytes"] == usage_before["run"]["bytes"] - sum(
            r["size"] for r in rows if r["run_id"] == run_id
        )
        assert al.usage_drift(c, run_id) == 0
        # nothing secret reached any audit surface
        dump = json.dumps([audit, tomb], default=str)
        assert MARK.decode() not in dump and "sk-" not in dump
        for sql in ("DELETE FROM artifact_tombstones", "UPDATE artifact_prunes SET reason='x'"):
            with pytest.raises(psycopg.errors.RaiseException):
                with c.transaction():
                    c.execute(sql)
        # idempotent: a second execution finds nothing and writes no new audit row
        again = al.execute_prune(c, WRITER, policy, "retention test")
    assert again.artifacts_pruned == 0 and again.prune_id is None
    assert _count(pool, "SELECT count(*) n FROM artifact_prunes") == 1


def test_batches_drain_in_order_and_run_scope_is_respected(pool):
    cutoff = _seed_two_batches(pool, 4)
    with pool.connection() as c:
        run_id = c.execute("SELECT run_id FROM trials LIMIT 1").fetchone()["run_id"]
        with pytest.raises(al.PlanChanged):  # digest of an unrelated scope never matches
            al.execute_prune(c, WRITER, al.PrunePolicy(cutoff, run_id="nope"), "x", "f" * 64)
        assert al.execute_prune(c, WRITER, al.PrunePolicy(cutoff, run_id="nope"), "x").artifacts_pruned == 0  # fmt: skip
    policy = al.PrunePolicy(cutoff, limit=3, run_id=run_id)
    done = []
    for _ in range(10):
        with pool.connection() as c:
            res = al.execute_prune(c, WRITER, policy, "batch")
        done.append(res.artifacts_pruned)
        if not res.more:
            break
    assert sum(done) == 8 and max(done) <= 3
    assert _count(pool, "SELECT count(*) n FROM artifacts WHERE state='stored' AND kind IN ('agent_log','trace') AND created_at < now()") == 8  # newer batch kept  # fmt: skip


def test_concurrent_readers_pruners_and_writers_stay_consistent(pool):
    cutoff = _seed_two_batches(pool, 4)
    with pool.connection() as c:
        trials = [r["trial_id"] for r in c.execute("SELECT trial_id FROM results")]
    stop, bad = threading.Event(), []

    def reader():
        while not stop.is_set():
            for t in trials:
                try:
                    with pool.connection() as c:
                        got = al.read_artifact(c, t, "agent_log")
                    if (got.state == "stored") != (got.content is not None):
                        bad.append(("torn", t, got.state))
                    if got.content is not None and hashlib.sha256(got.content).hexdigest() != got.sha256:  # fmt: skip
                        bad.append(("hash", t))
                except Exception as exc:  # noqa: BLE001
                    bad.append(repr(exc))

    errors = []

    def pruner(name):
        try:
            for _ in range(3):
                with pool.connection() as c:
                    al.execute_prune(c, al.Actor(name, True), al.PrunePolicy(cutoff, limit=2), f"p-{name}")  # fmt: skip
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    readers = [threading.Thread(target=reader) for _ in range(3)]
    pruners = [threading.Thread(target=pruner, args=(f"p{i}",)) for i in range(3)]
    [t.start() for t in readers + pruners]
    [t.join(60) for t in pruners]
    stop.set()
    [t.join(30) for t in readers]
    assert not errors and not bad and not any(t.is_alive() for t in readers + pruners)
    with pool.connection() as c:
        run_id = c.execute("SELECT run_id FROM trials LIMIT 1").fetchone()["run_id"]
        assert (
            c.execute("SELECT count(*) n FROM artifacts WHERE state='pruned'").fetchone()["n"] == 8
        )
        # SKIP LOCKED means no artifact was pruned twice: audit totals equal the real count
        assert c.execute("SELECT sum(artifacts_pruned) n FROM artifact_prunes").fetchone()["n"] == 8
        assert c.execute("SELECT count(*) n FROM artifact_tombstones WHERE state='pruned'").fetchone()["n"] == 8  # fmt: skip
        assert al.usage_drift(c, run_id) == 0


def test_prune_does_not_deadlock_with_completions_and_policy_changes(pool):
    _run(pool, 12)
    for _ in range(4):
        _finish(pool, {"agent_log": b"a" * 100, "trace": b"b" * 100})
    time.sleep(0.05)
    cutoff = _db_now(pool)
    time.sleep(0.05)
    errors = []

    def finisher():
        try:
            for _ in range(4):
                _finish(pool, {"agent_log": b"a" * 100, "trace": b"b" * 100})
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def pruner():
        try:
            for _ in range(5):
                with pool.connection() as c:
                    al.execute_prune(c, WRITER, al.PrunePolicy(cutoff, limit=3), "race")
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def policy_changer():
        try:
            for i in range(5):
                with pool.connection() as c:
                    al.set_quota_policy(c, WRITER, al.QuotaPolicy(1000 + i, 5000, 50_000, 500_000))
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    ts = [threading.Thread(target=f) for f in (finisher, finisher, pruner, pruner, policy_changer)]
    [t.start() for t in ts]
    [t.join(90) for t in ts]
    assert not any(t.is_alive() for t in ts) and not errors
    with pool.connection() as c:
        run_id = c.execute("SELECT run_id FROM trials LIMIT 1").fetchone()["run_id"]
        assert al.usage_drift(c, run_id) == 0
    assert _count(pool, "SELECT count(*) n FROM results") == 12


def test_migration_backfills_existing_artifacts(db_url, pg_admin_url):
    """Upgrade path: artifacts written under migrations <= 0003 get run_id, created_at and usage."""
    name = "t_up_" + db_url.rsplit("_", 1)[-1]
    with psycopg.connect(pg_admin_url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    url = pg_admin_url.rsplit("/", 1)[0] + "/" + name
    from importlib import resources

    old = sorted(
        (f for f in resources.files("proving_ground.migrations").iterdir() if f.name.endswith(".sql") and not f.name.startswith("0010")),
        key=lambda f: f.name,
    )  # fmt: skip
    with psycopg.connect(url, autocommit=True) as raw:
        raw.execute("CREATE TABLE schema_migrations (version int PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")  # fmt: skip
        for f in old:
            sql = f.read_text(encoding="utf-8")
            raw.execute(sql)
            raw.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s,%s)", (int(f.name.split("_")[0]), hashlib.sha256(sql.encode()).hexdigest()))  # fmt: skip
    p = make_pool(url, max_size=4)
    try:
        _run(p, 2)
        c1 = _finish(p, {"agent_log": b"old-log", "patch": b"[]"})
        _finish(p, {"agent_log": b"old-log-2"})
        assert migrate(url) == [10]
        with p.connection() as c:
            rows = c.execute("SELECT run_id, state, created_at, content FROM artifacts").fetchall()
            assert len(rows) == 3 and all(r["state"] == "stored" and r["run_id"] == c1["run_id"] for r in rows)  # fmt: skip
            res_at = c.execute("SELECT created_at FROM results WHERE trial_id=%s", (c1["trial_id"],)).fetchone()["created_at"]  # fmt: skip
            got = c.execute("SELECT created_at FROM artifacts WHERE trial_id=%s LIMIT 1", (c1["trial_id"],)).fetchone()["created_at"]  # fmt: skip
            assert got == res_at
            assert al.usage(c, run_id=c1["run_id"])["run"] == {"bytes": 7 + 2 + 9, "artifacts": 3}
            assert al.usage_drift(c, c1["run_id"]) == 0
            assert al.get_quota_policy(c)[1].max_artifact_bytes == 1_000_000
    finally:
        p.close()
        with psycopg.connect(pg_admin_url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def _stored(c, where="true"):
    return c.execute(f"SELECT count(*) n, coalesce(sum(size),0)::bigint b FROM artifacts WHERE state='stored' AND {where}").fetchone()  # fmt: skip


def test_patch_and_score_alone_cannot_exceed_any_quota(pool):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(1000, 1500, 2500, 3500))
    _run(pool, 3, "ra")
    _run(pool, 3, "rb")
    one = _finish(pool, {"patch": b"p" * 1001, "score": b"s" * 1000})  # per-artifact, then trial
    with pool.connection() as c:
        assert al.read_artifact(c, one["trial_id"], "patch").reason == "quota:artifact_bytes"
        assert al.read_artifact(c, one["trial_id"], "score").state == "stored"
    two = _finish(pool, {"patch": b"p" * 1000, "score": b"s" * 1000})  # 1000 + 1000 > trial 1500
    with pool.connection() as c:
        assert al.read_artifact(c, two["trial_id"], "patch").state == "stored"
        assert al.read_artifact(c, two["trial_id"], "score").reason == "quota:trial_bytes"
    for _ in range(4):  # run 2500 and total 3500 with only essential kinds
        _finish(pool, {"patch": b"p" * 1000})
    with pool.connection() as c:
        assert _stored(c)["b"] <= 3500
        for rid in {r["run_id"] for r in c.execute("SELECT run_id FROM trials")}:
            assert _stored(c, f"run_id='{rid}'")["b"] <= 2500 and al.usage_drift(c, rid) == 0
        reasons = {r["reason"] for r in c.execute("SELECT reason FROM artifact_tombstones")}
        assert {"quota:artifact_bytes", "quota:trial_bytes", "quota:run_bytes", "quota:total_bytes"} <= reasons  # fmt: skip
        assert c.execute("SELECT count(*) n FROM results").fetchone()["n"] == 6  # nothing failed


def test_concurrent_essential_writes_respect_limits_and_counters_are_true(pool):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(1000, 2000, 5000, 7000))
    _run(pool, 6, "ra")
    _run(pool, 6, "rb")
    barrier, errors = threading.Barrier(12), []

    def worker():
        try:
            barrier.wait()
            _finish(pool, {"patch": b"p" * 1000, "score": b"s" * 1000})
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    ts = [threading.Thread(target=worker) for _ in range(12)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert not errors and not any(t.is_alive() for t in ts)
    with pool.connection() as c:
        total = _stored(c)
        assert total["b"] <= 7000 and al.usage(c)["total"] == {"bytes": total["b"], "artifacts": total["n"]}  # fmt: skip
        assert c.execute("SELECT count(*) n FROM results").fetchone()["n"] == 12
        for rid in {r["run_id"] for r in c.execute("SELECT run_id FROM trials")}:
            assert _stored(c, f"run_id='{rid}'")["b"] <= 5000 and al.usage_drift(c, rid) == 0
        dropped = c.execute("SELECT count(*) n FROM artifacts WHERE state='quota_dropped'").fetchone()["n"]  # fmt: skip
        ev = c.execute("SELECT count(*) n FROM events WHERE kind='artifact_quota_dropped'").fetchone()["n"]  # fmt: skip
        assert dropped == ev == 24 - total["n"] and dropped > 0  # every loss has a tombstone event


def test_non_essential_kinds_leave_headroom_for_essential_evidence(pool):
    with pool.connection() as c:
        al.set_quota_policy(c, WRITER, al.QuotaPolicy(1000, 8000, 8000, 8000))
    _run(pool, 1)
    arts = {f"agent_k{i}": b"x" * 1000 for i in range(8)} | {"patch": b"p" * 1000}
    claim = _finish(pool, arts)
    with pool.connection() as c:
        states = {a["kind"]: a["state"] for a in c.execute("SELECT kind, state FROM artifacts")}
        assert states["patch"] == "stored" and states["agent_k7"] == "quota_dropped"
        assert sum(v == "stored" for v in states.values()) == 8  # 7 logs (7/8 of 8000) + patch
        assert al.usage(c, trial_id=claim["trial_id"])["trial"]["bytes"] == 8000


def test_prune_locks_only_the_rows_it_prunes(pool):
    """A pruner used to hold up to 2*(limit+1) rows until commit, hiding eligible artifacts from
    concurrent pruners (the 6-of-8 full-suite failure). Now it holds exactly what it will prune."""
    cutoff = _seed_two_batches(pool, 4)
    with pool.connection() as holder:
        rows, _ = al._candidates(holder, al.PrunePolicy(cutoff, limit=2), lock=True)
        assert len(rows) == 2
        with pool.connection() as c:
            seen, _ = al._candidates(c, al.PrunePolicy(cutoff, limit=8), lock=True)
        assert len(seen) == 6  # the other six eligible artifacts are still available to a peer
