"""Pure (database-free) read-model helpers in views.py."""

import pytest

from proving_ground.views import _diff, failure_tags, ui_status


@pytest.mark.parametrize(
    ("status", "ui"),
    [
        ("queued", "queued"),
        ("running", "running"),
        ("infra_error", "infra_failed"),
        ("scorer_error", "infra_failed"),
        ("cancelled", "cancelled"),
        ("completed", "scored"),
        ("agent_timeout", "scored"),
        ("agent_error", "scored"),
    ],
)
def test_ui_status_maps_platform_status(status: str, ui: str) -> None:
    assert ui_status(status) == ui


@pytest.mark.parametrize(
    ("status", "resolved", "tag"),
    [
        ("agent_timeout", False, "timeout"),
        ("agent_budget_exceeded", False, "budget_exhausted"),
        ("agent_error", False, "agent_crash_or_invalid_output"),
        ("completed", False, "tests_failed"),
    ],
)
def test_failure_tags_are_uncalibrated_heuristics(status: str, resolved: bool, tag: str) -> None:
    (t,) = failure_tags(status, resolved)
    assert t["tag"] == tag and t["source"] == "heuristic" and t["calibrated"] is False


@pytest.mark.parametrize(
    ("status", "resolved"),
    [("completed", True), ("completed", None), ("infra_error", None), ("running", None)],
)
def test_failure_tags_empty_without_an_agent_failure(status: str, resolved: bool | None) -> None:
    assert failure_tags(status, resolved) == []


def test_diff_counts_and_new_file() -> None:
    out = _diff({"a.py": "x\ny\n"}, [["a.py", "x\nz\nw\n"], ["new.py", "n\n"]])
    assert out["files"] == [
        {"path": "a.py", "added": 2, "removed": 1},
        {"path": "new.py", "added": 1, "removed": 0},  # absent baseline counts as empty
    ]
    assert "--- a/a.py" in out["diff"] and "+++ b/new.py" in out["diff"]
    assert _diff({}, []) == {"files": [], "diff": ""}
