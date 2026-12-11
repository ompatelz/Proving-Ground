"""F18: optional bounded scorer reruns. The first score stays authoritative; reruns are appended."""

import dataclasses

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import BASE_AGENT, run_server
from test_api import R, W
from test_worker import drain

from proving_ground import leases, sandbox, worker
from proving_ground import synthetic_suite as syn
from proving_ground.api import create_app
from proving_ground.contracts import fingerprint
from proving_ground.scorer import DockerScorer

pytestmark = requires_platform


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


def _start(api, reruns=None, rid="r"):
    api.post("/v1/suites/import", json=syn.import_body("rr", "v1")).raise_for_status()
    agent = api.post(
        "/v1/agents",
        json={
            "name": "gold",
            "version": "1",
            "adapter": "mock",
            **BASE_AGENT,
            "config": {"patches": syn.gold_patches()},
        },
    ).json()
    body = {
        "client_request_id": rid,
        "agent": {"agent_id": agent["agent_id"]},
        "suite": {"suite_id": "rr", "version": "v1"},
        "seeds": [0],
        "scorer_version": "s1",
        "analysis_version": "a1",
    }
    if reruns is not None:
        body["scorer_reruns"] = reruns
    return api.post("/v1/runs", json=body)


@pytest.mark.parametrize("bad", [-1, 4, True, "2", 1.5])
def test_rerun_count_is_validated_and_bounded(api, bad):
    assert _start(api, bad).status_code == 422


def _flaky(api, run_id):
    return api.get(f"/v1/runs/{run_id}/flakiness").json()["scorer_reruns"]


@pytest.mark.docker
def test_reruns_are_off_by_default_and_deterministic_scorer_is_not_flaky(api, pool):
    off = _start(api, None, "off").json()
    drain(pool, seconds=240)
    assert _flaky(api, off["run_id"]) == {
        **_flaky(api, off["run_id"]),
        "configured": 0,
        "observations": 0,
        "flaky_trials": 0,
    }
    on = _start(api, 2, "on")
    assert on.status_code == 201, on.text
    drain(pool, seconds=240)
    rr = _flaky(api, on.json()["run_id"])
    assert rr["configured"] == 2 and rr["trials_rerun"] == 4 and rr["observations"] == 8
    assert rr["flaky_trials"] == 0 and rr["stable_trials"] == 4 and rr["incomplete_trials"] == 0


@pytest.mark.docker
def test_intermittent_scorer_is_flagged_without_changing_the_first_result(api, pool, monkeypatch):
    calls: dict[str, int] = {}

    class Intermittent(DockerScorer):
        def score(self, task, submission):
            calls[task.task_id] = n = calls.get(task.task_id, 0) + 1
            score = super().score(task, submission)
            if task.task_id == "syn-add" and n == 2:  # the first rerun disagrees
                return dataclasses.replace(score, resolved=False)
            return score

    monkeypatch.setattr(worker, "DockerScorer", Intermittent)
    run = _start(api, 2, "flaky").json()
    drain(pool, seconds=240)
    rr = _flaky(api, run["run_id"])
    assert rr["flaky_trials"] == 1 and rr["flaky"][0]["task_id"] == "syn-add"
    assert [x["resolved"] for x in rr["flaky"][0]["reruns"]] == [False, True]
    assert rr["flaky"][0]["first_resolved"] is True  # authoritative first result unchanged
    results = api.get(f"/v1/runs/{run['run_id']}/results").json()["results"]
    assert all(r["resolved"] is True for r in results)
    with pool.connection() as c:  # append-only: observations cannot be rewritten
        with pytest.raises(Exception, match="immutable|forbid|append"):
            c.execute("UPDATE scorer_reruns SET resolved=true")


def _docker(*args):
    import subprocess

    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)


@pytest.mark.docker
def test_scorer_tag_moved_mid_trial_cannot_change_or_misreport_what_ran(api, pool, monkeypatch):
    alias, other = "pg-moved-scorer:t", "postgres:17-alpine"
    real_id = _docker("image", "inspect", "--format", "{{.Id}}", "python:3.12-slim").stdout.strip()
    assert (
        real_id.startswith("sha256:") and _docker("tag", "python:3.12-slim", alias).returncode == 0
    )
    seen, moved = [], []

    class Moving(DockerScorer):
        def score(self, task, submission):
            seen.append(self.image)
            score = super().score(task, submission)
            if not moved:  # the tag moves to a different image right after the FIRST execution
                moved.append(_docker("tag", other, alias).returncode)
            return score

    monkeypatch.setattr(worker, "DockerScorer", Moving)
    try:
        api.post("/v1/suites/import", json=syn.import_body("rr", "v1")).raise_for_status()
        agent = api.post(
            "/v1/agents",
            json={"name": "gold", "version": "1", "adapter": "mock", **BASE_AGENT,
                  "config": {"patches": syn.gold_patches()}},
        ).json()  # fmt: skip
        run = api.post(
            "/v1/runs",
            json={
                "client_request_id": "moved",
                "agent": {"agent_id": agent["agent_id"]},
                "suite": {"suite_id": "rr", "version": "v1"},
                "task_ids": ["syn-add"],
                "seeds": [0],
                "scorer_version": "s1",
                "analysis_version": "a1",
                "scorer_reruns": 2,
            },
        ).json()
        drain(pool, worker=worker.Worker(pool, poll_s=0.2, scorer_image=alias), seconds=240)
    finally:
        _docker("rmi", alias)  # untags only this exact alias
    assert moved == [0] and seen == [real_id] * 3  # first score and both reruns ran the pinned ID
    with pool.connection() as c:
        prov = c.execute(
            "SELECT provenance FROM results r JOIN trials t USING (trial_id) WHERE t.run_id=%s",
            (run["run_id"],),
        ).fetchone()["provenance"]
        envs = {r["environment"] for r in c.execute("SELECT environment FROM scorer_reruns")}
    assert prov["scorer_image"] == alias and prov["scorer_image_id"] == real_id
    assert envs == {f"{alias}|{real_id}|{prov['scorer_runner_hash']}"}
    rr = _flaky(api, run["run_id"])
    assert rr["stable_trials"] == 1 and rr["flaky_trials"] == 0 and rr["not_comparable_trials"] == 0


@pytest.mark.docker
def test_missing_observations_are_incomplete_not_stable(api, pool, monkeypatch):
    original = worker.Worker._rescore

    def truncated(self, *a, **k):
        return original(self, *a, **k)[:1]  # as if the second rerun never ran

    monkeypatch.setattr(worker.Worker, "_rescore", truncated)
    run = _start(api, 2, "short").json()
    drain(pool, seconds=240)
    rr = _flaky(api, run["run_id"])
    assert rr["incomplete_trials"] == 4 and rr["stable_trials"] == 0 and rr["observations"] == 4


def test_rerun_case_names_are_redacted_but_identity_is_canonical():
    secret = "pgtok-SECRET-123456"
    cases = (sandbox_case(f"test_{secret}", "passed"),)
    first = worker.Score("completed", True, "ok", cases)
    again = worker.Score("completed", True, f"echo {secret}", cases)
    obs = worker.Worker._rescore(
        None,
        {"spec": {"scorer_reruns": 1, "budgets": {"score_timeout_s": 30}}},
        first,
        lambda: again,
        {"hb": "ok"},
        (secret,),
        lambda: "env",
    )
    assert secret not in str(obs) and obs[0]["redacted"] is True
    assert obs[0]["cases_digest"] == fingerprint(sorted([(f"test_{secret}", "passed")]))
    cancelled = worker.Worker._rescore(
        None,
        {"spec": {"scorer_reruns": 2, "budgets": {"score_timeout_s": 30}}},
        first,
        lambda: again,
        {"hb": "cancel"},
        (),
        lambda: "env",
    )
    assert cancelled == []  # nothing recorded after a cancel or a lost lease


def sandbox_case(name, status):
    from proving_ground.scorer import CaseResult

    return CaseResult(name, status)


@pytest.mark.docker
def test_fenced_attempt_leaves_no_observations_and_retry_cannot_inherit_them(
    api, pool, monkeypatch
):
    real_complete, real_parse = leases.complete, sandbox.parse_submission
    fenced = {"done": False}

    def complete(conn, trial_id, attempt_no, *a, **k):
        if attempt_no == 1 and not fenced["done"]:  # lease lost right after the reruns ran
            fenced["done"] = trial_id
            raise leases.Fenced("forced")
        return real_complete(conn, trial_id, attempt_no, *a, **k)

    def parse(line, marker, secrets):
        if fenced["done"]:  # the retry fails before any scoring: agent_error
            raise ValueError("forced early failure")
        return real_parse(line, marker, secrets)

    monkeypatch.setattr(leases, "complete", complete)
    monkeypatch.setattr(sandbox, "parse_submission", parse)
    _start(api, 2, "fence")
    drain(pool, worker=worker.Worker(pool, poll_s=0.2, lease_s=3), seconds=300)
    assert fenced["done"]
    with pool.connection() as c:
        assert (
            c.execute(
                "SELECT count(*) n FROM scorer_reruns WHERE trial_id=%s", (fenced["done"],)
            ).fetchone()["n"]
            == 0
        )  # neither the fenced attempt nor its failed retry holds any observation
        final = c.execute(
            "SELECT status FROM results WHERE trial_id=%s", (fenced["done"],)
        ).fetchone()
    assert final["status"] == "agent_error"
