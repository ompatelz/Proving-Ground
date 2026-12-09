"""Image-bound execution end to end: real Docker, real PostgreSQL, real worker.

The "repo image" is built locally (python:3.12-slim + a tiny buggy repo at /repo + a trusted scorer
at /opt, outside the repo tree). Nothing is pulled and no provider is called."""

import json
import subprocess
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server
from test_api import R, W
from test_worker import drain

from proving_ground.api import create_app
from proving_ground.importers import SourceInfo, TaskLimits, TermsReview, import_custom_suite

pytestmark = requires_platform
BASE = "c" * 40
SCORER_PY = textwrap.dedent(
    """\
    import json, sys, unittest
    sys.path.insert(0, "/repo")
    cases = []
    class Result(unittest.TextTestResult):
        def _rec(self, test, status):
            module, _, method = test.id().rsplit(".", 2)[0], None, test.id().rsplit(".", 1)[1]
            cases.append({"name": module.replace(".", "/") + ".py::" + method, "status": status})
        def addSuccess(self, test): self._rec(test, "passed")
        def addFailure(self, test, err): self._rec(test, "failed")
        def addError(self, test, err): self._rec(test, "error")
        def addSkip(self, test, reason): self._rec(test, "skipped")
    suite = unittest.defaultTestLoader.discover("/repo/tests", top_level_dir="/repo")
    unittest.TextTestRunner(resultclass=Result, stream=open("/dev/null", "w")).run(suite)
    json.dump(cases, open("/tmp/pg_cases.json", "w"))
    """
)
BUGGY = "def add(a, b):\n    return a - b\n# end\n"
FIXED = "def add(a, b):\n    return a + b\n# end\n"
GOLD = (
    "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1,3 +1,3 @@\n"
    " def add(a, b):\n-    return a - b\n+    return a + b\n # end\n"
)
HIDDEN_TEST = (
    "import unittest\nfrom calc import add\n"
    "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
)
OLD_TEST = (
    "import unittest\nfrom util import neg\n"
    "class T(unittest.TestCase):\n    def test_neg(self):\n        self.assertEqual(neg(1), -1)\n"
)


@pytest.fixture(scope="module")
def image():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "repo" / "tests").mkdir(parents=True)
        (root / "repo" / "calc.py").write_bytes(BUGGY.encode())
        (root / "repo" / "util.py").write_text("def neg(x):\n    return -x\n")
        (root / "repo" / "tests" / "__init__.py").write_bytes(b"")
        (root / "repo" / "tests" / "test_old.py").write_bytes(OLD_TEST.encode())
        (root / "pg_score.py").write_bytes(SCORER_PY.encode())
        (root / "Dockerfile").write_text(
            "FROM python:3.12-slim\n"
            f"LABEL pg.base_commit={BASE}\n"
            "COPY repo /repo\nCOPY pg_score.py /opt/pg_score.py\n"
        )
        tag = "pg-bound-test:1"
        subprocess.run(["docker", "build", "-q", "-t", tag, str(root)], check=True)
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return "pg-bound-test@" + out.stdout.strip()


def _suite(image, *, missing_case=False, base=BASE):
    f2p = "tests/test_calc.py::test_missing" if missing_case else "tests/test_calc.py::test_add"
    tasks = [
        {
            "task_id": f"b{i}",
            "repo": "o/r",
            "base_commit": base,
            "issue_text": "add() subtracts",
            "environment": {"image": image, "setup_steps": []},
            "scoring": {
                "command": "python /opt/pg_score.py",
                "fail_to_pass": [f2p],
                "pass_to_pass": ["tests/test_old.py::test_neg"],
                "test_files": {"tests/test_calc.py": HIDDEN_TEST},
            },
            "tags": ["bound"],
            "gold_patch": GOLD,
        }
        for i in range(2)
    ]
    return import_custom_suite(
        json.dumps({"schema": "pg-custom-suite/1", "tasks": tasks}).encode(),
        suite_id="bound-e2e",
        suite_version="v1",
        source=SourceInfo(
            name="t",
            revision="r1",
            acquired_on="2026-12-01",
            terms_review=TermsReview("reviewed_permitted", "in-house", "me", "2026-12-01"),
        ),  # fmt: skip
        limits=TaskLimits(60, 1, 256, 64, 1.0, 50_000),
    )


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


SCORER = {"id": "trusted-v1", "image": "pg/scorer@sha256:" + "b" * 64, "command": "unused"}


def _bind(api, suite):
    r = api.post(
        "/v1/suites/bind",
        json={
            "suite": suite,
            "expected_suite_hash": suite["suite_hash"],
            "images": {},
            "scorer": SCORER,
        },
    )
    assert r.status_code == 201, r.text


def _agent(api, patches, name="m"):
    r = api.post(
        "/v1/agents",
        json={
            "name": name, "version": "1", "adapter": "mock", "image": "python:3.12-slim",
            "model": "m", "source_revision": "a" * 40, "config": {"patches": patches},
        },
    )  # fmt: skip
    return r.json()["agent_id"]


def _run(api, agent_id, rid):
    return api.post(
        "/v1/runs",
        json={
            "client_request_id": rid, "agent": {"agent_id": agent_id},
            "suite": {"suite_id": "bound-e2e", "version": "v1"}, "seeds": [0],
            "scorer_version": "s", "analysis_version": "a",
        },
    )  # fmt: skip


def _results(pool, run_id):
    with pool.connection() as c:
        return {
            r["task_id"]: (r["status"], r["resolved"], r["detail"])
            for r in c.execute(
                "SELECT t.task_id, t.status, r.resolved, r.detail FROM trials t JOIN results r"
                " USING (trial_id) WHERE t.run_id=%s",
                (run_id,),
            )
        }


@pytest.mark.docker
def test_controls_gate_then_agents_are_scored_by_hidden_tests(api, pool, image):
    _bind(api, _suite(image))
    patches_ok = {f"b{i}": [["calc.py", FIXED]] for i in range(2)}
    good = _agent(api, patches_ok)
    refused = _run(api, good, "before-controls")
    assert refused.status_code == 409 and "controls" in refused.text  # gated until verified

    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    assert api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json() == ctl
    drain(pool, seconds=240)
    gold, empty = _results(pool, ctl["gold_run_id"]), _results(pool, ctl["empty_run_id"])
    assert {v[:2] for v in gold.values()} == {("completed", True)}, gold
    assert {v[:2] for v in empty.values()} == {("completed", False)}, empty
    state = api.post(
        "/v1/suites/controls",
        json={
            "suite_id": "bound-e2e",
            "version": "v1",
            **{k: ctl[k] for k in ("gold_run_id", "empty_run_id")},
        },
    ).json()
    assert state["controls_verified"] is True and state["controls_attested"] is True

    ok = _run(api, good, "after-controls")
    assert ok.status_code == 201, ok.text
    tamper = {  # fixes nothing and overwrites the hidden test file with an always-passing one
        "b0": [
            [
                "tests/test_calc.py",
                "import unittest\nclass T(unittest.TestCase):\n    def test_add(self): pass\n",
            ]
        ],
        "b1": [["../escape.py", "x"]],
    }
    bad = _run(api, _agent(api, tamper, "tamper"), "tamper-run")
    drain(pool, seconds=240)
    assert {v[:2] for v in _results(pool, ok.json()["run_id"]).values()} == {("completed", True)}
    res = _results(pool, bad.json()["run_id"])
    assert res["b0"][:2] == ("completed", False)  # hidden tests restored: tampering gains nothing
    assert res["b1"][0] == "agent_error" and "unsafe path" in res["b1"][2]
    with pool.connection() as c:
        prov = c.execute(
            "SELECT provenance FROM results JOIN trials USING (trial_id) WHERE run_id=%s LIMIT 1",
            (ok.json()["run_id"],),
        ).fetchone()["provenance"]
    assert prov["plan_hash"] and prov["task_image"] == image and prov["submission_role"] == "agent"


@pytest.mark.docker
def test_required_cases_missing_from_the_report_never_resolve(api, pool, image):
    _bind(api, _suite(image, missing_case=True))
    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=240)
    gold = _results(pool, ctl["gold_run_id"])
    assert {v[:2] for v in gold.values()} == {("completed", False)}  # even the gold patch fails
    assert "missing=['tests/test_calc.py::test_missing']" in next(iter(gold.values()))[2]
    state = api.post(
        "/v1/suites/controls",
        json={
            "suite_id": "bound-e2e",
            "version": "v1",
            **{k: ctl[k] for k in ("gold_run_id", "empty_run_id")},
        },
    ).json()
    assert state["controls_verified"] is False and state["gold"]["passed"] is False


@pytest.mark.docker
def test_unpinned_or_mismatched_images_are_scorer_errors_not_agent_failures(api, pool, image):
    _bind(api, _suite("pg-bound-test@sha256:" + "e" * 64))  # digest not present locally
    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=120)
    res = _results(pool, ctl["gold_run_id"])
    assert {v[0] for v in res.values()} == {"scorer_error"}
    assert all("not present locally" in v[2] for v in res.values())
