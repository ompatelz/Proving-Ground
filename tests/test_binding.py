"""Importer output bound to pinned execution plans; case enforcement; suite controls."""

import copy
import json

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server
from test_api import R, W, _agent, _finish, _run, _suite

from proving_ground.api import create_app
from proving_ground.binding import evaluate_cases
from proving_ground.importers import (
    SourceInfo,
    TaskLimits,
    TermsReview,
    import_custom_suite,
)

DIGEST = "repo/img@sha256:" + "a" * 64
SCORER = {"id": "trusted-v1", "command": "pytest -q"}


def _suite_dict(n=2):
    tasks = [
        {
            "task_id": f"c{i}",
            "repo": "o/r",
            "base_commit": "c" * 40,
            "issue_text": "fix it",
            "environment": {"image": DIGEST, "setup_steps": []},
            "scoring": {
                "command": "pytest -q",
                "fail_to_pass": ["tests/test_a.py::test_new"],
                "pass_to_pass": ["tests/test_a.py::test_old"],
                "test_files": {"tests/test_a.py": "SECRET_TEST_BODY"},
            },
            "tags": ["x"],
            "gold_patch": "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-a\n+SECRET_GOLD\n",
        }
        for i in range(n)
    ]
    raw = json.dumps({"schema": "pg-custom-suite/1", "tasks": tasks}).encode()
    return import_custom_suite(
        raw,
        suite_id="custom",
        suite_version="v1",
        source=SourceInfo(
            name="t",
            revision="r1",
            acquired_on="2026-12-01",
            terms_review=TermsReview("reviewed_permitted", "authored in-house", "me", "2026-12-01"),
        ),
        limits=TaskLimits(60, 1, 256, 64, 1.0, 50_000),
    )


def test_evaluate_cases_enforces_case_sets():
    ok = [{"name": "a", "status": "passed"}, {"name": "b", "status": "passed"}]
    assert evaluate_cases(["a"], ["b"], ok)["resolved"] is True
    assert evaluate_cases(["a"], ["b"], ok[:1])["missing"] == ["b"]  # missing is not success
    skipped = [{"name": "a", "status": "passed"}, {"name": "b", "status": "skipped"}]
    r = evaluate_cases(["a"], ["b"], skipped)
    assert r["resolved"] is False and r["not_passed"] == ["b"]
    for args in (
        ([], [], ok),  # nothing required: never vacuous
        (["a"], [], ok + [{"name": "a", "status": "failed"}]),  # contradictory duplicate
        (["a"], [], [{"name": "", "status": "passed"}]),
        (["a"], [], [{"name": "a", "status": "ok"}]),
        (["a"], [], [{"name": "a"}]),
        (["a"], [], "nope"),
        (["a", "a"], [], ok),
        (["a"], ["a"], ok),
        ("a", [], ok),
    ):
        with pytest.raises(ValueError):
            evaluate_cases(*args)


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=30)


def _body(suite, **kw):
    return {
        "suite": suite,
        "expected_suite_hash": suite["suite_hash"],
        "images": {},
        "scorer": SCORER,
    } | kw


@requires_platform
def test_bind_stores_plans_and_hides_gold_and_tests(api, pool):
    suite = _suite_dict()
    r = api.post("/v1/suites/bind", json=_body(suite))
    assert r.status_code == 201, r.text
    assert api.post("/v1/suites/bind", json=_body(suite)).status_code == 200  # idempotent
    view = api.get("/v1/bound-suites/custom", params={"version": "v1"})
    text = view.text
    assert "SECRET_GOLD" not in text and "SECRET_TEST_BODY" not in text and "test_patch" not in text
    body = view.json()
    assert body["executable"] is True and body["controls"]["controls_verified"] is False
    assert len(body["plans"]) == 2
    plan = body["plans"][0]["plan"]
    assert (
        plan["image"] == DIGEST
        and plan["scoring"]["fail_to_pass"]
        and plan["scorer"]["id"] == "trusted-v1"
    )
    with pool.connection() as c:
        h = c.execute("SELECT gold_patch, test_files FROM task_hidden").fetchall()
    assert len(h) == 2 and "SECRET_GOLD" in h[0]["gold_patch"]
    # different binding of the same version conflicts; immutability enforced by the database
    other = _body(suite, scorer=SCORER | {"command": "pytest -x"})
    assert (
        api.post("/v1/suites/bind", json=other).status_code == 200
    )  # same plans: command is per-task
    changed = copy.deepcopy(suite)
    changed["tasks"][0]["issue_text"] = "tampered"
    assert (
        api.post("/v1/suites/bind", json=_body(changed)).status_code == 422
    )  # hashes no longer recompute
    with pool.connection() as c, pytest.raises(Exception, match="immutable"):
        c.execute("DELETE FROM task_plans")


@requires_platform
def test_bind_rejects_unpinned_unknown_and_untrusted(api):
    suite = _suite_dict()
    assert (
        api.post("/v1/suites/bind", json=_body(suite, expected_suite_hash="0" * 64)).status_code
        == 422
    )
    bad = _body(suite, scorer=SCORER | {"image": "pg/scorer:latest"})  # unpinned
    assert api.post("/v1/suites/bind", json=bad).status_code == 422
    assert (
        api.post("/v1/suites/bind", json=_body(suite, images={"ghost": DIGEST})).status_code == 422
    )
    conflicting = _body(suite, images={"c0": "repo/other@sha256:" + "d" * 64})
    assert api.post("/v1/suites/bind", json=conflicting).status_code == 422
    assert api.post("/v1/suites/bind", json={"suite": suite}).status_code == 422
    ro = httpx.Client(base_url=str(api.base_url), headers={"Authorization": f"Bearer {R}"})
    assert ro.post("/v1/suites/bind", json=_body(suite)).status_code == 403


@requires_platform
def test_runs_on_bound_suites_need_verified_controls(api):
    suite = _suite_dict()
    assert api.post("/v1/suites/bind", json=_body(suite)).status_code == 201
    agent = _agent(api)["agent_id"]
    r = api.post(
        "/v1/runs",
        json={
            "client_request_id": "bound-1",
            "agent": {"agent_id": agent},
            "suite": {"suite_id": "custom", "version": "v1"},
            "seeds": [0],
            "scorer_version": "s",
            "analysis_version": "a",
        },
    )
    assert r.status_code == 409 and "controls" in r.text, r.text


@requires_platform
def test_controls_gate_suite_versions(api, pool):
    _suite(api)
    agent_gold, agent_empty = (
        _agent(api, name="gold", sha="1" * 40),
        _agent(api, name="empty", sha="2" * 40),
    )
    gold = _run(api, agent_gold, "g1").json()
    empty = _run(api, agent_empty, "e1").json()
    tasks = {f"t{i:02d}" for i in range(12)}
    ctl = {
        "suite_id": "big",
        "version": "v1",
        "gold_run_id": gold["run_id"],
        "empty_run_id": empty["run_id"],
    }
    assert api.post("/v1/suites/controls", json=ctl).status_code == 409  # not finished
    _finish(pool, {gold["run_id"]: tasks, empty["run_id"]: set()})
    swapped = ctl | {"gold_run_id": empty["run_id"], "empty_run_id": gold["run_id"]}
    bad = api.post("/v1/suites/controls", json=swapped).json()
    assert bad["controls_attested"] is False and bad["gold"]["passed"] is False
    r = api.post(
        "/v1/suites/controls", json=ctl
    )  # a later attempt is not blocked by the failed one
    assert r.status_code == 200 and r.json()["controls_attested"] is True, r.text
    assert r.json()["controls_verified"] is False  # attested outcomes, role not proven
    view = api.get("/v1/suites/big").json()
    assert view["controls_attested"] is True and view["controls_verified"] is False
    assert view["controls_evidence"] == {"gold": gold["run_id"], "empty": empty["run_id"]}
    with pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM suite_controls").fetchone()["n"] == 4
        assert c.execute("SELECT detail FROM suite_controls").fetchone()["detail"][
            "agent_config_hash"
        ]
    assert api.post("/v1/suites/controls", json=ctl | {"gold_run_id": "nope"}).status_code == 422


@requires_platform
def test_migration_0004_applies_to_a_database_already_at_a_later_version(db_url):
    """Upgrade path: a DB that applied 0001-0003 and 0010 but not 0004 gains 0004 safely."""
    import psycopg

    from proving_ground import db

    db.migrate(db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        c.execute("DROP TABLE suite_controls, task_hidden, task_plans, bound_suites")
        c.execute("DELETE FROM schema_migrations WHERE version=4")
    assert db.migrate(db_url) == [4]
    assert db.migrate(db_url) == []


@requires_platform
def test_migrations_apply_in_any_missing_order_and_clean(db_url):
    import psycopg

    from proving_ground import db

    with psycopg.connect(db_url, autocommit=True) as c:
        versions = [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY 1")]
        assert versions == sorted(versions) and {4, 10, 30} <= set(versions)
        c.execute("ALTER TABLE agents DROP CONSTRAINT agents_adapter_check")
        c.execute("ALTER TABLE agents ADD CONSTRAINT agents_adapter_check CHECK (adapter='mock')")
        c.execute("DELETE FROM schema_migrations WHERE version=30")
    assert db.migrate(db_url) == [30]
    with psycopg.connect(db_url, autocommit=True) as c:
        c.execute(
            "INSERT INTO agents VALUES ('x','n','1','control_gold','none','{}','none','0',now())"
        )


@requires_platform
def test_result_rows_use_each_task_own_scorer_environment(api, pool):
    from proving_ground import binding, bound_exec, leases
    from proving_ground.comparisons import result_rows

    img_a, img_b = "repo/a@sha256:" + "a" * 64, "repo/b@sha256:" + "b" * 64
    suite = _suite_dict()
    for task, image in zip(suite["tasks"], (img_a, img_b), strict=True):
        task["environment"]["image"] = image
    from proving_ground.importers._common import seal

    seal(suite)
    assert api.post("/v1/suites/bind", json=_body(suite)).status_code == 201
    with pool.connection() as c:
        ctl = binding.start_control_runs(c, "custom", "v1")

    # score exactly one c0 trial per run with its own recorded identity; leave the rest queued
    seen = set()
    while len(seen) < 2:
        with pool.connection() as c:
            claim = leases.claim(c, "w", 60)
        if claim["task_id"] == "c1":
            continue
        prov_image = (
            img_a if claim["run_id"] == ctl["gold_run_id"] else "mismatched/x@sha256:" + "f" * 64
        )
        with pool.connection() as c:
            leases.complete(c, claim["trial_id"], claim["attempt_no"], claim["token"], "completed",
                            True, "d", [], {"scorer_image": prov_image, "scorer_runner_hash": "h"}, {}, 5)  # fmt: skip
        seen.add(claim["run_id"])
    with pool.connection() as c:
        gold, empty = result_rows(c, ctl["gold_run_id"]), result_rows(c, ctl["empty_run_id"])
    by_task = {}
    for row in gold:
        by_task.setdefault(row["task_hash"], row)
    envs = sorted(r["environment"] for r in gold)
    assert envs == sorted(
        [f"{img_a}|h", f"{img_b}|{bound_exec.RUNNER_HASH}"]
    )  # unscored c1 -> own image
    assert next(r for r in empty if r["status"] == "completed")["environment"] != f"{img_a}|h"
