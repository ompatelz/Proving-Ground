"""Image-bound execution end to end: real Docker, real PostgreSQL, real worker.

The "repo image" is built locally (python:3.12-slim + a tiny buggy repo at /repo + a trusted scorer
at /opt, outside the repo tree). Nothing is pulled and no provider is called."""

import json
import subprocess
import tempfile
import textwrap
import time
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
    import json, os, sys, unittest
    repo = os.environ["PG_REPO"]
    sys.path.insert(0, repo)
    cases = []
    class Result(unittest.TextTestResult):
        def _rec(self, test, status):
            module, _, method = test.id().rsplit(".", 2)[0], None, test.id().rsplit(".", 1)[1]
            cases.append({"name": module.replace(".", "/") + ".py::" + method, "status": status})
        def addSuccess(self, test): self._rec(test, "passed")
        def addFailure(self, test, err): self._rec(test, "failed")
        def addError(self, test, err): self._rec(test, "error")
        def addSkip(self, test, reason): self._rec(test, "skipped")
    suite = unittest.defaultTestLoader.discover(repo + "/tests", top_level_dir=repo)
    unittest.TextTestRunner(resultclass=Result, stream=open("/dev/null", "w")).run(suite)
    json.dump(cases, open("/tmp/pg_cases.json", "w"))
    """
)
PROBE_PY = textwrap.dedent(
    """\
    import json, os
    cases = []
    def attempt(path):
        try:
            with open(path, "w") as handle:
                handle.write("x")
            return True
        except OSError:
            return False
    outside = not attempt("/repo/evil") and not attempt("/etc/evil")
    cases.append({"name": "probe::outside_writes_fail", "status": "passed" if outside else "failed"})
    cases.append({"name": "probe::workspace_writable",
                  "status": "passed" if attempt(os.environ["PG_REPO"] + "/ok") else "failed"})
    written, blocked = 0, False
    try:
        with open(os.environ["PG_REPO"] + "/big", "wb") as handle:
            while written < 400 * 2**20:
                handle.write(bytes(2**20))
                handle.flush()
                written += 2**20
    except OSError:
        blocked = True
    capped = blocked and written <= 130 * 2**20  # 256 MB memory cap -> 128 MB scratch
    cases.append({"name": "probe::scratch_capped", "status": "passed" if capped else "failed"})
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
        (root / "probe.py").write_bytes(PROBE_PY.encode())
        (root / "Dockerfile").write_text(
            "FROM python:3.12-slim\n"
            f"LABEL pg.base_commit={BASE}\n"
            "COPY repo /repo\nCOPY pg_score.py /opt/pg_score.py\nCOPY probe.py /opt/probe.py\n"
        )
        tag = "pg-bound-test:1"
        subprocess.run(["docker", "build", "-q", "-t", tag, str(root)], check=True)
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return "pg-bound-test@" + out.stdout.strip()


def _suite(
    image,
    *,
    missing_case=False,
    base=BASE,
    command="python /opt/pg_score.py",
    f2p=None,
    p2p=("tests/test_old.py::test_neg",),
    timeout=60,
    memory=256,
):
    f2p = f2p or [
        "tests/test_calc.py::test_missing" if missing_case else "tests/test_calc.py::test_add"
    ]
    tasks = [
        {
            "task_id": f"b{i}",
            "repo": "o/r",
            "base_commit": base,
            "issue_text": "add() subtracts",
            "environment": {"image": image, "setup_steps": []},
            "scoring": {
                "command": command,
                "fail_to_pass": list(f2p),
                "pass_to_pass": list(p2p),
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
        limits=TaskLimits(timeout, 1, memory, 64, 1.0, 50_000),
    )


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


SCORER = {"id": "trusted-v1", "command": "unused"}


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


def _gold(api, pool, ctl_seconds=240):
    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=ctl_seconds)
    return _results(pool, ctl["gold_run_id"])


PASS_CASES = ["tests/test_calc.py::test_add"]


@pytest.mark.docker
def test_noisy_scorer_output_is_bounded_and_scoring_still_completes(api, pool, image):
    noisy = "python -c \"import sys\nfor _ in range(600): sys.stdout.write('x'*1000000)\"; python /opt/pg_score.py"
    _bind(api, _suite(image, command=noisy))  # 600 MB of output against a 256 MB memory cap
    gold = _gold(api, pool)
    assert {v[:2] for v in gold.values()} == {("completed", True)}, gold


@pytest.mark.docker
def test_endless_output_times_out_promptly(api, pool, image):
    endless = "python -c \"while True: print('y' * 1000)\""
    _bind(api, _suite(image, command=endless, timeout=8))
    start = time.monotonic()
    gold = _gold(api, pool, 120)
    assert time.monotonic() - start < 100
    assert {v[:2] for v in gold.values()} == {("completed", False)}
    assert all("time limit" in v[2] for v in gold.values()), gold


@pytest.mark.docker
@pytest.mark.parametrize(
    ("tail", "expect"),
    [("exit 1", "exit=1"), ("kill -9 $$", "exit=-9")],
)
def test_nonzero_or_killed_scorer_cannot_resolve_even_with_all_passed_cases(
    api, pool, image, tail, expect
):
    _bind(api, _suite(image, command=f"python /opt/pg_score.py; {tail}"))
    gold = _gold(api, pool)
    assert {v[:2] for v in gold.values()} == {("completed", False)}, gold
    assert all(expect in v[2] for v in gold.values()), gold


@pytest.mark.docker
def test_scoring_root_is_read_only_and_scratch_is_capped(api, pool, image):
    probe = ["probe::outside_writes_fail", "probe::workspace_writable", "probe::scratch_capped"]
    _bind(api, _suite(image, command="python /opt/probe.py", f2p=probe, p2p=()))
    gold = _gold(api, pool)
    assert {v[:2] for v in gold.values()} == {("completed", True)}, gold


def test_bind_rejects_scorer_image_that_is_not_the_task_image_and_unsupported_limits(api, image):
    suite = _suite(image)
    other = SCORER | {"image": "pg/scorer@sha256:" + "b" * 64}
    r = api.post(
        "/v1/suites/bind",
        json={
            "suite": suite,
            "expected_suite_hash": suite["suite_hash"],
            "images": {},
            "scorer": other,
        },
    )
    assert r.status_code == 422 and "scorer.image" in r.text
    tiny = _suite(image, memory=32)
    r = api.post(
        "/v1/suites/bind",
        json={
            "suite": tiny,
            "expected_suite_hash": tiny["suite_hash"],
            "images": {},
            "scorer": SCORER,
        },
    )
    assert r.status_code == 422 and "memory_mb" in r.text
    same = SCORER | {"image": image}  # equal to the executed image is accepted
    r = api.post(
        "/v1/suites/bind",
        json={
            "suite": suite,
            "expected_suite_hash": suite["suite_hash"],
            "images": {},
            "scorer": same,
        },
    )
    assert r.status_code == 201, r.text
    plan = api.get("/v1/bound-suites/bound-e2e").json()["plans"][0]["plan"]
    assert plan["scorer"]["image"] == image and plan["scorer"]["image_source"] == "task_image"
