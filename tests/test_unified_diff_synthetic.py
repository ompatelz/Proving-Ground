"""Unified-diff submissions for synthetic tasks: gold patches re-expressed as diffs are scored the
same; adds/deletes and non-writable targets are deterministic agent errors."""

import difflib

from conftest import requires_platform
from platform_helpers import make_run
from test_worker import drain

from proving_ground import synthetic_suite as syn

pytestmark = requires_platform


def _diffs():
    tasks = {t.task_id: dict(t.files) for t in syn.tasks()}
    out = {}
    for task_id, reps in syn.gold_patches().items():
        parts = []
        for path, new in reps:
            old = tasks[task_id][path]
            parts += difflib.unified_diff(
                old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"
            )
        out[task_id] = "".join(parts)
    return out


def test_gold_as_diffs_resolve_and_invalid_diffs_are_agent_errors(pool):
    diffs = _diffs()
    assert all(diffs.values())
    task = next(t for t in syn.tasks() if t.task_id == "syn-add")
    path, text = task.writable_paths[0], dict(task.files)[task.writable_paths[0]]
    delete = "".join(difflib.unified_diff(text.splitlines(True), [], f"a/{path}", "/dev/null"))
    add = "--- /dev/null\n+++ b/extra.py\n@@ -0,0 +1 @@\n+x\n"
    with pool.connection() as c:
        make_run(c, request_id="gold-diff", config={"diffs": diffs})
        make_run(c, request_id="add-diff", config={"diffs": {"syn-add": add}}, task_ids=["syn-add"])
        make_run(
            c, request_id="del-diff", config={"diffs": {"syn-add": delete}}, task_ids=["syn-add"]
        )
    drain(pool)
    with pool.connection() as c:
        got = {
            r["name"]: (r["status"], r["resolved"], r["detail"])
            for r in c.execute(
                "SELECT a.name, t.status, r.resolved, r.detail FROM trials t JOIN runs ru"
                " USING (run_id) JOIN agents a USING (agent_id) JOIN results r USING (trial_id)"
                " WHERE t.task_id='syn-add'"
            )
        }
        kinds = {
            r["kind"]
            for r in c.execute(
                "SELECT DISTINCT kind FROM artifacts a JOIN trials t USING (trial_id)"
            )
        }
    assert got["a-gold-diff"][:2] == ("completed", True), got
    assert got["a-add-diff"][0] == "agent_error" and "not a writable path" in got["a-add-diff"][2]
    assert got["a-del-diff"][0] == "agent_error" and "modifications only" in got["a-del-diff"][2]
    assert "submission_diff" in kinds
