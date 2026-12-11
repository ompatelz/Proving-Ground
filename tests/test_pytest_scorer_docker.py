"""The pytest scorer inside a real task image: examples/pytest-bound, scored by the real worker.

Synthetic harness capability, not a benchmark: the repository, tests and gold patch are authored in
examples/pytest-bound. pytest is installed into the image at build time (network needed once; the
scoring container itself has none). Controls, agents, hidden-test restoration and exact case accounting
all go through the normal bound-execution path."""

import importlib.util
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server
from test_api import R, W
from test_bound_exec import SCORER, _agent, _results
from test_worker import drain

from proving_ground.api import create_app
from proving_ground.importers import SourceInfo, TaskLimits, TermsReview, import_custom_suite

pytestmark = [requires_platform, pytest.mark.docker]
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "pytest-bound"
_spec = importlib.util.spec_from_file_location("pytest_bound_make_suite", EXAMPLE / "make_suite.py")
make_suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_suite)
SUITE_ID, VERSION = "pytest-bound", "v1"
REQUIRED = make_suite.FAIL_TO_PASS + make_suite.PASS_TO_PASS
FIXED_CALC = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"


@pytest.fixture(scope="module")
def image():
    with tempfile.TemporaryDirectory() as d:
        context = Path(d)
        shutil.copytree(EXAMPLE / "repo", context / "examples" / "pytest-bound" / "repo")
        (context / "scorers").mkdir()
        shutil.copy(ROOT / "scorers" / "pg_pytest_score.py", context / "scorers")
        shutil.copy(EXAMPLE / "Dockerfile", context / "Dockerfile")
        tag = "pg-pytest-bound:1"
        subprocess.run(["docker", "build", "-q", "-t", tag, str(context)], check=True)
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag], capture_output=True, text=True, check=True
    )  # fmt: skip
    return "pg-pytest-bound@" + out.stdout.strip()


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


def _bind_example(api, image):
    suite = import_custom_suite(
        json.dumps(make_suite.build(image, task_count=1)).encode(),
        suite_id=SUITE_ID,
        suite_version=VERSION,
        source=SourceInfo(
            name="pytest-bound example",
            revision="r1",
            acquired_on="2026-12-01",
            terms_review=TermsReview(
                "reviewed_permitted", "in-house synthetic", "me", "2026-12-01"
            ),
        ),  # fmt: skip
        limits=TaskLimits(120, 1, 256, 64, 1.0, 50_000),
    )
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


def _run(api, agent_id, request_id):
    return api.post(
        "/v1/runs",
        json={
            "client_request_id": request_id,
            "agent": {"agent_id": agent_id},
            "suite": {"suite_id": SUITE_ID, "version": VERSION},
            "seeds": [0],
            "scorer_version": "s",
            "analysis_version": "a",
        },
    )


def _diff_agent(api, diffs, name):
    r = api.post(
        "/v1/agents",
        json={
            "name": name, "version": "1", "adapter": "mock", "image": "python:3.12-slim",
            "model": "m", "source_revision": "a" * 40, "config": {"diffs": diffs},
        },
    )  # fmt: skip
    assert r.status_code in (200, 201), r.text
    return r.json()["agent_id"]


def _add_diff(path, text):
    lines = text.splitlines()
    body = "".join(f"+{line}\n" for line in lines)
    head = f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
    return head + f"@@ -0,0 +1,{len(lines)} @@\n{body}"


def _delete_diff(path, text):
    lines = text.splitlines()
    body = "".join(f"-{line}\n" for line in lines)
    head = f"diff --git a/{path} b/{path}\ndeleted file mode 100644\n--- a/{path}\n+++ /dev/null\n"
    return head + f"@@ -1,{len(lines)} +0,0 @@\n{body}"


def _cases(pool, run_id):
    with pool.connection() as c:
        row = c.execute(
            "SELECT r.cases, r.resolved, r.detail FROM trials t JOIN results r USING (trial_id) WHERE t.run_id=%s",
            (run_id,),
        ).fetchone()
    return {c["name"]: c["status"] for c in row["cases"]}, row["resolved"], row["detail"]


def test_real_pytest_controls_and_exact_case_accounting(api, pool, image):
    _bind_example(api, image)
    ctl = api.post(f"/v1/suites/{SUITE_ID}/controls/run", params={"version": VERSION}).json()
    drain(pool, seconds=300)

    gold, gold_ok, gold_detail = _cases(pool, ctl["gold_run_id"])
    assert gold_ok is True, gold_detail
    assert gold == {
        **{name: "passed" for name in REQUIRED},
        "tests/test_util.py::test_not_run": "skipped",  # reported, and never counted as a pass
    }

    empty, empty_ok, detail = _cases(pool, ctl["empty_run_id"])
    assert empty_ok is False
    assert {n: s for n, s in empty.items() if n in make_suite.FAIL_TO_PASS} == {
        n: "failed" for n in make_suite.FAIL_TO_PASS
    }
    assert {empty[n] for n in make_suite.PASS_TO_PASS} == {"passed"}
    assert (
        "not_passed=['tests/test_calc.py::test_add', 'tests/test_calc.py::test_add_negative']"
        in detail
    )

    state = api.post(
        "/v1/suites/controls",
        json={
            "suite_id": SUITE_ID,
            "version": VERSION,
            **{k: ctl[k] for k in ("gold_run_id", "empty_run_id")},
        },
    ).json()
    assert state["controls_verified"] is True

    task = "pytest-calc-0"
    good = _run(api, _agent(api, {task: [["calc.py", FIXED_CALC]]}, "good"), "good").json()[
        "run_id"
    ]
    tamper = _run(
        api,  # fixes nothing, overwrites the hidden test with an always-passing one: it is restored
        _agent(api, {task: [["tests/test_calc.py", "def test_add(): pass\n"]]}, "tamper"),
        "tamper",
    ).json()["run_id"]
    shrink = _run(
        api,  # fixes add() but replaces the visible P2P tests with one test: the others are missing
        _agent(
            api,
            {task: [["calc.py", FIXED_CALC], ["tests/test_util.py", "def test_neg(): pass\n"]]},
            "shrink",
        ),
        "shrink",
    ).json()["run_id"]
    broken = _run(
        api,  # a syntax error: pytest cannot collect, so the scorer exits nonzero and nothing resolves
        _agent(api, {task: [["calc.py", "def add(:\n"]]}, "broken"),
        "broken",
    ).json()["run_id"]
    drain(pool, seconds=420)

    assert _cases(pool, good)[1] is True
    cases, ok, _ = _cases(pool, tamper)
    assert ok is False and cases["tests/test_calc.py::test_add"] == "failed"  # hidden test restored
    cases, ok, detail = _cases(pool, shrink)
    assert ok is False and "missing=" in detail and "test_clamp[0-0]" in detail
    assert "tests/test_util.py::TestScale::test_double" in detail
    assert not {
        n for n in make_suite.PASS_TO_PASS if n.startswith("tests/test_util.py::test_clamp")
    } & set(cases)
    status, ok, detail = _results(pool, broken)["pytest-calc-0"]
    assert (status, ok) == ("completed", False) and "scoring command exit=3" in detail
    assert "collection errors" in detail

    # The same task through real unified diffs (pg-unified-diff/1, applied by the platform), not full-file replacements.
    gold = (EXAMPLE / "gold.patch").read_text()
    util = (EXAMPLE / "repo" / "util.py").read_text()
    diff_good = _run(
        api,  # modifies calc.py and adds a file in one diff
        _diff_agent(api, {task: gold + _add_diff("NOTES.md", "fixed add()\n")}, "diff-good"),
        "diff-good",
    ).json()["run_id"]
    diff_hidden = _run(
        api,  # a diff that touches the hidden test path is refused before anything runs
        _diff_agent(
            api, {task: _add_diff("tests/test_calc.py", "def test_add(): pass\n")}, "diff-hidden"
        ),
        "diff-hidden",
    ).json()["run_id"]
    diff_delete = _run(
        api,  # fixes add() but deletes util.py: the P2P module cannot be imported, so nothing resolves
        _diff_agent(api, {task: gold + _delete_diff("util.py", util)}, "diff-delete"),
        "diff-delete",
    ).json()["run_id"]
    drain(pool, seconds=420)

    cases, ok, detail = _cases(pool, diff_good)
    assert ok is True, detail
    assert cases["tests/test_calc.py::test_add"] == "passed"
    assert cases["tests/test_util.py::test_neg"] == "passed"
    status, ok, detail = _results(pool, diff_hidden)[task]
    assert status == "agent_error", (status, ok, detail)
    status, ok, detail = _results(pool, diff_delete)[task]
    assert (status, ok) == ("completed", False) and "scoring command exit=3" in detail, detail
