import pytest
from analysis_helpers import row

from proving_ground.analysis import calibrate, consistency_summary, tag_trajectory


def call(tool: str, path: str = "a.py", ok: bool | None = True, **kw: str) -> dict[str, object]:
    return {"type": "tool_call", "tool": tool, "args": {"path": path}, "ok": ok, **kw}


def tags(traj: dict[str, object]) -> list[str]:
    return [t["tag"] for t in tag_trajectory(traj)["tags"]]


def test_heuristic_tags() -> None:
    assert tags({"status": "agent_budget_exceeded", "resolved": False, "events": []}) == [
        "budget_exhausted"]  # fmt: skip
    assert tags({"status": "agent_timeout", "events": []}) == ["timeout"]
    loop = {"status": "completed", "events": [call("read")] * 5}
    assert tags(loop) == ["infinite_loop"]
    bad_edit = {"status": "completed", "events": [call("edit", ok=False), call("edit", ok=False)]}
    assert tags(bad_edit) == ["edit_application_failure"]
    env = {
        "status": "completed",
        "events": [call("bash", ok=False, error="ModuleNotFoundError: x")],
    }
    assert tags(env) == ["environment_problem"]
    wrong = {"status": "completed", "gold_files": ["src/x.py"], "events": [call("edit", "y.py")]}
    assert tags(wrong) == ["wrong_file_located"]
    right = {"status": "completed", "gold_files": ["a.py"], "events": [call("edit", "a.py")]}
    assert tags(right) == ["correct_file_wrong_fix"]
    assert tags({"status": "completed", "events": []}) == ["unclassified"]
    assert tag_trajectory({"resolved": True, "events": []})["tags"] == []


def test_calibration_blocks_claims_on_small_samples() -> None:
    h = list("xxyyxxyy")
    j = list("xxyyxxyx")
    r = calibrate("judge-v0", j, h, resamples=200)
    assert r["agreement_claim_allowed"] is False and "need >= 50" in r["reason"]
    assert r["observed_agreement"] == 7 / 8 and r["cohens_kappa"] == pytest.approx(0.75)
    big = calibrate("judge-v0", j * 7, h * 7, resamples=200)
    assert big["agreement_claim_allowed"] is True


def test_consistency_summary_hand_fixture() -> None:
    rows = [
        row("A", 0, True), row("A", 0, False),  # scoring flake on one trial
        row("B", 0, True), row("B", 1, False),  # seed variable, not scoring flaky
        row("C", 0, False), row("C", 1, False),
        row("D", 0, None, status="infra_error"),
    ]  # fmt: skip
    s = consistency_summary(rows)
    assert s["skipped_non_agent_rows"] == 1
    assert s["scoring"]["n_rescored_trials"] == 1 and s["scoring"]["flaky_tasks"] == ["A"]
    assert s["scoring"]["flaky_rate"] == 1.0
    by = {t["task_hash"]: t for t in s["tasks"]}
    assert by["B"]["seed_variable"] and not by["C"]["seed_variable"]
    assert by["C"]["label"] == "always_fail" and by["A"]["label"] == "mixed"
    assert s["seeds"]["n_multi_seed_tasks"] == 2 and s["seeds"]["n_seed_variable"] == 1
    assert s == consistency_summary(rows[::-1])  # deterministic, order independent
