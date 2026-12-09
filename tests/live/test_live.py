# ruff: noqa: E501, E402
"""Opt-in checks against a RUNNING stack (PostgreSQL, API, worker, Docker). Synthetic harness data only.

PG_LIVE_API=http://127.0.0.1:8110 PG_API_TOKEN=... PG_READ_TOKEN=... uv run pytest tests/live -q
"""

import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
API = os.environ.get("PG_LIVE_API")
pytestmark = pytest.mark.skipif(not API, reason="opt-in: set PG_LIVE_API to a running stack")


def _seed():
    import seed_live

    return seed_live


def test_action_flow_reuses_base_and_starts_fresh_candidates():
    seed = _seed()
    a = seed.seed(API, os.environ["PG_API_TOKEN"], "live-test")
    b = seed.pg.evaluate(
        seed.pg.Client(API, os.environ["PG_API_TOKEN"], allow_local=True),
        a["spec"],
        "live-noninferiority",
        poll_s=1,
        timeout_s=300,
    )
    va = a["verdict"]
    assert vb_ok(b) and va["base_run_id"] == b["base_run_id"]  # finished base reused by content
    assert va["candidate_run_id"] != b["candidate_run_id"]  # new invocation, fresh candidate
    assert va["verdict"] in {"pass", "fail", "inconclusive"}


def vb_ok(v):
    return v["verdict"] in {"pass", "fail", "inconclusive"}


READ = {"Authorization": f"Bearer {os.environ.get('PG_READ_TOKEN', '')}"}


def get(path):
    r = httpx.get(API + path, headers=READ, timeout=30)
    r.raise_for_status()
    return r.json()


def test_endpoints_have_the_fields_the_dashboard_reads():
    runs = get("/v1/runs")
    assert runs["schema_version"] == 1 and runs["runs"]
    run = runs["runs"][0]
    for key in (
        "run_id",
        "label",
        "status",
        "agent",
        "suite",
        "seeds",
        "progress",
        "summary",
        "synthetic",
    ):
        assert key in run
    for key in ("rate", "rate_low", "rate_high", "cost_per_resolved_usd", "infra_failures"):
        assert key in run["summary"]
    trials = get(f"/v1/runs/{run['run_id']}/trials")["trials"]
    assert {t["status"] for t in trials} <= {
        "scored",
        "running",
        "queued",
        "infra_failed",
        "cancelled",
    }
    detail = get(f"/v1/trials/{trials[0]['trial_id']}")
    for key in ("scorer", "trajectory", "patch", "attempts", "artifacts", "failure_tags"):
        assert key in detail
    comps = get("/v1/comparisons")["comparisons"]
    comp = get(f"/v1/comparisons/{comps[0]['comparison_id']}")
    for key in (
        "table",
        "estimate",
        "mde",
        "flips",
        "gate",
        "n_pairs",
        "method",
        "flip_rule",
        "design_support",
    ):
        assert key in comp
    assert comp["gate"]["verdict"] in {"pass", "fail", "inconclusive"}


def test_read_token_cannot_write():
    assert httpx.post(API + "/v1/runs", headers=READ, json={}, timeout=30).status_code == 403
    assert httpx.get(API + "/v1/runs", timeout=30).status_code == 401
