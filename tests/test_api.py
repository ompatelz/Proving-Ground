"""REST contract against real PostgreSQL: immutability, idempotency, reuse, comparisons, gates.
Request shapes mirror dashboard/CONTRACT.md and action/CONTRACT.md (PR 7)."""

import json
import uuid

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server

from proving_ground import leases
from proving_ground import synthetic_suite as syn
from proving_ground.api import create_app
from proving_ground.contracts import Task
from proving_ground.manifests import dump_task

pytestmark = requires_platform
W, R = "write-token-123", "read-token-123"


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=30)


def _agent(api, name="anvil", sha="a" * 40, **extra):
    r = api.post(
        "/v1/agents",
        json={
            "name": name,
            "version": sha[:12],
            "adapter": "mock",
            "image": "python:3.12-slim",
            "model": "m",
            "source_revision": sha,
            "config": {"x": 1},
            **extra,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def _suite(api, n=12, version="v1"):
    tasks = [
        Task(
            f"t{i:02d}",
            version,
            (("solution.py", "x = 0\n"),),
            ("solution.py",),
            f"import unittest\nclass T(unittest.TestCase):\n    def test_{i}(self):\n        pass\n",
            issue=f"issue {i}",
        )
        for i in range(n)
    ]
    body = {
        "suite_id": "big",
        "version": version,
        "controls_policy": "waived",  # fixture suite: no trusted gold
        "tasks": [json.loads(dump_task(t)) for t in tasks],
        "source": {
            "kind": "synthetic",
            "name": "gen",
            "acquired_on": "generated",
            "terms_review": "n/a",
            "selection": "all",
            "exclusions": "none",
        },
    }
    r = api.post("/v1/suites/import", json=body)
    assert r.status_code in (200, 201), r.text
    return r.json()


def _run(api, agent, rid, suite="big", version="v1", **kw):
    body = {
        "client_request_id": rid,
        "agent": {"agent_id": agent["agent_id"]},
        "suite": {"suite_id": suite, "version": version},
        "seeds": [0],
        "scorer_version": "s1",
        "analysis_version": "a1",
        **kw,
    }
    return api.post("/v1/runs", json=body)


def _finish(pool, plans, status_for=None):
    """Complete every queued trial through the real lease protocol, without containers.
    ``plans`` maps run_id -> set of task ids that resolve (all queued runs are drained)."""
    while True:
        with pool.connection() as c:
            claim = leases.claim(c, "w", 60)
        if claim is None:
            return
        resolved_for = plans.get(claim["run_id"], set())
        status = (status_for or {}).get(claim["task_id"], "completed")
        resolved = (
            None if status in ("infra_error", "cancelled") else claim["task_id"] in resolved_for
        )
        prov = {"scorer_image": "img", "scorer_runner_hash": "h"}
        with pool.connection() as c:
            if status == "infra_error":
                leases.fail_attempt(
                    c, claim["trial_id"], claim["attempt_no"], claim["token"], "docker"
                )
                continue
            leases.complete(
                c,
                claim["trial_id"],
                claim["attempt_no"],
                claim["token"],
                status,
                resolved if status == "completed" else False,
                "d",
                [],
                prov,
                {},
                5,
            )


def test_suite_import_is_validated_idempotent_and_immutable(api):
    body = syn.import_body()
    assert api.post("/v1/suites/import", json=body).status_code == 201
    assert api.post("/v1/suites/import", json=body).status_code == 200  # same content: idempotent
    changed = json.loads(json.dumps(body))
    changed["tasks"][0]["task"]["scorer"] += "\n# edited"
    assert api.post("/v1/suites/import", json=changed).status_code == 409  # never mutate a version
    got = api.get("/v1/suites/synthetic").json()
    assert got["schema_version"] == 1 and got["task_count"] == 4 and len(got["suite_hash"]) == 64
    hostile = json.loads(json.dumps(body)) | {"version": "v2"}
    hostile["source"]["kind"] = "path"
    assert api.post("/v1/suites/import", json=hostile).status_code == 422  # no host paths / URLs
    bad = json.loads(json.dumps(body)) | {"version": "v3"}
    bad["tasks"][0]["task"]["files"] = {"../escape.py": "x"}
    assert api.post("/v1/suites/import", json=bad).status_code == 422
    assert api.get("/v1/suites/nope").status_code == 404


def test_agent_registration_is_immutable(api):
    a = _agent(api)
    assert _agent(api)["agent_id"] == a["agent_id"]
    r = api.post(
        "/v1/agents",
        json={
            "name": "anvil",
            "version": "a" * 12,
            "adapter": "mock",
            "image": "python:3.12-slim",
            "model": "other",
            "source_revision": "a" * 40,
            "config": {"x": 1},
        },
    )
    assert r.status_code == 409
    assert (
        api.post(
            "/v1/agents",
            json={
                "name": "x",
                "version": "1",
                "adapter": "evil",
                "image": "i",
                "model": "m",
                "source_revision": "r",
                "config": {},
            },
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/v1/agents",
            json={
                "name": "x",
                "version": "1",
                "adapter": "mock",
                "image": "--privileged",
                "model": "m",
                "source_revision": "r",
                "config": {},
            },
        ).status_code
        == 422
    )


def test_run_idempotency_cache_reuse_and_conflicts(api, pool):
    _suite(api)
    agent = _agent(api)
    ident = "c" * 64
    first = _run(api, agent, ident, cache_identity=ident, reuse_completed=True)
    assert (
        first.status_code == 201
        and first.json()["status"] == "queued"
        and first.json()["progress"]["total"] == 12
    )
    assert (
        _run(api, agent, ident, cache_identity=ident, reuse_completed=True).json()["run_id"]
        == first.json()["run_id"]
    )
    # same request id, different definition -> conflict, never silently the old run
    assert (
        _run(api, agent, ident, cache_identity=ident, reuse_completed=True, seeds=[1]).status_code
        == 409
    )
    # not completed yet: a new base request with the same content must not reuse it
    other = _run(api, agent, "d" * 64, cache_identity=ident, reuse_completed=True)
    assert other.status_code == 201 and other.json()["run_id"] != first.json()["run_id"]
    _finish(pool, {first.json()["run_id"]: {f"t{i:02d}" for i in range(6)}})
    reused = _run(api, agent, "e" * 64, cache_identity=ident, reuse_completed=True)
    assert (
        reused.status_code == 200
        and reused.json()["reused"] is True
        and reused.json()["status"] == "completed"
    )
    # candidate path: reuse_completed false is always fresh even with identical content
    fresh = _run(api, agent, "f" * 64, cache_identity=ident, reuse_completed=False)
    assert fresh.status_code == 201 and fresh.json()["run_id"] not in (
        first.json()["run_id"],
        other.json()["run_id"],
    )
    # same cache identity but a different definition is never reused
    different = _run(api, agent, "1" * 64, cache_identity=ident, reuse_completed=True, seeds=[5])
    assert different.status_code == 201 and different.json()["reused"] is False


def test_infra_failed_runs_are_never_reused(api, pool):
    _suite(api)
    agent = _agent(api)
    ident = "9" * 64
    run = _run(api, agent, ident, cache_identity=ident, reuse_completed=True, max_attempts=1).json()
    _finish(pool, {}, status_for={"t00": "infra_error"})
    view = api.get(f"/v1/runs/{run['run_id']}").json()
    assert view["status"] == "failed" and view["summary"]["infra_failures"] == 1
    assert (
        view["summary"]["n_trials"] == 11
    )  # infra failure excluded from agent-quality denominator
    again = _run(api, agent, "8" * 64, cache_identity=ident, reuse_completed=True, max_attempts=1)
    assert again.status_code == 201 and again.json()["run_id"] != run["run_id"]


def test_run_validation_and_bounds(api):
    _suite(api)
    agent = _agent(api)
    for bad in (
        {"seeds": []},
        {"seeds": [-1]},
        {"seeds": [0, 0]},
        {"budgets": {"per_trial_usd": 1e9}},
        {"budgets": {"unknown": 1}},
        {"limits": {"memory_mb": 99999, "cpus": 1, "pids": 1}},
        {"concurrency": 0},
        {"task_ids": ["nope"]},
        {"cache_identity": "XYZ"},
        {"reuse_completed": True},
    ):
        r = _run(api, agent, uuid.uuid4().hex, **bad)
        assert r.status_code == 422, (bad, r.text)
    assert _run(api, agent, "z1", suite="big", version="nope").status_code == 422
    assert (
        api.post(
            "/v1/runs",
            json={
                "client_request_id": "q",
                "agent": {"agent_id": agent["agent_id"]},
                "suite": {"suite_id": "big", "version": "v1", "hash": "0" * 64},
                "seeds": [0],
                "scorer_version": "s",
                "analysis_version": "a",
            },
        ).status_code
        == 422
    )


def test_lists_trials_events_and_auth(api, pool):
    _suite(api)
    agent = _agent(api)
    run = _run(api, agent, "list-1").json()
    _finish(pool, {run["run_id"]: {"t00"}})
    runs = api.get("/v1/runs").json()
    assert runs["schema_version"] == 1 and runs["runs"][0]["run_id"] == run["run_id"]
    s = api.get(f"/v1/runs/{run['run_id']}").json()["summary"]
    assert (
        s["n_trials"] == 12
        and s["resolved"] == 1
        and 0 < s["rate_low"] < s["rate"] < s["rate_high"] < 1
    )
    trials = api.get(f"/v1/runs/{run['run_id']}/trials").json()["trials"]
    assert len(trials) == 12 and {t["status"] for t in trials} == {"scored"}
    assert (
        api.get(f"/v1/trials/{trials[0]['trial_id']}").json()["attempts"][0]["status"] == "finished"
    )
    stream = api.get(f"/v1/runs/{run['run_id']}/events", params={"follow": "false"}).text
    assert (
        "event: run_created" in stream
        and stream.count("event: trial_finished") == 12
        and "event: end" in stream
    )
    flake = api.get(f"/v1/runs/{run['run_id']}/flakiness").json()
    assert flake["consistency"]["schema"] == "pg-consistency/1"
    assert flake["latency_ms"]["n"] == 12 and flake["latency_ms"]["p50"] is not None
    assert api.get("/v1/runs/nope/flakiness").status_code == 404
    assert (
        api.get(f"/v1/runs/{run['run_id']}/flakiness", params={"confidence": 1}).status_code == 422
    )
    unresolved = next(t for t in trials if not t["resolved"])
    detail = api.get(f"/v1/trials/{unresolved['trial_id']}").json()
    assert detail["analysis_tags"]["heuristics_version"].startswith("failure-heuristics")
    anon = httpx.Client(base_url=str(api.base_url))
    assert anon.get("/v1/runs").status_code == 401
    ro = httpx.Client(base_url=str(api.base_url), headers={"Authorization": f"Bearer {R}"})
    assert ro.get("/v1/runs").status_code == 200 and ro.post("/v1/runs", json={}).status_code == 403
    assert ro.post("/v1/runs/x/cancel").status_code == 403


POLICY = {
    "schema": "pg-gate-policy/1",
    "name": "ci-noninferiority",
    "quality_mode": "noninferiority",
    "quality_margin": 0.1,
    "confidence": 0.9,
    "min_pairs": 10,
    "max_excluded_fraction": 0.2,
    "cost_ratio_max": None,
    "max_undefined_resample_fraction": 0.05,
}


def test_comparison_can_be_recomputed_from_exported_rows(api, pool):
    analysis = pytest.importorskip("proving_ground.analysis")
    _suite(api, n=4)
    agent = _agent(api)
    base = _run(api, agent, "base").json()["run_id"]
    candidate = _run(api, agent, "candidate").json()["run_id"]
    pending = api.get(f"/v1/runs/{base}/results").json()["analysis_rows"][0]
    assert pending["status"] == "pending"
    assert pending["cost_usd"] is None
    _finish(pool, {base: {"t00"}, candidate: {"t00", "t01"}}, {"t03": "infra_error"})

    response = api.post(
        "/v1/comparisons",
        json={
            "client_request_id": "recompute",
            "base_run_id": base,
            "candidate_run_id": candidate,
            "confidence": 0.8,
            "bootstrap_resamples": 123,
            "bootstrap_seed": 98,
        },
    )
    assert response.status_code == 201, response.text
    stored = response.json()["analysis"]
    base_rows = api.get(f"/v1/runs/{base}/results").json()["analysis_rows"]
    candidate_rows = api.get(f"/v1/runs/{candidate}/results").json()["analysis_rows"]
    assert base_rows[-1]["status"] == "infra_error"
    assert base_rows[-1]["environment"] == "img|h"
    assert (
        analysis.compare(
            base_rows,
            candidate_rows,
            confidence=stored["confidence"],
            bootstrap_resamples=stored["bootstrap"]["resamples"],
            bootstrap_seed=stored["bootstrap"]["seed"],
        )
        == stored
    )


def test_action_flow_comparison_and_gate(api, pool):
    pytest.importorskip("proving_ground.analysis")
    _suite(api)
    base_agent, cand_agent = _agent(api, sha="1" * 40), _agent(api, sha="2" * 40)
    base = _run(api, base_agent, "1" * 64, cache_identity="1" * 64, reuse_completed=True).json()
    cand = _run(api, cand_agent, "2" * 64, cache_identity="2" * 64, reuse_completed=False).json()
    assert (
        api.post(
            "/v1/comparisons",
            json={
                "client_request_id": "k1",
                "base_run_id": base["run_id"],
                "candidate_run_id": cand["run_id"],
            },
        ).status_code
        == 409
    )  # unfinished
    _finish(
        pool,
        {
            base["run_id"]: {f"t{i:02d}" for i in range(6)},
            cand["run_id"]: {f"t{i:02d}" for i in range(9)},
        },
    )
    body = {
        "client_request_id": "k1",
        "base_run_id": base["run_id"],
        "candidate_run_id": cand["run_id"],
    }
    r = api.post("/v1/comparisons", json=body)
    assert r.status_code == 201, r.text
    cmp = r.json()
    assert api.post("/v1/comparisons", json=body).json()["comparison_id"] == cmp["comparison_id"]
    assert (
        api.post("/v1/comparisons", json=body | {"candidate_run_id": base["run_id"]}).status_code
        == 409
    )
    assert cmp["n_pairs"] == 12 and cmp["table"] == {
        "both": 6,
        "only_base": 0,
        "only_candidate": 3,
        "neither": 3,
    }
    assert cmp["estimate"]["diff"] == pytest.approx(0.25) and cmp["mde"]["status"] == "unavailable"
    assert sorted(f["task_id"] for f in cmp["flips"]) == ["t06", "t07", "t08"]
    assert all(f["direction"] == "fixed" and f["candidate_trial_id"] for f in cmp["flips"])
    assert (
        api.get("/v1/comparisons").json()["comparisons"][0]["comparison_id"] == cmp["comparison_id"]
    )
    assert (
        api.get(f"/v1/comparisons/{cmp['comparison_id']}").json()["matched_set_hash"]
        == cmp["matched_set_hash"]
    )
    assert (
        api.post(
            "/v1/gates/check",
            json={"comparison_id": cmp["comparison_id"], "policy_id": "ci-noninferiority"},
        ).status_code
        == 404
    )  # unknown policy
    assert api.post("/v1/policies", json=POLICY).status_code == 201
    assert api.post("/v1/policies", json=POLICY).status_code == 200
    assert api.post("/v1/policies", json=POLICY | {"quality_margin": 0.2}).status_code == 409
    gate = api.post(
        "/v1/gates/check",
        json={"comparison_id": cmp["comparison_id"], "policy_id": "ci-noninferiority"},
    )
    assert gate.status_code == 200, gate.text
    v = gate.json()
    assert (
        v["schema_version"] == 1
        and v["verdict"] in ("pass", "fail", "inconclusive")
        and v["reasons"]
    )
    assert v["synthetic"] is True and v["estimate"]["level"] == 0.9 and v["n_pairs"] == 12
    assert v["policy"]["id"] == "ci-noninferiority" and v["comparison_id"] == cmp["comparison_id"]
    assert api.get("/v1/comparisons").json()["comparisons"][0]["verdict"] == v["verdict"]
    assert (
        api.get(f"/v1/comparisons/{cmp['comparison_id']}").json()["gate"]["verdict"] == v["verdict"]
    )


def test_comparison_refuses_mismatched_suites_and_budgets(api, pool):
    pytest.importorskip("proving_ground.analysis")
    _suite(api)
    _suite(api, n=11, version="v2")
    agent = _agent(api)
    a = _run(api, agent, "m1").json()
    b = _run(api, agent, "m2", version="v2").json()
    c = _run(api, agent, "m3", budgets={"per_trial_usd": 0.2}).json()
    _finish(pool, {})

    def mk(x, y):
        body = {"client_request_id": x + y, "base_run_id": x, "candidate_run_id": y}
        return api.post("/v1/comparisons", json=body)

    assert mk(a["run_id"], b["run_id"]).status_code == 422  # different suite versions
    r = mk(a["run_id"], c["run_id"])
    assert r.status_code == 422 and "not comparable" in r.json()["detail"]  # different budgets


def test_concurrent_identical_requests_are_idempotent_not_500(api):
    import threading

    api2 = api  # one shared client; the server handles the requests concurrently
    _suite(api)
    agent = _agent(api)
    codes, ids = [], []

    def go():
        r = _run(api2, agent, "race-1")
        codes.append(r.status_code)
        ids.append(r.json().get("run_id"))

    threads = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert set(codes) <= {200, 201} and codes.count(201) == 1 and len(set(ids)) == 1
    # same race for suite import and agent registration
    body = syn.import_body(version="race")
    out = []
    threads = [
        threading.Thread(
            target=lambda: out.append(api.post("/v1/suites/import", json=body).status_code)
        )
        for _ in range(8)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert set(out) <= {200, 201} and out.count(201) == 1


def test_artifact_kind_is_validated_and_infra_detail_is_redacted(api, pool):
    _suite(api)
    run = _run(api, _agent(api), "art-1", task_ids=["t00"]).json()
    trial = api.get(f"/v1/runs/{run['run_id']}/trials").json()["trials"][0]["trial_id"]
    assert api.get(f"/v1/trials/{trial}/artifacts/..%2Fsecret").status_code in (404, 422)
    assert api.get(f'/v1/trials/{trial}/artifacts/Bad"Name').status_code == 404
    from proving_ground.sandbox import redact

    text = redact(
        "OperationalError: postgresql://pg:hunter2@db:5432/pg Bearer abcdefghijklmnop sk-abcdefghijklmnop"
    )
    assert "hunter2" not in text and "abcdefghijklmnop" not in text


def test_list_routes_for_suites_agents_policies(api):
    _agent(api)
    api.post("/v1/suites/import", json=syn.import_body())
    pol = api.post("/v1/policies", json=POLICY | {"name": "p-list"})
    assert pol.status_code in (200, 201), pol.text
    for name, key in (("suites", "suite_id"), ("agents", "agent_id"), ("policies", "policy_id")):
        r = api.get(f"/v1/{name}", params={"limit": 5})
        assert r.status_code == 200 and r.json()["schema_version"] == 1
        assert len(r.json()[name]) >= 1 and key in r.json()[name][0]
    assert api.get("/v1/policies/p-list").json()["policy_id"] == "p-list"
    assert api.get("/v1/policies/missing").status_code == 404
    assert api.get("/v1/agents", params={"limit": 0}).status_code == 422
