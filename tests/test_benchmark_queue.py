"""Smoke tests for the queue-only benchmark tool (tools/benchmark_queue.py). Small, deterministic
in outcomes and invariants; timings are never asserted."""

import contextlib
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest
from conftest import requires_platform
from psycopg.conninfo import conninfo_to_dict, make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import benchmark_queue as bq  # noqa: E402


def test_percentiles_and_summary_are_exact():
    assert bq.percentile([1, 2, 3, 4, 5], 50) == 3
    assert bq.percentile([1, 2, 3, 4, 5], 100) == 5
    assert bq.percentile([0, 10], 25) == pytest.approx(2.5)
    s = bq.summarize([float(i) for i in range(1, 101)])
    assert (s["n"], s["min"], s["max"], s["p50"]) == (100, 1, 100, pytest.approx(50.5))
    assert s["p95"] == pytest.approx(95.05) and s["p99"] == pytest.approx(99.01)
    assert bq.summarize([])["n"] == 0
    with pytest.raises(ValueError):
        bq.percentile([], 50)
    with pytest.raises(ValueError):
        bq.percentile([1.0], 101)


@pytest.mark.parametrize(
    "kw",
    [
        dict(trials=0),
        dict(trials=bq.MAX_TRIALS + 4),  # resource bound
        dict(workers=0),
        dict(workers=bq.MAX_WORKERS + 1),
        dict(trials=1001),  # not runs x tasks x seeds
        dict(trials=1000, runs=1),  # 250 seeds per run > 100
        dict(warmup=1000),
        dict(retry_rate=1.0),
        dict(retry_rate=float("nan")),
        dict(work_ms=-1),
        dict(work_ms=5000),
        dict(max_attempts=0),
        dict(workers=True),
    ],
)
def test_config_bounds_are_enforced(kw):
    with pytest.raises(ValueError):
        bq.Config(**kw).validate()
    bq.Config().validate()  # the documented default (1000 trials) is valid


def test_cli_rejects_bad_config_without_touching_docker(capsys):
    assert bq.main(["--trials", "7"]) == 2
    assert "invalid configuration" in capsys.readouterr().err


@requires_platform
def test_small_benchmark_holds_every_invariant_and_writes_outputs(db_url, tmp_path):
    cfg = bq.Config(trials=40, runs=2, workers=3, concurrency=2, warmup=4, retry_rate=0.15, seed=7)
    rep = bq.run_benchmark(db_url, cfg, {"mode": "test database"})
    assert rep["all_invariants_ok"], {k: v for k, v in rep["invariants"].items() if not v["ok"]}
    s = rep["summary"]
    assert s["measured_trials"] == 40 - 4 and s["worker_errors"] == 0
    assert s["claims"] == 40 + s["retries_injected"]  # every injected retry is exactly one re-claim
    assert s["schedule_to_start_ms"]["n"] == 36 and s["throughput_trials_per_s_measured"] > 0
    assert rep["label"].startswith("QUEUE-ONLY") and rep["workload"]["result_kind"].startswith(
        "fixture"
    )
    inv = rep["invariants"]
    assert inv["run_concurrency_cap_client"]["cap"] == 2
    assert max(inv["run_concurrency_cap_client"]["max_inflight_per_run"].values()) <= 2
    assert rep["environment"]["python"] and "PostgreSQL" in rep["environment"]["postgres"]
    raw, csv_path = bq.write_outputs(rep, tmp_path, "t")
    assert (
        raw.stat().st_size > 0
        and len(csv_path.read_text().splitlines()) == len(rep["attempts"]) + 1
    )


@requires_platform
def test_fixture_outcomes_are_deterministic_for_a_seed(db_url, pg_admin_url, tmp_path):
    cfg = bq.Config(trials=24, runs=2, workers=2, concurrency=2, warmup=0, retry_rate=0.2, seed=3)
    first = bq.run_benchmark(db_url, cfg, {})
    with bq.isolated_database(pg_admin_url) as (url2, _):
        second = bq.run_benchmark(url2, cfg, {})

    def shape(rep):  # per-trial attempt count and outcome sequence do not depend on scheduling
        out = {}
        for r in sorted(rep["attempts"], key=lambda r: (r["trial_id"], r["attempt_no"])):
            out.setdefault(r["trial_id"], []).append(r["outcome"])
        return sorted(out.values())

    assert (
        shape(first) == shape(second) and first["all_invariants_ok"] and second["all_invariants_ok"]
    )


@requires_platform
def test_finish_fault_stops_peers_and_reports_failure(db_url, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("injected finish fault")

    monkeypatch.setattr(bq.leases, "complete", boom)
    cfg = bq.Config(trials=24, runs=2, workers=3, concurrency=2, warmup=0, deadline_s=60)
    t = time.perf_counter()
    rep = bq.run_benchmark(db_url, cfg, {})
    assert time.perf_counter() - t < 30  # peers stopped instead of polling forever
    assert rep["stop_reason"] == "worker_error" and rep["all_invariants_ok"] is False
    assert any("injected finish fault" in e for e in rep["errors"])
    assert rep["invariants"]["none_pending"]["ok"] is False  # the faulted trial was not reaped
    assert rep["invariants"]["no_worker_errors"]["ok"] is False


@requires_platform
def test_deadline_bounds_a_stuck_worker(db_url, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(bq, "SHUTDOWN_GRACE_S", 0.5)
    monkeypatch.setattr(bq.leases, "complete", lambda *_a, **_k: release.wait(60))
    cfg = bq.Config(trials=24, runs=2, workers=2, concurrency=2, warmup=0, deadline_s=1)
    t = time.perf_counter()
    try:
        rep = bq.run_benchmark(db_url, cfg, {})
    finally:
        release.set()
    assert time.perf_counter() - t < 30
    assert rep["stop_reason"] == "deadline" and rep["all_invariants_ok"] is False
    assert any(e.startswith("deadline:") for e in rep["errors"])
    assert rep["invariants"]["none_pending"]["ok"] is False


def test_cli_exits_nonzero_and_prints_errors_on_failure(monkeypatch, tmp_path, capsys):
    @contextlib.contextmanager
    def fake_db(_url):
        yield "x", {}

    fake = {
        "stop_reason": "deadline", "all_invariants_ok": False, "errors": ["deadline: boom"],
        "attempts": [],
        "summary": {"throughput_trials_per_s_measured": 0.0, "schedule_to_start_ms": {"n": 0}},
    }  # fmt: skip
    monkeypatch.setattr(bq, "isolated_database", fake_db)
    monkeypatch.setattr(bq, "run_benchmark", lambda *_a: fake)
    assert bq.main(["--out", str(tmp_path)]) == 1
    cap = capsys.readouterr()
    assert "FAILED" in cap.out and "deadline: boom" in cap.err


@requires_platform
@pytest.mark.parametrize("style", ["uri_query", "keyword"])
def test_admin_url_parsing_cannot_redirect_and_cleanup_drops_only_created_db(pg_admin_url, style):
    info = conninfo_to_dict(pg_admin_url)
    admin = (
        pg_admin_url + ("&" if "?" in pg_admin_url else "?") + "application_name=bq_test"
        if style == "uri_query"
        else make_conninfo(pg_admin_url, application_name="bq_test")
    )
    with bq.isolated_database(admin) as (url, meta):
        created = meta["database"]
        assert conninfo_to_dict(url)["dbname"] == created != info["dbname"]
        with psycopg.connect(url) as c:
            assert c.execute("SELECT current_database()").fetchone()[0] == created
    with psycopg.connect(pg_admin_url, autocommit=True) as c:
        names = {r[0] for r in c.execute("SELECT datname FROM pg_database")}
    assert created not in names and info["dbname"] in names


def test_max_deadline_is_validated():
    for bad in (0, 0.5, 7201, float("nan")):
        with pytest.raises(ValueError):
            bq.Config(deadline_s=bad).validate()


@requires_platform
def test_stalled_reporting_query_fails_cleanly_and_keeps_evidence(db_url, monkeypatch):
    real = bq._invariants

    def stalled(*a, **k):  # another session holds a lock on trials while the final queries run
        with psycopg.connect(db_url, autocommit=True) as blocker:
            blocker.execute("BEGIN")
            blocker.execute("LOCK TABLE trials IN ACCESS EXCLUSIVE MODE")
            try:
                return real(*a, **k)
            finally:
                blocker.execute("ROLLBACK")

    monkeypatch.setattr(bq, "_invariants", stalled)
    cfg = bq.Config(trials=24, runs=2, workers=2, concurrency=2, warmup=0, db_timeout_s=1)
    t = time.perf_counter()
    rep = bq.run_benchmark(db_url, cfg, {"mode": "test database"})
    assert time.perf_counter() - t < 30  # statement/lock timeout, not an indefinite wait
    assert rep["stop_reason"] == "reporting_failed" and rep["all_invariants_ok"] is False
    assert not rep["invariants"]["reporting_database"]["ok"]
    assert any(e.startswith("reporting:") for e in rep["errors"])
    assert len(rep["attempts"]) == 24 and rep["environment"]["postgres"] is None  # evidence kept
    assert rep["summary"]["claims"] == 24


def test_db_timeout_is_validated():
    for bad in (0, 0.5, 301, float("inf")):
        with pytest.raises(ValueError):
            bq.Config(db_timeout_s=bad).validate()
