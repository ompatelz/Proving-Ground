"""F18: optional bounded scorer reruns. The first score stays authoritative; reruns are appended."""

import dataclasses

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import BASE_AGENT, run_server
from test_api import R, W
from test_worker import drain

from proving_ground import synthetic_suite as syn
from proving_ground import worker
from proving_ground.api import create_app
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
    assert rr["flaky_trials"] == 0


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
