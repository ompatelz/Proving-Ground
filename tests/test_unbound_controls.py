"""F5 for unbound suites: trusted controls policy, gating of runs, comparisons and gates.

Docker-backed tests use the synthetic suite, a real worker and fresh scorer containers."""

import copy

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import BASE_AGENT, run_server
from test_api import POLICY, R, W
from test_worker import drain

from proving_ground import comparisons
from proving_ground import synthetic_suite as syn
from proving_ground.api import create_app

pytestmark = requires_platform


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


def _import(api, version="v1", policy="required", sid="uc"):
    r = api.post("/v1/suites/import", json=syn.import_body(sid, version, controls_policy=policy))
    assert r.status_code in (200, 201), r.text
    return r.json()


def _agent(api, name, patches):
    r = api.post(
        "/v1/agents",
        json={
            "name": name,
            "version": "1",
            "adapter": "mock",
            **BASE_AGENT,
            "config": {"patches": patches},
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def _run(api, agent, rid, version="v1", sid="uc"):
    return api.post(
        "/v1/runs",
        json={
            "client_request_id": rid,
            "agent": {"agent_id": agent["agent_id"]},
            "suite": {"suite_id": sid, "version": version},
            "seeds": [0],
            "scorer_version": "s1",
            "analysis_version": "a1",
        },
    )


def _record(api, ctl, version="v1", sid="uc"):
    r = api.post(
        "/v1/suites/controls",
        json={
            "suite_id": sid,
            "version": version,
            "gold_run_id": ctl["gold_run_id"],
            "empty_run_id": ctl["empty_run_id"],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_import_policy_is_explicit_and_validated(api):
    body = syn.import_body("uc", "v1", controls_policy="required")
    assert api.post("/v1/suites/import", json=body).status_code == 201
    view = api.get("/v1/suites/uc", params={"version": "v1"}).json()
    assert view["controls_policy"] == "required" and view["controls_verified"] is False
    assert "return a + b" not in str(view)
    # omitted policy means required, which needs gold for every task: no silent default of waived
    bare = {k: v for k, v in body.items() if k not in ("controls", "controls_policy")}
    assert api.post("/v1/suites/import", json=bare | {"version": "v2"}).status_code == 422
    waived_with_gold = syn.import_body("uc", "v3", "required") | {"controls_policy": "waived"}
    assert api.post("/v1/suites/import", json=waived_with_gold).status_code == 422
    bad_path = copy.deepcopy(syn.import_body("uc", "v4", "required"))
    bad_path["controls"]["gold"]["syn-add"] = [["tests/evil.py", "x"]]
    assert api.post("/v1/suites/import", json=bad_path).status_code == 422
    partial = copy.deepcopy(syn.import_body("uc", "v5", "required"))
    del partial["controls"]["gold"]["syn-add"]
    assert api.post("/v1/suites/import", json=partial).status_code == 422
    bogus = syn.import_body("uc", "v6") | {"controls_policy": "off"}
    assert api.post("/v1/suites/import", json=bogus).status_code == 422
    # same tasks, different policy: a published version never changes
    assert api.post("/v1/suites/import", json=body).status_code == 200
    flipped = syn.import_body("uc", "v1", controls_policy="waived")
    assert api.post("/v1/suites/import", json=flipped).status_code == 409


def test_waived_suite_never_verifies_and_cannot_start_controls(api):
    _import(api, policy="waived")
    view = api.get("/v1/suites/uc", params={"version": "v1"}).json()
    assert view["controls_policy"] == "waived" and view["controls_verified"] is False
    assert api.post("/v1/suites/uc/controls/run", params={"version": "v1"}).status_code == 409


@pytest.mark.docker
def test_writer_assertions_do_not_verify_and_waived_gates_withhold_pass(api, pool):
    _import(api, policy="waived")
    gold = syn.gold_patches()
    a, b = _agent(api, "gold-a", gold), _agent(api, "gold-b", gold)
    empty = _agent(api, "empty", {})
    runs = {n: _run(api, ag, n).json()["run_id"] for n, ag in (("a", a), ("b", b), ("e", empty))}
    drain(pool, seconds=240)
    # a writer can point controls at ordinary mock runs: attested at best, never verified
    state = _record(api, {"gold_run_id": runs["a"], "empty_run_id": runs["e"]})
    assert state["controls_attested"] is True and state["controls_verified"] is False
    pol = api.post("/v1/policies", json=POLICY | {"name": "p-waived", "min_pairs": 2}).json()
    comp = api.post(
        "/v1/comparisons",
        json={
            "client_request_id": "c-waived",
            "base_run_id": runs["a"],
            "candidate_run_id": runs["b"],
        },
    )
    assert comp.status_code == 201, comp.text  # waived suites stay comparable, but flagged
    assert comp.json()["controls"] == {
        "verified": False,
        "waived": True,
        "suites": [{"suite": "uc@v1", "policy": "waived", "verified": False}],
    }
    gate = api.post(
        "/v1/gates/check",
        json={"comparison_id": comp.json()["comparison_id"], "policy_id": pol["policy_id"]},
    ).json()
    assert gate["verdict"] != "pass" and gate["controls"]["verified"] is False


def test_pass_is_withheld_without_verified_controls(api, pool):
    _import(api, policy="waived")
    agent = _agent(api, "gold-a", syn.gold_patches())
    ra, rb = _run(api, agent, "x1").json()["run_id"], _run(api, agent, "x2").json()["run_id"]
    row = {"base_run_id": ra, "candidate_run_id": rb}
    with pool.connection() as c:
        out = comparisons._fail_closed(c, row, {"verdict": "pass", "reasons": ["quality pass"]})
        assert out["verdict"] == "inconclusive"
        assert out["reasons"][-1].startswith("controls not verified")
        fail = {"verdict": "fail", "reasons": []}
        assert comparisons._fail_closed(c, row, fail) == fail  # only a claim of success is withheld


@pytest.mark.docker
def test_trusted_controls_gate_runs_comparisons_and_gates(api, pool):
    _import(api, "v1")
    gold = syn.gold_patches()
    agent_a, agent_b = _agent(api, "gold-a", gold), _agent(api, "gold-b", gold)
    refused = _run(api, agent_a, "pre-controls")
    assert refused.status_code == 409 and "controls" in refused.text  # no trusted evidence yet
    ctl = api.post("/v1/suites/uc/controls/run", params={"version": "v1"}).json()
    assert api.post("/v1/suites/uc/controls/run", params={"version": "v1"}).json() == ctl
    drain(pool, seconds=240)
    state = _record(api, ctl)
    assert state["controls_verified"] is True and state["controls_policy"] == "required"
    assert state["gold"]["agent_adapter"] == "control_gold"  # provenance: server-created agent
    assert state["empty"]["agent_adapter"] == "control_empty"
    assert state["controls_verified_evidence"] == {
        "gold": ctl["gold_run_id"],
        "empty": ctl["empty_run_id"],
    }
    with pool.connection() as c:
        rows = c.execute(
            "SELECT r.resolved FROM results r JOIN trials t USING (trial_id) WHERE t.run_id=%s",
            (ctl["gold_run_id"],),
        ).fetchall()
    assert len(rows) == 4 and all(r["resolved"] for r in rows)  # gold genuinely scored by Docker
    ra, rb = _run(api, agent_a, "a"), _run(api, agent_b, "b")
    assert ra.status_code == 201 and rb.status_code == 201, (ra.text, rb.text)
    drain(pool, seconds=240)
    pol = api.post("/v1/policies", json=POLICY | {"name": "p-req", "min_pairs": 2}).json()
    comp = api.post(
        "/v1/comparisons",
        json={
            "client_request_id": "c-req",
            "base_run_id": ra.json()["run_id"],
            "candidate_run_id": rb.json()["run_id"],
        },
    ).json()
    assert comp["controls"]["verified"] is True and comp["controls"]["waived"] is False
    gate = api.post(
        "/v1/gates/check",
        json={"comparison_id": comp["comparison_id"], "policy_id": pol["policy_id"]},
    ).json()
    assert gate["controls"]["verified"] is True
    assert not any("controls not verified" in r for r in gate["reasons"])
    with pool.connection() as c:  # a genuine pass stays a pass when controls are verified
        row = c.execute(
            "SELECT * FROM comparisons WHERE comparison_id=%s", (comp["comparison_id"],)
        ).fetchone()
        assert (
            comparisons._fail_closed(c, row, {"verdict": "pass", "reasons": []})["verdict"]
            == "pass"
        )
    # stale/other-version evidence does not carry over: v2 has its own policy and evidence
    _import(api, "v2")
    assert _run(api, agent_a, "v2-run", version="v2").status_code == 409


@pytest.mark.docker
def test_failed_gold_control_fails_closed(api, pool):
    body = syn.import_body("uc", "v1", controls_policy="required")
    body["controls"]["gold"]["syn-add"] = [["solution.py", "def add(a, b):\n    return 0\n"]]
    assert api.post("/v1/suites/import", json=body).status_code == 201
    ctl = api.post("/v1/suites/uc/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=240)
    state = _record(api, ctl)
    assert state["gold"]["passed"] is False and state["controls_verified"] is False
    gold = _agent(api, "gold-a", syn.gold_patches())
    assert _run(api, gold, "after-failed").status_code == 409
