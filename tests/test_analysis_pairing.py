from typing import Any

import pytest
from analysis_helpers import row

from proving_ground.analysis import AnalysisInputError, pair_rows


def test_clean_pairing_and_order_independent_hash() -> None:
    a = [row("t1", 0, True), row("t2", 0, False)]
    b = [row("t1", 0, False), row("t2", 0, False)]
    p1, p2 = pair_rows(a, b), pair_rows(a[::-1], b[::-1])
    assert len(p1.pairs) == 2 and p1.matched_set_hash == p2.matched_set_hash
    assert p1.matched_set_hash != pair_rows(a, [row("t1", 0, False), row("t2", 1, False)],
                                            unmatched="exclude").matched_set_hash  # fmt: skip


def test_duplicate_and_mismatch_collected() -> None:
    a = [row("t1", 0, True), row("t1", 0, True), row("t2", 0, True, env="img2")]
    b = [row("t1", 0, True), row("t2", 0, True), row("t3", 0, True, budgets={"usd": 2})]
    with pytest.raises(AnalysisInputError) as e:
        pair_rows(a, b)
    text = " | ".join(e.value.issues)
    assert "duplicate base" in text and "not comparable" in text and "unmatched" in text


def test_budget_mismatch_rejected() -> None:
    with pytest.raises(AnalysisInputError, match="not comparable"):
        pair_rows([row("t", 0, True, budgets={"usd": 1})], [row("t", 0, True, budgets={"usd": 2})])


def test_unmatched_exclude_reported() -> None:
    ps = pair_rows(
        [row("t1", 0, True)], [row("t1", 0, True), row("t2", 0, True)], unmatched="exclude"
    )
    assert [x["reason"] for x in ps.exclusions] == ["missing_base"] and ps.n_expected == 2


def test_infra_excluded_not_counted_as_failure() -> None:
    a = [row("t1", 0, None, status="infra_error"), row("t2", 0, True)]
    b = [row("t1", 0, True), row("t2", 0, True)]
    ps = pair_rows(a, b)
    assert len(ps.pairs) == 1 and ps.exclusions[0]["detail"] == {"base": "infra_error"}
    with pytest.raises(AnalysisInputError, match="excluded outcome"):
        pair_rows(a, b, infra_policy="error")
    assert pair_rows([row("t", 0, None, status="infra_failed")], [row("t", 0, True)]).exclusions


def test_agent_failures_count_as_unresolved_and_flaky_policy() -> None:
    a = [row("t1", 0, None, status="agent_timeout"), row("t2", 0, True)]
    b = [row("t1", 0, True), row("t2", 0, True)]
    ps = pair_rows(a, b, flaky_tasks={"t2"}, flaky_policy="exclude")
    assert ps.pairs[0].base.resolved is False
    assert ps.exclusions == [{"task_hash": "t2", "seed": 0, "reason": "flaky_excluded"}]


@pytest.mark.parametrize("bad", [
    {"resolved": 1}, {"resolved": None}, {"status": "weird"}, {"seed": True}, {"seed": "0"},
    {"cost_usd": -1}, {"cost_usd": float("nan")}, {"status": "agent_error", "resolved": True},
    {"environment": ""}, {"budgets": None}, {"task_hash": ""},
])  # fmt: skip
def test_row_validation(bad: dict[str, Any]) -> None:
    with pytest.raises(AnalysisInputError):
        pair_rows([{**row("t", 0, True), **bad}], [row("t", 0, True)])
