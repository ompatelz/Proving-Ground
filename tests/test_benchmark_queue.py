"""Smoke tests for the queue-only benchmark tool (tools/benchmark_queue.py). Small, deterministic
in outcomes and invariants; timings are never asserted."""

import sys
from pathlib import Path

import pytest
from conftest import requires_platform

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
