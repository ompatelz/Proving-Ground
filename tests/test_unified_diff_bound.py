"""Unified-diff submissions through a real worker and bound sandbox (Docker + PostgreSQL).

The mock adapter returns scripted ``pg-unified-diff/1`` patches; the host applies them to the
exported baseline and the trusted scorer judges the result against hidden tests."""

import pytest
from conftest import requires_platform
from test_bound_exec import (
    _bind,
    _results,
    _run,
    _suite,
    api,  # noqa: F401  (fixture)
    drain,
    image,  # noqa: F401  (fixture)
)

pytestmark = requires_platform

FIX = (
    "diff --git a/calc.py b/calc.py\nindex 1111111..2222222 100644\n--- a/calc.py\n+++ b/calc.py\n"
    "@@ -1,3 +1,3 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n # end\n"
)
ADD = "--- /dev/null\n+++ b/NOTES.md\n@@ -0,0 +1,2 @@\n+fixed add\n+see calc.py\n"
DEL_OLD_TEST = (
    "--- a/tests/test_old.py\n+++ /dev/null\n@@ -1,5 +0,0 @@\n-import unittest\n"
    "-from util import neg\n-class T(unittest.TestCase):\n-    def test_neg(self):\n"
    "-        self.assertEqual(neg(1), -1)\n"
)
HIDDEN = "--- /dev/null\n+++ b/tests/test_calc.py\n@@ -0,0 +1 @@\n+pass\n"
SHIFTED = FIX.replace("@@ -1,3 +1,3 @@", "@@ -2,3 +2,3 @@")
TRAVERSAL = "--- /dev/null\n+++ b/../escape.py\n@@ -0,0 +1 @@\n+x\n"
EXISTING = "--- /dev/null\n+++ b/calc.py\n@@ -0,0 +1 @@\n+x\n"


def _diff_agent(api, diffs, name):  # noqa: F811
    r = api.post(
        "/v1/agents",
        json={
            "name": name, "version": "1", "adapter": "mock", "image": "python:3.12-slim",
            "model": "m", "source_revision": "a" * 40, "config": {"diffs": diffs},
        },
    )  # fmt: skip
    assert r.status_code == 201, r.text
    return r.json()["agent_id"]


def _verify_controls(api, pool):  # noqa: F811
    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=240)
    keys = ("gold_run_id", "empty_run_id")
    ok = api.post(
        "/v1/suites/controls",
        json={"suite_id": "bound-e2e", "version": "v1", **{k: ctl[k] for k in keys}},
    ).json()
    assert ok["controls_verified"] is True


@pytest.mark.docker
def test_diff_submissions_apply_exactly_and_are_scored_by_hidden_tests(api, pool, image):  # noqa: F811
    _bind(api, _suite(image))
    _verify_controls(api, pool)
    agents = {
        "good": {"b0": FIX, "b1": FIX},
        "add_and_delete": {"b0": FIX + DEL_OLD_TEST, "b1": FIX + ADD},
        "rejected": {"b0": FIX + HIDDEN, "b1": SHIFTED},
        "unsafe": {"b0": TRAVERSAL, "b1": EXISTING},
    }
    runs = {
        name: _run(api, _diff_agent(api, diffs, name), f"diff-{name}").json()["run_id"]
        for name, diffs in agents.items()
    }
    drain(pool, seconds=300)
    res = {name: _results(pool, run_id) for name, run_id in runs.items()}

    assert {v[:2] for v in res["good"].values()} == {("completed", True)}, res["good"]
    # the delete really happened: the visible pass-to-pass test file is gone, so its case is missing
    assert res["add_and_delete"]["b0"][:2] == ("completed", False), res["add_and_delete"]
    assert res["add_and_delete"]["b1"][:2] == ("completed", True), res["add_and_delete"]
    assert res["rejected"]["b0"][0] == "agent_error" and "protected" in res["rejected"]["b0"][2]
    assert (
        res["rejected"]["b1"][0] == "agent_error" and "outside the file" in res["rejected"]["b1"][2]
    )
    assert res["unsafe"]["b0"][0] == "agent_error" and "unsafe path" in res["unsafe"]["b0"][2]
    assert res["unsafe"]["b1"][0] == "agent_error" and "already exists" in res["unsafe"]["b1"][2]

    with pool.connection() as c:
        kinds = {
            r["kind"]
            for r in c.execute(
                "SELECT a.kind FROM artifacts a JOIN trials t USING (trial_id) WHERE t.run_id=%s",
                (runs["good"],),
            )
        }
    assert {
        "submission_diff",
        "patch",
        "trace",
    } <= kinds  # raw diff kept next to the applied result
