# ruff: noqa
"""Live management flow through the client CLI against a real API + Postgres + worker, with mock
agents on the synthetic suite (harness validation, NOT a benchmark). Skipped unless
PG_LIVE_API, PG_LIVE_WRITE_TOKEN and PG_LIVE_READ_TOKEN are set. No paid calls: mock adapters only.

    PG_LIVE_API=http://127.0.0.1:8131 PG_LIVE_WRITE_TOKEN=... PG_LIVE_READ_TOKEN=... \
        python -m pytest tests/live/test_client_cli_live.py -v
"""

import json
import os
import subprocess
import sys
import time
import uuid

import pytest

API = os.environ.get("PG_LIVE_API")
WRITE, READ = os.environ.get("PG_LIVE_WRITE_TOKEN"), os.environ.get("PG_LIVE_READ_TOKEN")
pytestmark = pytest.mark.skipif(not (API and WRITE and READ), reason="live env not set")
TAG = uuid.uuid4().hex[:6]


def cli(*argv, token=WRITE, api=API):
    p = subprocess.run(
        [sys.executable, "-m", "proving_ground.client_cli", "--api", api, "--timeout", "60", *argv],
        env={**os.environ, "PG_CLIENT_TOKEN": token},
        capture_output=True,
        text=True,
        timeout=120,
    )
    out = json.loads(p.stdout) if p.stdout.strip() else None
    err = json.loads(p.stderr.strip().splitlines()[-1]) if p.stderr.strip() else None
    assert WRITE not in p.stdout + p.stderr and READ not in p.stdout + p.stderr
    return p.returncode, out, err


def put(tmp_path, name, obj):
    f = tmp_path / name
    f.write_text(json.dumps(obj))
    return str(f)


@pytest.fixture(scope="module")
def state():
    return {}


def test_01_suite_import_idempotent(tmp_path, state):
    from proving_ground import synthetic_suite as syn

    body = syn.import_body(suite_id=f"cli-{TAG}", version="synthetic-v1")
    f = put(tmp_path, "suite.json", body)
    code, out, err = cli("suites", "inspect", f"cli-{TAG}")
    assert code == 5  # not found before import
    code, out, _ = cli("suites", "import", f)  # default: dry run
    assert code == 0 and out["dry_run"] is True
    assert cli("suites", "inspect", f"cli-{TAG}")[0] == 5  # still absent: nothing was sent
    code, out, _ = cli("suites", "import", f, "--apply")
    assert code == 0 and out["created"] is True
    code, out2, _ = cli("suites", "import", f, "--apply")
    assert code == 0 and out2["created"] is False
    code, view, _ = cli("suites", "inspect", f"cli-{TAG}", "--version", "synthetic-v1")
    assert code == 0 and view["suite_id"] == f"cli-{TAG}"
    state["suite"] = f"cli-{TAG}"


def test_02_agents(tmp_path, state):
    from proving_ground import synthetic_suite as syn

    base = {"image": "python:3.12-slim", "model": syn.MODEL, "source_revision": "synthetic"}
    for name, adapter, cfg in [
        ("mock-gold", "mock", {"patches": syn.gold_patches(), "llm_calls": 1}),
        ("mock-empty", "mock", {}),
    ]:
        f = put(
            tmp_path,
            f"{name}.json",
            {"name": f"{name}-{TAG}", "version": "1", "adapter": adapter, **base, "config": cfg},
        )
        code, out, _ = cli("agents", "register", f, "--apply")
        assert code == 0 and out["created"] is True
        code, view, _ = cli("agents", "inspect", out["agent_id"])
        assert code == 0 and view["agent_id"] == out["agent_id"]
        state[name] = out["agent_id"]


def _run_body(state, name):
    return {
        "client_request_id": f"cli-{name}-{TAG}",
        "agent": {"agent_id": state[name]},
        "suite": {"suite_id": state["suite"], "version": "synthetic-v1"},
        "seeds": [0, 1],
        "concurrency": 4,
        "scorer_version": "docker-unittest-runner",
        "analysis_version": "none",
        "budgets": {
            "agent_timeout_s": 60,
            "per_trial_tokens": 5000,
            "per_trial_usd": 0.05,
            "per_run_usd": 1,
        },
    }


def test_03_runs_to_completion_and_results(tmp_path, state):
    for name in ("mock-gold", "mock-empty"):
        f = put(tmp_path, f"run-{name}.json", _run_body(state, name))
        code, out, _ = cli("runs", "create", f, "--apply")
        assert code == 0 and out["created"] is True
        state["run-" + name] = out["run_id"]
    deadline = time.monotonic() + 240
    for name in ("mock-gold", "mock-empty"):
        while True:
            code, view, _ = cli("runs", "status", state["run-" + name])
            assert code == 0
            if view["status"] in ("completed", "failed", "cancelled"):
                break
            assert time.monotonic() < deadline, "runs did not finish; is a worker running?"
            time.sleep(1)
        assert view["status"] == "completed", view
    code, listing, _ = cli("runs", "list", "--limit", "200")
    assert code == 0 and state["run-mock-gold"] in json.dumps(listing)
    code, trials, _ = cli("runs", "trials", state["run-mock-gold"], "--limit", "10")
    assert code == 0 and len(trials["trials"]) == 8
    report = tmp_path / "results.json"
    code, res, _ = cli("--out", str(report), "runs", "results", state["run-mock-gold"])
    assert code == 0 and json.loads(report.read_text()) == res
    before = report.read_bytes()
    code, _, err = cli("--out", str(report), "runs", "results", state["run-mock-gold"])
    assert code == 3 and err["error"] == "output_exists" and report.read_bytes() == before


def test_04_policy_comparison_gate(tmp_path, state):
    pol = {
        "schema": "pg-gate-policy/1",
        "name": f"cli-policy-{TAG}",
        "quality_mode": "noninferiority",
        "quality_margin": 0.1,
        "confidence": 0.9,
        "min_pairs": 4,
        "max_excluded_fraction": 0.25,
    }
    code, out, _ = cli("policies", "register", put(tmp_path, "pol.json", pol), "--apply")
    assert code == 0 and out["created"] is True
    state["policy"] = out["policy_id"]
    cmp_body = {
        "client_request_id": f"cli-cmp-{TAG}",
        "base_run_id": state["run-mock-empty"],
        "candidate_run_id": state["run-mock-gold"],
    }
    f = put(tmp_path, "cmp.json", cmp_body)
    assert cli("comparisons", "create", f)[1]["dry_run"] is True
    code, out, _ = cli("comparisons", "create", f, "--apply")
    assert code == 0
    cid = out["comparison_id"]
    code, view, _ = cli("comparisons", "read", cid)
    assert code == 0 and view["comparison_id"] == cid
    code, listing, _ = cli("comparisons", "list")
    assert code == 0 and cid in json.dumps(listing)
    code, gate, _ = cli(
        "gate",
        "check",
        put(tmp_path, "gate.json", {"comparison_id": cid, "policy_id": state["policy"]}),
    )
    assert gate["verdict"] in ("pass", "fail", "inconclusive")
    assert code == {"pass": 0, "fail": 1, "inconclusive": 2}[gate["verdict"]]
    state["gate"] = gate["verdict"]


def test_05_read_token_cannot_mutate(tmp_path, state):
    assert cli("runs", "list", token=READ)[0] == 0
    f = put(tmp_path, "x.json", {"name": "nope"})
    code, _, err = cli("agents", "register", f, "--apply", token=READ)
    assert code == 5 and "read-only" in err["message"]
    assert cli("runs", "list", token="wrong-token-123")[0] == 5


def test_06_cancel(tmp_path, state):
    body = _run_body(state, "mock-gold") | {
        "client_request_id": f"cli-cancel-{TAG}",
        "seeds": [5, 6, 7],
    }
    code, out, _ = cli("runs", "create", put(tmp_path, "c.json", body), "--apply")
    assert code == 0
    assert cli("runs", "cancel", out["run_id"])[1]["dry_run"] is True
    code, res, _ = cli("runs", "cancel", out["run_id"], "--apply")
    assert code == 0 and res["status"] in ("cancelled", "running", "completed", "queued")


def test_07_list_and_read_routes(state):
    """The list/read routes added with the platform runtime (suites, agents, policies)."""
    code, out, _ = cli("suites", "list")
    assert code == 0 and state["suite"] in json.dumps(out)
    code, out, _ = cli("agents", "list", "--limit", "200")
    assert code == 0 and state["mock-gold"] in json.dumps(out)
    code, out, _ = cli("policies", "list")
    assert code == 0 and state["policy"] in json.dumps(out)
    code, out, _ = cli("policies", "read", state["policy"])
    assert code == 0 and state["policy"] in json.dumps(out)
    assert cli("policies", "read", "no-such-policy")[0] == 5


def test_08_refuses_non_loopback_http():
    code, _, err = cli("runs", "list", api="http://example.com")
    assert code == 3 and err["error"] == "insecure_url"
